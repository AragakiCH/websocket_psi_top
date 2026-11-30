# -*- coding: utf-8 -*-
"""
ethernetip_driver.py
====================
Driver EtherNet/IP (CIP): el backend como ORIGINADOR / SCANNER frente a un
ADAPTADOR. Caso de uso: un gateway PROFIBUS DP ↔ EtherNet/IP delante de un
S7-300. El PLC y el gateway intercambian por PROFIBUS un bloque fijo de
bytes; ese mismo bloque es lo que se ve por EtherNet/IP:

      S7-300 ──PROFIBUS DP──► gateway ──EtherNet/IP──► backend   (ENTRADA, área IN)
      S7-300 ◄──PROFIBUS DP── gateway ◄──EtherNet/IP── backend   (SALIDA,  área OUT)

  ┌────────────────────┬───────────────────────────────────────────────────┐
  │ Transporte         │ EtherNet/IP · TCP 44818 (+ UDP 2222 en modo        │
  │                    │ implícito). Endpoint: enip://host:44818            │
  │ Descubrir tags     │ NO EXISTE: por EtherNet/IP solo viajan bytes. Qué  │
  │                    │ es cada byte lo decide el programa del PLC. La     │
  │                    │ lista la da el usuario:                            │
  │                    │   nombre;IN;0;UINT        nombre;IN;2;INT          │
  │                    │   nombre;IN;4;REAL        nombre;IN;8.0;BOOL       │
  │                    │   nombre;IN;2;UINT;0.1    (factor: valor × 0.1)    │
  │                    │   nombre;OUT;0;UINT       (lo que escribe la PC)   │
  │ Modo explícito     │ Get_Attribute_Single del Assembly de entrada cada  │
  │                    │ `enip_poll_interval_ms`. No hace falta ser scanner.│
  │ Modo implícito     │ Conexión de E/S de clase 1 (Forward_Open): el      │
  │                    │ gateway envía su bloque cada RPI por UDP 2222.     │
  │                    │ exclusive_owner (enviamos las salidas), input_only │
  │                    │ o listen_only (solo latido, no enviamos salidas).  │
  │ Orden de bytes     │ `orden_bytes`: big (S7, por defecto) · little ·    │
  │                    │ big_swap (palabras cruzadas) · little_swap         │
  │ Escritura          │ Solo tags del área OUT. Explícito: se relee el     │
  │                    │ bloque, se cambia el tag y se escribe entero.      │
  │                    │ Implícito dueño: se cambia el búfer que sale en el │
  │                    │ siguiente ciclo.                                   │
  └────────────────────┴───────────────────────────────────────────────────┘

El resto del sistema (handler, WebSocket, historizador, modelo de planta) lo
ve como cualquier otro PLC: tags con `full_name` = `IN.<nombre>` / `OUT.<nombre>`.
"""
from __future__ import annotations

import asyncio
import logging
import re
import struct
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.config.settings import Settings
from app.drivers.enip_protocolo import (
    PUERTO_TCP,
    PUERTO_UDP,
    ConexionIo,
    ErrorCip,
    MuxUdp,
    SesionEnip,
)
from app.drivers.escritura import convertir
from app.drivers.plc_driver import (
    DataChangeCallback,
    PlcDriver,
    TagInfo,
    TagValue,
    agrupar_por_intervalo,
)

logger = logging.getLogger("ethernetip")

#: tipo → (formato struct sin orden de bytes, tamaño en bytes)
TIPOS: Dict[str, Tuple[str, int]] = {
    "BOOL": ("B", 1), "BYTE": ("B", 1), "USINT": ("B", 1), "SINT": ("b", 1),
    "WORD": ("H", 2), "UINT": ("H", 2), "INT": ("h", 2),
    "DWORD": ("I", 4), "UDINT": ("I", 4), "DINT": ("i", 4), "REAL": ("f", 4), "TIME": ("i", 4),
    "TIME_OF_DAY": ("I", 4),
    "LWORD": ("Q", 8), "ULINT": ("Q", 8), "LINT": ("q", 8), "LREAL": ("d", 8),
}
ALIAS_TIPO = {"TOD": "TIME_OF_DAY"}
AREAS = {"IN": "IN", "ENTRADA": "IN", "T2O": "IN", "OUT": "OUT", "SALIDA": "OUT", "O2T": "OUT"}
ORDENES = ("big", "little", "big_swap", "little_swap")
MODOS = ("explicito", "implicito")
CONEXIONES = ("exclusive_owner", "input_only", "listen_only")

OPCIONES_DEFECTO: Dict[str, Any] = {
    "modo": "explicito",            # explicito | implicito
    "entrada": 100,                 # instancia de assembly que el dispositivo PRODUCE (T→O): área IN
    "salida": 150,                  # instancia que el dispositivo CONSUME (O→T): área OUT
    "config": 1,                    # instancia de configuración (solo implícito)
    "latido": 0,                    # instancia de latido para input_only / listen_only
    "tam_entrada": 0,               # bytes de la entrada (obligatorio en implícito)
    "tam_salida": 0,                # bytes de la salida
    "rpi_ms": 100,                  # periodo del intercambio cíclico (implícito)
    "conexion": "exclusive_owner",  # exclusive_owner | input_only | listen_only
    "orden_bytes": "big",           # big | little | big_swap | little_swap
    "salto_entrada": 0,             # bytes de cabecera a saltar al principio de la entrada
    "run_idle": True,               # las salidas llevan la cabecera run/idle de 32 bits
    "puerto_udp": PUERTO_UDP,       # puerto UDP del dispositivo
}

_RE_TAG = re.compile(
    r"^\s*([^;,\s]+)\s*[;,]\s*([A-Za-z0-9]+)\s*[;,]\s*(\d+)(?:\.(\d))?\s*[;,]\s*([A-Za-z_]+)(?:\[(\d+)\])?"
    r"(?:\s*[;,]\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?))?\s*$")


def _ahora_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ====================================================================== #
# Opciones y lista de tags
# ====================================================================== #
def normalizar_opciones(opciones: Optional[dict]) -> dict:
    """Rellena defectos y valida. Lanza ValueError con un mensaje que dice qué corregir."""
    o = dict(OPCIONES_DEFECTO)
    for k, v in (opciones or {}).items():
        if v is None:
            continue
        if k not in OPCIONES_DEFECTO:
            raise ValueError(f"Opción EtherNet/IP desconocida '{k}'. Válidas: {', '.join(OPCIONES_DEFECTO)}.")
        o[k] = v
    o["modo"] = str(o["modo"]).strip().lower().replace("í", "i")
    o["conexion"] = str(o["conexion"]).strip().lower()
    o["orden_bytes"] = str(o["orden_bytes"]).strip().lower()
    if o["modo"] not in MODOS:
        raise ValueError(f"modo '{o['modo']}' no válido. Usa: {' | '.join(MODOS)}.")
    if o["conexion"] not in CONEXIONES:
        raise ValueError(f"conexion '{o['conexion']}' no válida. Usa: {' | '.join(CONEXIONES)}.")
    if o["orden_bytes"] not in ORDENES:
        raise ValueError(f"orden_bytes '{o['orden_bytes']}' no válido. Usa: {' | '.join(ORDENES)}.")
    for k in ("entrada", "salida", "config", "latido", "tam_entrada", "tam_salida", "salto_entrada", "puerto_udp"):
        try:
            o[k] = int(o[k])
        except (TypeError, ValueError):
            raise ValueError(f"{k} debe ser un número entero.")
        if o[k] < 0 or o[k] > 0xFFFF:
            raise ValueError(f"{k} = {o[k]} fuera de rango (0..65535).")
    try:
        o["rpi_ms"] = float(o["rpi_ms"])
    except (TypeError, ValueError):
        raise ValueError("rpi_ms debe ser un número.")
    if not 2 <= o["rpi_ms"] <= 60000:
        raise ValueError("rpi_ms debe estar entre 2 y 60000 ms.")
    o["run_idle"] = bool(o["run_idle"])
    for k in ("tam_entrada", "tam_salida"):
        if o[k] > 500:
            raise ValueError(f"{k} = {o[k]}: una conexión de E/S admite como mucho 500 bytes.")
    if o["modo"] == "implicito":
        if o["tam_entrada"] <= 0:
            raise ValueError("En modo implícito hace falta tam_entrada (bytes que produce el dispositivo).")
        if o["conexion"] == "exclusive_owner" and o["tam_salida"] <= 0:
            raise ValueError("En modo implícito como dueño (exclusive_owner) hace falta tam_salida. "
                             "Si no quieres enviar salidas usa conexion = input_only y la instancia de latido.")
        if o["conexion"] != "exclusive_owner" and o["latido"] <= 0:
            raise ValueError("Para input_only / listen_only hace falta `latido`: la instancia de latido "
                             "(heartbeat) del dispositivo; viene en su manual o en el EDS.")
    return o


@dataclass
class TagEnip:
    nombre: str
    area: str           # IN | OUT
    offset: int
    bit: int            # solo BOOL
    tipo: str
    longitud: int       # STRING[n]
    factor: float = 1.0

    @property
    def tamano(self) -> int:
        return self.longitud if self.tipo == "STRING" else TIPOS[self.tipo][1]

    @property
    def node_id(self) -> str:
        base = f"{self.area}{self.offset}" + (f".{self.bit}" if self.tipo == "BOOL" else "")
        return f"{base}:{self.tipo}" + (f"[{self.longitud}]" if self.tipo == "STRING" else "")

    @property
    def tipo_legible(self) -> str:
        """Tipo que ve el resto del sistema: con factor, el valor es un número real."""
        if self.factor != 1.0 and self.tipo not in ("BOOL", "STRING", "TIME_OF_DAY"):
            return "REAL" if self.tipo != "LREAL" else "LREAL"
        return {"TIME": "DINT"}.get(self.tipo, self.tipo)


def parsear_tags_enip(texto: str) -> List[TagEnip]:
    """
    Una línea por tag (separador `;` o `,`; `#` = comentario):
        estado;IN;0;UINT            2 bytes en el byte 0 de la ENTRADA (lo que envía el PLC)
        velocidad;IN;2;UINT;0.1     con factor: valor leído × 0.1
        temperatura;IN;4;REAL       4 bytes
        marcha;IN;8.0;BOOL          bit 0 del byte 8
        texto;IN;10;STRING[8]       8 bytes de texto ASCII
        consigna;OUT;0;UINT         en la SALIDA (lo que envía la PC al PLC)
    Lanza ValueError con el número de línea.
    """
    salida: List[TagEnip] = []
    vistos = set()
    for n, linea in enumerate((texto or "").splitlines(), 1):
        l = linea.strip()
        if not l or l.startswith("#"):
            continue
        m = _RE_TAG.match(l)
        if not m:
            raise ValueError(
                f"Línea {n}: no se entiende '{l}'. Formato: nombre;IN|OUT;offset;TIPO[;factor] "
                f"(p. ej. estado;IN;0;UINT, velocidad;IN;2;UINT;0.1, marcha;IN;8.0;BOOL, consigna;OUT;0;UINT)")
        nombre, area, off, bit, tipo, lon, factor = m.groups()
        area_n = AREAS.get(area.upper())
        if area_n is None:
            raise ValueError(f"Línea {n}: área '{area}' desconocida. Usa IN (lo que envía el PLC) u OUT (lo que envía la PC).")
        tipo = ALIAS_TIPO.get(tipo.upper(), tipo.upper())
        if tipo not in TIPOS and tipo != "STRING":
            raise ValueError(f"Línea {n}: tipo '{tipo}' desconocido. Válidos: {', '.join(sorted(TIPOS))}, STRING[n]")
        if tipo == "STRING" and not lon:
            raise ValueError(f"Línea {n}: STRING necesita longitud: STRING[8]")
        if tipo != "BOOL" and bit:
            raise ValueError(f"Línea {n}: solo un BOOL lleva bit ({off}.{bit})")
        if bit and int(bit) > 7:
            raise ValueError(f"Línea {n}: el bit va de 0 a 7")
        f = float(factor) if factor else 1.0
        if f == 0:
            raise ValueError(f"Línea {n}: el factor no puede ser 0")
        if f != 1.0 and tipo in ("BOOL", "STRING", "TIME_OF_DAY"):
            raise ValueError(f"Línea {n}: un {tipo} no admite factor")
        if nombre in vistos:
            raise ValueError(f"Línea {n}: el nombre '{nombre}' está repetido")
        vistos.add(nombre)
        salida.append(TagEnip(nombre=nombre, area=area_n, offset=int(off), bit=int(bit or 0), tipo=tipo,
                              longitud=int(lon or 0), factor=f))
    return salida


# ====================================================================== #
# Codec con orden de bytes configurable
# ====================================================================== #
def _reordenar(b: bytes, orden: str) -> bytes:
    """
    Lleva los bytes recibidos al orden big-endian (y al revés: es su propia inversa).
        big          A B C D   (S7; el gateway pasa los bytes tal cual)
        little       D C B A
        big_swap     C D A B   (palabras de 16 bits cruzadas)
        little_swap  B A D C   (bytes cruzados dentro de cada palabra)
    """
    n = len(b)
    if orden == "big" or n == 1:
        return bytes(b)
    if orden == "little":
        return bytes(b[::-1])
    palabras = [b[i:i + 2] for i in range(0, n, 2)]
    if orden == "big_swap":
        return b"".join(reversed(palabras))
    return b"".join(p[::-1] for p in palabras)      # little_swap


def decodificar_enip(buf: bytes, tag: TagEnip, orden: str = "big") -> Any:
    i = tag.offset
    if i + tag.tamano > len(buf):
        raise IndexError(f"{tag.nombre}: el byte {i + tag.tamano - 1} no existe (el bloque tiene {len(buf)} bytes)")
    if tag.tipo == "BOOL":
        return bool(buf[i] & (1 << tag.bit))
    if tag.tipo == "STRING":
        return bytes(buf[i:i + tag.longitud]).split(b"\x00", 1)[0].decode("latin-1").rstrip()
    fmt, tam = TIPOS[tag.tipo]
    v = struct.unpack(">" + fmt, _reordenar(bytes(buf[i:i + tam]), orden))[0]
    if tag.tipo == "TIME_OF_DAY":
        from app.drivers.s7comm_driver import tod_a_texto
        return tod_a_texto(v)
    if tag.factor != 1.0:
        return round(v * tag.factor, 6)
    return round(v, 6) if tag.tipo == "REAL" else v


def codificar_enip(tag: TagEnip, valor: Any, actual: bytes, orden: str = "big") -> bytes:
    """Bytes a escribir en `tag.offset`. `valor` ya viene convertido por `escritura.convertir`."""
    if tag.tipo == "BOOL":
        b = actual[0] if actual else 0
        return bytes([(b | (1 << tag.bit)) if valor else (b & ~(1 << tag.bit) & 0xFF)])
    if tag.tipo == "STRING":
        crudo = str(valor).encode("latin-1", "replace")
        if len(crudo) > tag.longitud:
            raise ValueError(f"El texto tiene {len(crudo)} caracteres y el tag admite {tag.longitud}.")
        return crudo.ljust(tag.longitud, b"\x00")
    fmt, _tam = TIPOS[tag.tipo]
    if tag.factor != 1.0:
        valor = float(valor) / tag.factor
        if fmt not in ("f", "d"):
            valor = int(round(valor))
    try:
        return _reordenar(struct.pack(">" + fmt, valor), orden)
    except struct.error as exc:
        raise ValueError(f"El valor {valor!r} no cabe en un {tag.tipo}: {exc}") from exc


def volcado(datos: bytes, orden: str = "big") -> dict:
    """Vista de un bloque para la puesta en marcha: hex por byte y leído como UINT/INT de 16 bits."""
    pares = [datos[i:i + 2] for i in range(0, len(datos) - len(datos) % 2, 2)]
    return {
        "bytes": len(datos),
        "hex": " ".join(f"{b:02X}" for b in datos),
        "por_byte": list(datos),
        "uint16": [struct.unpack(">H", _reordenar(p, orden))[0] for p in pares],
        "int16": [struct.unpack(">h", _reordenar(p, orden))[0] for p in pares],
        "orden_bytes": orden,
    }


def endpoint_enip(host: str, puerto: int = PUERTO_TCP) -> str:
    return f"enip://{host}:{int(puerto or PUERTO_TCP)}"


def parsear_endpoint_enip(texto: str) -> Tuple[str, int]:
    """`enip://192.168.0.50:44818` → ("192.168.0.50", 44818). Admite IP pelada."""
    v = (texto or "").strip()
    for pref in ("enip://", "eip://", "ethernetip://"):
        if v.lower().startswith(pref):
            v = v[len(pref):]
    v = v.split("/")[0]
    m = re.match(r"^([^:]+)(?::(\d+))?$", v)
    if not m:
        return v, PUERTO_TCP
    return m.group(1).strip(), int(m.group(2)) if m.group(2) else PUERTO_TCP


# ====================================================================== #
# Driver
# ====================================================================== #
class EthernetIpDriver(PlcDriver):
    """Adaptador EtherNet/IP (gateway, isla de E/S) leído como bloque de bytes."""

    modo_lectura = "polling"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._op = normalizar_opciones(getattr(settings, "enip", None) or {})
        self._sesion: Optional[SesionEnip] = None
        self._io: Optional[ConexionIo] = None
        self._connected = False
        self._callback: Optional[DataChangeCallback] = None
        self._tarea_polling: Optional[asyncio.Task] = None
        self._salida_cache = bytearray(self._op["tam_salida"])
        self._salida_legible: Optional[bool] = None      # ¿el dispositivo deja leer el assembly de salida?
        self._ultima_ok = 0.0
        self.modelo: str = ""
        self.info_plc: dict = {}
        self.intervalos_aplicados: Dict[str, int] = {}
        self.modo_lectura = "ciclico" if self._op["modo"] == "implicito" else "polling"

        self._tags: Dict[str, TagEnip] = {}
        self.tag_por_nodeid: Dict[str, TagInfo] = {}
        self.ultimos_valores: Dict[str, TagValue] = {}
        self.tags_descubiertos: List[TagInfo] = []
        self.ultimo_cambio_ts: Dict[str, datetime] = {}

    # ---- datos de conexión ---------------------------------------------- #
    @property
    def _destino(self) -> Tuple[str, int]:
        return parsear_endpoint_enip(self._settings.opcua_endpoint)

    @property
    def _host(self) -> str:
        return self._destino[0]

    @property
    def _implicito(self) -> bool:
        return self._op["modo"] == "implicito"

    @property
    def ultima_lectura_ok(self) -> float:
        """monotonic de la última señal de vida: lectura correcta o último paquete cíclico."""
        return max(self._ultima_ok, self._io.ultima_rx if self._io is not None else 0.0)

    # ================================================================== #
    # Conexión
    # ================================================================== #
    async def connect(self) -> None:
        host, puerto = self._destino
        timeout = float(getattr(self._settings, "enip_timeout", 5.0))
        sesion = SesionEnip(host, puerto, timeout)
        try:
            await sesion.abrir()
        except Exception as exc:  # noqa: BLE001
            raise ConnectionError(
                f"No se pudo abrir EtherNet/IP con {host}:{puerto}: {exc}. Revisa la IP del gateway, "
                f"que responda al ping y que no haya un firewall en el {puerto}/TCP.") from exc
        try:
            ident = await sesion.identidad()
        except Exception:  # noqa: BLE001
            ident = {}
        self._sesion = sesion
        self.modelo = ident.get("producto", "")
        self.info_plc = {"modelo": self.modelo, "familia": "EtherNet/IP", **ident, "modo": self._op["modo"],
                         "entrada": self._op["entrada"], "salida": self._op["salida"]}
        if self._implicito:
            try:
                await self._abrir_io()
            except Exception as exc:  # noqa: BLE001
                await sesion.cerrar()
                self._sesion = None
                raise ConnectionError(
                    f"{host} responde por EtherNet/IP ({self.modelo or 'dispositivo'}), pero no aceptó la conexión "
                    f"de E/S: {exc}. Revisa las instancias (entrada {self._op['entrada']}, salida "
                    f"{self._op['salida']}, configuración {self._op['config']}), los tamaños "
                    f"({self._op['tam_entrada']}/{self._op['tam_salida']} bytes) y el tipo de conexión "
                    f"({self._op['conexion']}).") from exc
        self._connected = True
        logger.info("EtherNet/IP conectado a %s:%d (%s) en modo %s%s.", host, puerto, self.modelo or "dispositivo",
                    self._op["modo"], f" · {self._op['conexion']} · RPI {self._op['rpi_ms']:.0f} ms" if self._implicito else "")

    async def _abrir_io(self) -> None:
        o = self._op
        duenio = o["conexion"] == "exclusive_owner"
        puerto_local = int(getattr(self._settings, "enip_udp_puerto", PUERTO_UDP) or PUERTO_UDP)
        mux = await MuxUdp.obtener(puerto_local)
        try:
            info = await self._sesion.forward_open(
                config=o["config"], o2t=o["salida"] if duenio else o["latido"], t2o=o["entrada"],
                tam_o2t=o["tam_salida"] if duenio else 0, tam_t2o=o["tam_entrada"], rpi_ms=o["rpi_ms"],
                cabecera_run_idle=o["run_idle"], puerto_udp_local=puerto_local)
        except Exception:
            mux.soltar()
            raise
        self._io = ConexionIo(self._sesion, mux, info, o["tam_salida"] if duenio else 0,
                              puerto_udp_destino=o["puerto_udp"])
        if duenio:
            self._io.salida[:] = self._salida_cache[:len(self._io.salida)].ljust(len(self._io.salida), b"\x00")
        self._io.iniciar()
        self.info_plc.update({"conexion": o["conexion"], "rpi_ms": info["api_t2o_ms"],
                              "id_t2o": f"{info['id_t2o']:08X}"})

    async def disconnect(self) -> None:
        await self._detener_lectura()
        if self._io is not None:
            try:
                await self._io.cerrar()
            except Exception:  # noqa: BLE001
                pass
            self._io = None
        if self._sesion is not None:
            try:
                await self._sesion.cerrar()
            except Exception:  # noqa: BLE001
                pass
            self._sesion = None
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected and self._sesion is not None and self._sesion.abierta

    async def check_alive(self) -> bool:
        if self._sesion is None or not self._sesion.abierta:
            self._connected = False
            return False
        try:
            await self._sesion.identidad()          # latido por TCP (mantiene viva la sesión)
        except Exception:  # noqa: BLE001
            self._connected = False
            return False
        if self._io is not None and self._io.ultima_rx and \
                time.monotonic() - self._io.ultima_rx > self._io.timeout_s:
            logger.warning("EtherNet/IP %s: sin paquetes cíclicos desde hace %.1f s.", self._host,
                           time.monotonic() - self._io.ultima_rx)
            self._connected = False
            return False
        return True

    # ================================================================== #
    # "Descubrimiento": la lista del usuario
    # ================================================================== #
    async def browse_tags(self) -> List[TagInfo]:
        lista = parsear_tags_enip(getattr(self._settings, "enip_tags", "") or "")
        if not lista:
            raise RuntimeError(
                "EtherNet/IP no puede descubrir tags: hay que indicar la lista (nombre;IN;offset;TIPO, una por "
                "línea) al dar de alta el dispositivo. Para ver qué bytes llegan: POST /ethernetip/leer-assembly.")
        self._tags.clear()
        self.tag_por_nodeid.clear()
        self.tags_descubiertos = []
        for t in lista:
            info = TagInfo(name=t.nombre, full_name=f"{t.area}.{t.nombre}", node_id=t.node_id,
                           data_type=t.tipo_legible, db_name=t.area)
            self._tags[t.node_id] = t
            self.tag_por_nodeid[t.node_id] = info
            self.tags_descubiertos.append(info)

        # Lectura de prueba: mejor un error claro ahora que un dispositivo "conectado" sin datos.
        if self._implicito:
            await self._esperar_primer_paquete()
        try:
            bloques = await self._leer_areas({t.area for t in lista})
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"Conectado a {self._host}, pero no se pudo leer el bloque de entrada (assembly "
                f"{self._op['entrada']}): {exc}. Comprueba la instancia con POST /ethernetip/leer-assembly.") from exc
        for t in lista:
            tam = len(bloques.get(t.area, b""))
            if t.offset + t.tamano > tam:
                raise RuntimeError(
                    f"El tag '{t.nombre}' ocupa los bytes {t.offset}..{t.offset + t.tamano - 1} del área {t.area}, "
                    f"pero ese bloque tiene {tam} bytes. Revisa el offset o pide que amplíen el área de intercambio.")
        logger.info("EtherNet/IP %s: %d tags (IN %d bytes, OUT %d bytes).", self._host, len(lista),
                    len(bloques.get("IN", b"")), len(bloques.get("OUT", b"")))
        return list(self.tags_descubiertos)

    async def _esperar_primer_paquete(self) -> None:
        limite = time.monotonic() + max(3.0, self._op["rpi_ms"] / 1000.0 * 10)
        while time.monotonic() < limite:
            if self._io is not None and self._io.paquetes_rx:
                return
            await asyncio.sleep(0.02)
        puerto = int(getattr(self._settings, "enip_udp_puerto", PUERTO_UDP) or PUERTO_UDP)
        raise RuntimeError(
            f"El dispositivo aceptó la conexión de E/S pero no llega ningún paquete por UDP {puerto}. "
            f"Causas habituales: firewall bloqueando UDP {puerto} de entrada; en Docker, falta publicar el puerto "
            f"('{puerto}:{puerto}/udp' en docker-compose); o el dispositivo espera otro tamaño de entrada.")

    # ================================================================== #
    # Lectura
    # ================================================================== #
    async def _leer_areas(self, areas) -> Dict[str, bytes]:
        """{"IN": bytes, "OUT": bytes} de las áreas pedidas."""
        if self._sesion is None:
            raise RuntimeError("sin conexión")
        o, salida = self._op, {}
        if "IN" in areas:
            if self._io is not None:
                if not self._io.paquetes_rx or time.monotonic() - self._io.ultima_rx > self._io.timeout_s:
                    raise TimeoutError("no llegan paquetes cíclicos del dispositivo")
                crudo = self._io.entrada
            else:
                crudo = await self._sesion.leer_assembly(o["entrada"])
                self._ultima_ok = time.monotonic()
            salida["IN"] = bytes(crudo[o["salto_entrada"]:])
        if "OUT" in areas:
            salida["OUT"] = await self._leer_salida()
        return salida

    async def _leer_salida(self) -> bytes:
        """El bloque de salida: lo que tiene el dispositivo si deja leerlo; si no, lo último que escribimos."""
        if self._io is not None and self._op["conexion"] == "exclusive_owner":
            return bytes(self._io.salida)
        if self._salida_legible is not False and self._sesion is not None:
            try:
                datos = await self._sesion.leer_assembly(self._op["salida"])
                self._salida_legible = True
                self._salida_cache = bytearray(datos)
                return bytes(datos)
            except ErrorCip as exc:
                if self._salida_legible is None:
                    logger.info("EtherNet/IP %s: el assembly de salida %d no se puede leer (%s); se usará la "
                                "copia local de lo último escrito.", self._host, self._op["salida"], exc)
                self._salida_legible = False
        return bytes(self._salida_cache)

    async def _leer_todo(self, tags: List[TagInfo]) -> Dict[str, Any]:
        enips = [(i, self._tags[i.node_id]) for i in tags if i.node_id in self._tags]
        bloques = await self._leer_areas({t.area for _i, t in enips})
        orden = self._op["orden_bytes"]
        salida: Dict[str, Any] = {}
        for info, t in enips:
            try:
                salida[info.node_id] = decodificar_enip(bloques[t.area], t, orden)
            except Exception as exc:  # noqa: BLE001
                logger.debug("No se pudo decodificar %s: %s", info.node_id, exc)
        return salida

    async def subscribe(self, tags: List[TagInfo], callback: DataChangeCallback,
                        intervalos: Optional[Dict[str, int]] = None) -> None:
        if self._sesion is None:
            raise RuntimeError("subscribe llamado sin conexión activa.")
        await self._detener_lectura()
        self._callback = callback
        por_defecto = int(self._op["rpi_ms"]) if self._implicito else \
            int(getattr(self._settings, "enip_poll_interval_ms", 500))
        grupos = agrupar_por_intervalo(tags, intervalos, max(20, por_defecto), minimo=20)
        self.intervalos_aplicados = {t.full_name: ms for ms, lista in grupos.items() for t in lista}
        await self._leer_y_emitir(tags, solo_cambios=False)
        self._tarea_polling = asyncio.create_task(self._bucle(grupos))
        logger.info("EtherNet/IP %s: %s en %d grupo(s) %s ms.", self._host,
                    "evaluación cíclica" if self._implicito else "polling", len(grupos), sorted(grupos))

    async def _bucle(self, grupos: Dict[int, List[TagInfo]]) -> None:
        """Cada grupo de tags con su periodo; en explícito una sola petición por vuelta."""
        ahora = time.monotonic()
        vence = {ms: ahora for ms in grupos}
        fallos = 0
        try:
            while self._connected:
                t = time.monotonic()
                debidos = [ms for ms, v in vence.items() if v <= t + 0.003]
                if debidos:
                    tags = [tag for ms in debidos for tag in grupos[ms]]
                    try:
                        await self._leer_y_emitir(tags, solo_cambios=True)
                        fallos = 0
                    except Exception as exc:  # noqa: BLE001
                        fallos += 1
                        logger.warning("EtherNet/IP %s: fallo de lectura (%d): %s", self._host, fallos, exc)
                        if fallos >= 3:
                            self._connected = False     # el watchdog del handler reconecta con backoff
                            return
                    for ms in debidos:
                        vence[ms] = t + ms / 1000.0
                siguiente = min(vence.values()) - time.monotonic()
                await asyncio.sleep(siguiente if siguiente > 0 else 0.003)
        except asyncio.CancelledError:
            pass

    async def _leer_y_emitir(self, tags: List[TagInfo], solo_cambios: bool) -> None:
        if not self._callback:
            return
        leidos = await self._leer_todo(tags)
        for info in tags:
            if info.node_id not in leidos:
                continue
            valor = leidos[info.node_id]
            if solo_cambios:
                ant = self.ultimos_valores.get(info.full_name)
                if ant is not None and ant.value == valor:
                    continue
            await self._emitir(info, valor)

    async def _emitir(self, info: TagInfo, valor: Any) -> None:
        if not self._callback:
            return
        ahora = datetime.now(timezone.utc)
        delta_ms: Optional[float] = None
        anterior = self.ultimo_cambio_ts.get(info.full_name)
        if anterior is not None:
            delta_ms = (ahora - anterior).total_seconds() * 1000.0
        self.ultimo_cambio_ts[info.full_name] = ahora
        tv = TagValue(tag=info.full_name, value=valor, data_type=info.data_type, timestamp=ahora.isoformat(),
                      node_id=info.node_id, source_ts=ahora.isoformat(),
                      delta_ms=round(delta_ms, 1) if delta_ms is not None else None)
        self.ultimos_valores[info.full_name] = tv
        await self._callback(tv)

    async def _detener_lectura(self) -> None:
        if self._tarea_polling is not None:
            self._tarea_polling.cancel()
            try:
                await self._tarea_polling
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._tarea_polling = None

    async def read_tags(self, node_ids: List[str]) -> List[Optional[TagValue]]:
        if self._sesion is None:
            raise RuntimeError("read_tags llamado sin conexión activa.")
        infos = [self.tag_por_nodeid[n] for n in node_ids if n in self.tag_por_nodeid]
        try:
            leidos = await self._leer_todo(infos)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Lectura en bloque fallida: %s", exc)
            return [None] * len(node_ids)
        ahora = _ahora_iso()
        salida: List[Optional[TagValue]] = []
        for n in node_ids:
            info = self.tag_por_nodeid.get(n)
            if info is None or n not in leidos:
                salida.append(None)
                continue
            salida.append(TagValue(tag=info.full_name, value=leidos[n], data_type=info.data_type,
                                   timestamp=ahora, node_id=n))
        return salida

    async def read_tag(self, node_id: str) -> TagValue:
        vals = await self.read_tags([node_id])
        if not vals or vals[0] is None:
            raise KeyError(f"No se pudo leer '{node_id}'.")
        return vals[0]

    # ================================================================== #
    # Escritura (solo área OUT)
    # ================================================================== #
    async def write_tag(self, node_id: str, valor: object) -> TagValue:
        if self._sesion is None:
            raise RuntimeError("write_tag llamado sin conexión activa.")
        info = self.tag_por_nodeid.get(node_id)
        t = self._tags.get(node_id)
        if info is None or t is None:
            raise KeyError(f"El tag '{node_id}' no existe en este dispositivo.")
        if t.area != "OUT":
            raise PermissionError(
                f"'{info.full_name}' está en la ENTRADA (lo que el PLC envía a la PC): no se puede escribir. "
                f"Solo se escriben los tags del área OUT.")
        o = self._op
        if self._implicito and o["conexion"] != "exclusive_owner":
            raise PermissionError(
                f"La conexión con {self._host} es {o['conexion']}: no se envían salidas. Para escribir, "
                f"usa conexion = exclusive_owner (el backend pasa a ser el dueño de las salidas).")
        convertido = convertir(valor, info.data_type)
        base = bytearray(await self._leer_salida())
        if len(base) < t.offset + t.tamano:
            if self._salida_legible or (self._io is not None):
                raise PermissionError(
                    f"'{info.full_name}' cae fuera del bloque de salida ({len(base)} bytes).")
            base = base.ljust(max(o["tam_salida"], t.offset + t.tamano), b"\x00")
        trozo = codificar_enip(t, convertido, bytes(base[t.offset:t.offset + 1]), o["orden_bytes"])
        base[t.offset:t.offset + len(trozo)] = trozo
        if self._io is not None:
            self._io.salida[:] = base[:len(self._io.salida)]
        else:
            try:
                await self._sesion.escribir_assembly(o["salida"], bytes(base))
            except ErrorCip as exc:
                raise PermissionError(
                    f"El dispositivo rechazó la escritura del assembly de salida {o['salida']}: {exc}. Muchos "
                    f"gateways solo aceptan salidas por la conexión de E/S: usa modo = implicito y "
                    f"conexion = exclusive_owner.") from exc
        self._salida_cache = bytearray(base)
        logger.info("Escrito %s = %r en %s", info.full_name, convertido, self._host)
        return await self.read_tag(node_id)
