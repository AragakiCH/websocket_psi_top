# -*- coding: utf-8 -*-
"""
enip_protocolo.py
=================
Cliente EtherNet/IP (CIP) mínimo y asíncrono, sin dependencias: lo justo
para hablar con un ADAPTADOR (un gateway PROFIBUS DP ↔ EtherNet/IP, una
isla de E/S…) desde el backend, que hace de ORIGINADOR / SCANNER.

Dos maneras de obtener el bloque de datos del adaptador:

  EXPLÍCITA (TCP 44818, petición/respuesta)
      Get_Attribute_Single sobre el objeto Assembly (clase 0x04, instancia N,
      atributo 3 = datos). Set_Attribute_Single para escribir. No hace falta
      ser el scanner ni abrir conexión de E/S.

  IMPLÍCITA (conexión de E/S de clase 1: TCP 44818 para abrirla, UDP 2222
  para los datos cíclicos)
      Forward_Open al Connection Manager con los puntos de conexión
      (configuración, O→T, T→O). A partir de ahí el adaptador envía su bloque
      cada RPI por UDP y el originador envía el suyo (o un latido vacío si la
      conexión es Input Only / Listen Only). Forward_Close para cerrarla.

Vocabulario CIP (visto desde el originador, es decir, desde el backend):
    T→O  Target → Originator: lo que el adaptador NOS envía  (nuestra ENTRADA)
    O→T  Originator → Target: lo que NOSOTROS enviamos       (nuestra SALIDA)
    RPI  Requested Packet Interval: periodo del intercambio cíclico

Formato de los paquetes (todo little-endian; los DATOS de aplicación van tal
cual los puso el otro extremo, el orden de bytes lo decide el driver):

    Encapsulación (24 bytes): comando(2) longitud(2) sesión(4) estado(4)
                              contexto(8) opciones(4)
    SendRRData:  interfaz(4)=0 timeout(2) nº ítems(2)=2
                 ítem dirección nula (0x0000, 0)  ítem datos UCMM (0x00B2, n)
    Petición CIP: servicio(1) tamaño de ruta en palabras(1) ruta datos
    Respuesta CIP: servicio|0x80(1) 0(1) estado general(1) nº palabras ext(1) ext… datos
    E/S por UDP: nº ítems(2)=2
                 ítem dirección secuenciada (0x8002, 8): id conexión(4) secuencia(4)
                 ítem datos conectados (0x00B1, n): contador CIP(2) [cabecera run/idle(4)] datos
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import struct
import time
from typing import Callable, Dict, Optional, Tuple

logger = logging.getLogger("ethernetip")

PUERTO_TCP = 44818
PUERTO_UDP = 2222

CMD_LIST_IDENTITY = 0x0063
CMD_REGISTER_SESSION = 0x0065
CMD_UNREGISTER_SESSION = 0x0066
CMD_SEND_RR_DATA = 0x006F

SRV_GET_ATTRIBUTE_SINGLE = 0x0E
SRV_SET_ATTRIBUTE_SINGLE = 0x10
SRV_FORWARD_OPEN = 0x54
SRV_FORWARD_CLOSE = 0x4E

CLASE_IDENTITY = 0x01
CLASE_ASSEMBLY = 0x04
CLASE_CONNECTION_MANAGER = 0x06

_CABECERA = struct.Struct("<HHII8sI")

ESTADOS_ENCAP = {
    0x0001: "comando no soportado por el dispositivo",
    0x0002: "el dispositivo no tiene memoria para atender la petición",
    0x0003: "datos mal formados",
    0x0064: "sesión no válida (hay que registrarla de nuevo)",
    0x0065: "longitud no válida",
    0x0069: "versión de protocolo no soportada",
}

ESTADOS_CIP = {
    0x01: "fallo de conexión",
    0x02: "recurso no disponible",
    0x04: "error en la ruta (segmento no reconocido)",
    0x05: "destino desconocido: esa clase/instancia/atributo no existe en el dispositivo",
    0x08: "servicio no soportado por ese objeto",
    0x09: "valor de atributo no válido",
    0x0C: "el objeto no puede atender el servicio en su estado actual",
    0x0E: "atributo no modificable",
    0x0F: "sin permiso",
    0x10: "el dispositivo no puede atender el servicio en su estado actual",
    0x13: "faltan datos (tamaño menor que el del assembly)",
    0x14: "atributo no soportado",
    0x15: "sobran datos (tamaño mayor que el del assembly)",
    0x16: "el objeto no existe",
    0x20: "parámetro no válido",
}

#: Estado extendido del Forward_Open (estado general 0x01).
ESTADOS_FORWARD_OPEN = {
    0x0100: "la conexión ya está en uso (otro scanner, o una nuestra anterior que aún no caducó)",
    0x0103: "combinación de clase de transporte y disparo no soportada",
    0x0106: "conflicto de propiedad: otro scanner ya es dueño de las salidas (usa Input Only o Listen Only)",
    0x0107: "no se encontró la conexión a cerrar",
    0x0108: "tipo de conexión no válido",
    0x0109: "tamaño de conexión no válido",
    0x0110: "el dispositivo no está configurado para esa conexión",
    0x0111: "RPI no soportado (prueba un valor mayor)",
    0x0113: "el dispositivo no admite más conexiones",
    0x0114: "la clave electrónica (fabricante/producto) no coincide",
    0x0115: "la clave electrónica (tipo de dispositivo) no coincide",
    0x0116: "la clave electrónica (revisión) no coincide",
    0x0117: "punto de conexión no válido: revisa las instancias de assembly (entrada / salida / configuración)",
    0x0118: "formato de configuración no válido",
    0x0119: "Listen Only sin una conexión dueña activa: tiene que haber otro scanner conectado",
    0x011A: "el dispositivo no admite más conexiones a ese objeto",
    0x0123: "tipo de conexión O→T no válido",
    0x0124: "tipo de conexión T→O no válido",
    0x0126: "tamaño de la configuración no válido",
    0x0127: "tamaño O→T no válido (revisa el tamaño de la salida y la cabecera run/idle)",
    0x0128: "tamaño T→O no válido (revisa el tamaño de la entrada)",
    0x0129: "ruta de configuración no válida (instancia de configuración)",
    0x012A: "ruta de consumo no válida: la instancia de salida (O→T) no existe o no admite conexión",
    0x012B: "ruta de producción no válida: la instancia de entrada (T→O) no existe o no admite conexión",
    0x012F: "combinación de instancias incoherente: configuración / salida / entrada no forman una conexión "
            "válida en este dispositivo (revisa las tres y el tipo: dueño, Input Only o Listen Only)",
    0x0130: "formato de los datos de consumo (O→T) incoherente",
    0x0131: "formato de los datos de producción (T→O) incoherente",
    0x0203: "la conexión caducó",
    0x0204: "sin respuesta a la petición no conectada",
    0x0315: "segmento no válido en la ruta de conexión",
}


class ErrorEnip(Exception):
    """Fallo de encapsulación o de transporte."""


class ErrorCip(ErrorEnip):
    """El dispositivo respondió con un estado CIP distinto de 0."""

    def __init__(self, servicio: int, estado: int, extendido: Tuple[int, ...] = (), datos: bytes = b"") -> None:
        self.servicio, self.estado, self.extendido, self.datos = servicio, estado, tuple(extendido), datos
        ext = extendido[0] if extendido else None
        if servicio in (SRV_FORWARD_OPEN, SRV_FORWARD_CLOSE) and ext is not None:
            texto = ESTADOS_FORWARD_OPEN.get(ext, "motivo no documentado")
            detalle = f"estado extendido 0x{ext:04X}: {texto}"
        else:
            detalle = ESTADOS_CIP.get(estado, "motivo no documentado")
            if ext is not None:
                detalle += f" (extendido 0x{ext:04X})"
        super().__init__(f"CIP 0x{estado:02X}: {detalle}")


# ====================================================================== #
# Rutas (EPATH) y piezas de mensaje
# ====================================================================== #
def _segmento(tipo8: int, valor: int) -> bytes:
    """Segmento lógico de 8 o 16 bits (clase 0x20, instancia 0x24, atributo 0x30, punto de conexión 0x2C)."""
    if valor < 0 or valor > 0xFFFF:
        raise ValueError(f"Valor {valor} fuera de rango para una ruta CIP.")
    if valor <= 0xFF:
        return bytes((tipo8, valor))
    return bytes((tipo8 | 0x01, 0)) + struct.pack("<H", valor)


def ruta(clase: int, instancia: int, atributo: Optional[int] = None) -> bytes:
    """EPATH clase/instancia[/atributo], p. ej. Assembly 100, atributo 3 → 20 04 24 64 30 03."""
    r = _segmento(0x20, clase) + _segmento(0x24, instancia)
    if atributo is not None:
        r += _segmento(0x30, atributo)
    return r


def ruta_conexion(config: int, o2t: int, t2o: int) -> bytes:
    """Ruta de aplicación del Forward_Open: Assembly, instancia de configuración y los dos puntos de conexión."""
    return _segmento(0x20, CLASE_ASSEMBLY) + _segmento(0x24, config) + _segmento(0x2C, o2t) + _segmento(0x2C, t2o)


def peticion_cip(servicio: int, ruta_: bytes, datos: bytes = b"") -> bytes:
    if len(ruta_) % 2:
        raise ValueError("La ruta CIP debe tener un número par de bytes.")
    return bytes((servicio, len(ruta_) // 2)) + ruta_ + datos


def interpretar_respuesta_cip(mensaje: bytes, servicio: int) -> bytes:
    """Devuelve los datos de la respuesta o lanza ErrorCip."""
    if len(mensaje) < 4:
        raise ErrorEnip("Respuesta CIP demasiado corta.")
    estado, n_ext = mensaje[2], mensaje[3]
    fin_ext = 4 + 2 * n_ext
    extendido = struct.unpack_from(f"<{n_ext}H", mensaje, 4) if n_ext else ()
    datos = mensaje[fin_ext:]
    if estado not in (0x00,):
        raise ErrorCip(servicio, estado, extendido, datos)
    return datos


def parametros_red(tamano: int, tipo: int = 2, prioridad: int = 2, variable: bool = False) -> int:
    """
    Network Connection Parameters de 16 bits:
      tipo       0 nulo · 1 multicast · 2 punto a punto
      prioridad  0 baja · 1 alta · 2 programada · 3 urgente
      variable   tamaño fijo (False) o variable
      tamano     bytes del paquete (contador CIP + cabecera + datos), 0..511
    """
    if not 0 <= tamano <= 0x1FF:
        raise ValueError(f"Tamaño de conexión {tamano} fuera de rango (0..511 bytes).")
    return ((tipo & 0x3) << 13) | ((prioridad & 0x3) << 10) | ((1 if variable else 0) << 9) | tamano


def interpretar_identidad(datos: bytes) -> dict:
    """Ítem de identidad de ListIdentity (0x000C) → dict legible."""
    if len(datos) < 2:
        return {}
    n, pos = struct.unpack_from("<H", datos, 0)[0], 2
    for _ in range(n):
        tipo, longitud = struct.unpack_from("<HH", datos, pos)
        pos += 4
        item = datos[pos:pos + longitud]
        pos += longitud
        if tipo != 0x000C or len(item) < 33:
            continue
        ver = struct.unpack_from("<H", item, 0)[0]
        ip = ".".join(str(b) for b in item[6:10])
        fabricante, tipo_disp, producto = struct.unpack_from("<HHH", item, 18)
        rev_mayor, rev_menor = item[24], item[25]
        estado, serie = struct.unpack_from("<HI", item, 26)
        ln = item[32]
        nombre = item[33:33 + ln].decode("latin-1", "replace").strip()
        return {"producto": nombre, "fabricante_id": fabricante, "tipo_dispositivo": tipo_disp,
                "codigo_producto": producto, "revision": f"{rev_mayor}.{rev_menor}", "serie": f"{serie:08X}",
                "estado": estado, "ip_declarada": ip, "version_encapsulacion": ver}
    return {}


# ====================================================================== #
# Sesión TCP (mensajería explícita y gestión de conexiones)
# ====================================================================== #
class SesionEnip:
    """Una sesión de encapsulación registrada con un dispositivo. Serializa las peticiones."""

    def __init__(self, host: str, puerto: int = PUERTO_TCP, timeout: float = 5.0) -> None:
        self.host, self.puerto, self.timeout = host, int(puerto), float(timeout)
        self._lector: Optional[asyncio.StreamReader] = None
        self._escritor: Optional[asyncio.StreamWriter] = None
        self._lock = asyncio.Lock()
        self.sesion = 0
        self.ip_local = ""

    @property
    def abierta(self) -> bool:
        return self._escritor is not None and not self._escritor.is_closing() and self.sesion != 0

    async def abrir(self) -> None:
        try:
            self._lector, self._escritor = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.puerto), self.timeout)
        except asyncio.TimeoutError as exc:
            raise ConnectionError(f"sin respuesta de {self.host}:{self.puerto} en {self.timeout:.0f} s") from exc
        nombre = self._escritor.get_extra_info("sockname")
        self.ip_local = nombre[0] if nombre else ""
        _cmd, sesion, datos = await self._transaccion(CMD_REGISTER_SESSION, struct.pack("<HH", 1, 0), sesion=0)
        if not sesion:
            raise ErrorEnip("El dispositivo no asignó sesión al registrarla.")
        self.sesion = sesion

    async def cerrar(self) -> None:
        escritor, self._escritor, self._lector = self._escritor, None, None
        sesion, self.sesion = self.sesion, 0
        if escritor is None:
            return
        try:
            if sesion and not escritor.is_closing():
                escritor.write(_CABECERA.pack(CMD_UNREGISTER_SESSION, 0, sesion, 0, b"\x00" * 8, 0))
                await asyncio.wait_for(escritor.drain(), 1.0)
        except Exception:  # noqa: BLE001
            pass
        try:
            escritor.close()
            await asyncio.wait_for(escritor.wait_closed(), 1.0)
        except Exception:  # noqa: BLE001
            pass

    async def _transaccion(self, comando: int, datos: bytes, sesion: Optional[int] = None) -> Tuple[int, int, bytes]:
        if self._escritor is None or self._lector is None:
            raise ConnectionError("La sesión EtherNet/IP no está abierta.")
        contexto = os.urandom(8)
        async with self._lock:
            try:
                self._escritor.write(_CABECERA.pack(comando, len(datos), self.sesion if sesion is None else sesion,
                                                    0, contexto, 0) + datos)
                await asyncio.wait_for(self._escritor.drain(), self.timeout)
                cab = await asyncio.wait_for(self._lector.readexactly(_CABECERA.size), self.timeout)
                cmd, longitud, ses, estado, _ctx, _opc = _CABECERA.unpack(cab)
                cuerpo = await asyncio.wait_for(self._lector.readexactly(longitud), self.timeout) if longitud else b""
            except asyncio.TimeoutError as exc:
                raise ConnectionError(f"{self.host} no respondió en {self.timeout:.0f} s") from exc
            except (asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
                raise ConnectionError(f"se cortó la conexión con {self.host}: {exc}") from exc
        if estado:
            raise ErrorEnip(f"Encapsulación 0x{estado:04X}: {ESTADOS_ENCAP.get(estado, 'error no documentado')}")
        return cmd, ses, cuerpo

    async def identidad(self) -> dict:
        """ListIdentity por la propia conexión TCP: quién es el dispositivo. También sirve de latido."""
        _cmd, _ses, datos = await self._transaccion(CMD_LIST_IDENTITY, b"")
        return interpretar_identidad(datos)

    async def cip(self, servicio: int, ruta_: bytes, datos: bytes = b"") -> bytes:
        """Petición no conectada (UCMM) por SendRRData. Devuelve los datos de la respuesta."""
        mensaje = peticion_cip(servicio, ruta_, datos)
        cuerpo = struct.pack("<IHH", 0, int(self.timeout) or 1, 2) + struct.pack("<HH", 0x0000, 0) + \
            struct.pack("<HH", 0x00B2, len(mensaje)) + mensaje
        _cmd, _ses, resp = await self._transaccion(CMD_SEND_RR_DATA, cuerpo)
        if len(resp) < 8:
            raise ErrorEnip("Respuesta SendRRData demasiado corta.")
        n = struct.unpack_from("<H", resp, 6)[0]
        pos = 8
        for _ in range(n):
            tipo, longitud = struct.unpack_from("<HH", resp, pos)
            pos += 4
            if tipo == 0x00B2:
                return interpretar_respuesta_cip(resp[pos:pos + longitud], servicio)
            pos += longitud
        raise ErrorEnip("La respuesta no trae el ítem de datos (0x00B2).")

    async def leer_assembly(self, instancia: int) -> bytes:
        """Datos (atributo 3) de una instancia del objeto Assembly."""
        return await self.cip(SRV_GET_ATTRIBUTE_SINGLE, ruta(CLASE_ASSEMBLY, instancia, 3))

    async def escribir_assembly(self, instancia: int, datos: bytes) -> None:
        await self.cip(SRV_SET_ATTRIBUTE_SINGLE, ruta(CLASE_ASSEMBLY, instancia, 3), bytes(datos))

    # ------------------------------------------------------------------ #
    # Conexión de E/S (clase 1)
    # ------------------------------------------------------------------ #
    async def forward_open(self, *, config: int, o2t: int, t2o: int, tam_o2t: int, tam_t2o: int,
                           rpi_ms: float, cabecera_run_idle: bool = True, multicast_t2o: bool = False,
                           multiplicador: int = 2, serie_conexion: Optional[int] = None,
                           serie_originador: int = 0x50534954, fabricante: int = 0xFFFE,
                           puerto_udp_local: int = PUERTO_UDP) -> dict:
        """
        Abre una conexión de E/S cíclica. `tam_o2t` / `tam_t2o` son los bytes
        de DATOS de aplicación (0 en O→T = latido: Input Only / Listen Only).
        Devuelve los ids de conexión y los intervalos reales que fija el dispositivo.
        """
        rpi_us = max(1000, int(rpi_ms * 1000))
        serie_conexion = serie_conexion if serie_conexion is not None else random.randint(1, 0xFFFE)
        id_t2o = random.randint(0x00010000, 0x7FFFFFFF)          # lo elige el originador
        latido = tam_o2t == 0
        tam_paquete_o2t = 2 + (0 if latido else (4 if cabecera_run_idle else 0) + tam_o2t)
        tam_paquete_t2o = 2 + tam_t2o
        aplicacion = ruta_conexion(config, o2t, t2o)
        cuerpo = struct.pack(
            "<BBIIHHIB3sIHIHBB",
            0x0A, 0x0E,                       # prioridad/tick y ticks de timeout de la petición
            0, id_t2o,                        # id O→T (lo pone el destino), id T→O (el nuestro)
            serie_conexion, fabricante, serie_originador,
            multiplicador & 0x07, b"\x00\x00\x00",
            rpi_us, parametros_red(tam_paquete_o2t, tipo=2),
            rpi_us, parametros_red(tam_paquete_t2o, tipo=1 if multicast_t2o else 2),
            0x01,                             # clase 1, cíclica, cliente
            len(aplicacion) // 2) + aplicacion
        ruta_cm = ruta(CLASE_CONNECTION_MANAGER, 1)
        if puerto_udp_local != PUERTO_UDP:
            # Ítem Sockaddr Info T→O: pedimos que nos envíe a un puerto UDP distinto del 2222
            # (pruebas con el simulador). Los equipos reales usan el 2222.
            datos = await self._forward_open_con_sockaddr(ruta_cm, cuerpo, puerto_udp_local)
        else:
            datos = await self.cip(SRV_FORWARD_OPEN, ruta_cm, cuerpo)
        if len(datos) < 26:
            raise ErrorEnip("Respuesta de Forward_Open demasiado corta.")
        id_o2t, id_t2o_resp, _serie, _fab, _so, api_o2t, api_t2o = struct.unpack_from("<IIHHIII", datos, 0)
        return {"id_o2t": id_o2t, "id_t2o": id_t2o_resp or id_t2o, "serie_conexion": serie_conexion,
                "fabricante": fabricante, "serie_originador": serie_originador,
                "api_o2t_ms": api_o2t / 1000.0, "api_t2o_ms": api_t2o / 1000.0,
                "multiplicador": multiplicador, "ruta": aplicacion, "latido": latido,
                "cabecera_run_idle": cabecera_run_idle and not latido}

    async def _forward_open_con_sockaddr(self, ruta_cm: bytes, cuerpo: bytes, puerto: int) -> bytes:
        mensaje = peticion_cip(SRV_FORWARD_OPEN, ruta_cm, cuerpo)
        sockaddr = struct.pack(">HH4s8s", 2, puerto, b"\x00\x00\x00\x00", b"\x00" * 8)   # sin_family, puerto, addr, zero
        paquete = struct.pack("<IHH", 0, int(self.timeout) or 1, 3) + struct.pack("<HH", 0x0000, 0) + \
            struct.pack("<HH", 0x00B2, len(mensaje)) + mensaje + struct.pack("<HH", 0x8001, 16) + sockaddr
        _cmd, _ses, resp = await self._transaccion(CMD_SEND_RR_DATA, paquete)
        n = struct.unpack_from("<H", resp, 6)[0]
        pos = 8
        for _ in range(n):
            tipo, longitud = struct.unpack_from("<HH", resp, pos)
            pos += 4
            if tipo == 0x00B2:
                return interpretar_respuesta_cip(resp[pos:pos + longitud], SRV_FORWARD_OPEN)
            pos += longitud
        raise ErrorEnip("La respuesta no trae el ítem de datos (0x00B2).")

    async def forward_close(self, conexion: dict) -> None:
        aplicacion = conexion["ruta"]
        cuerpo = struct.pack("<BBHHIBB", 0x0A, 0x0E, conexion["serie_conexion"], conexion["fabricante"],
                             conexion["serie_originador"], len(aplicacion) // 2, 0) + aplicacion
        await self.cip(SRV_FORWARD_CLOSE, ruta(CLASE_CONNECTION_MANAGER, 1), cuerpo)


# ====================================================================== #
# UDP: un único socket (2222) compartido por todas las conexiones de E/S
# ====================================================================== #
def paquete_io(id_conexion: int, secuencia: int, contador: int, datos: bytes,
               cabecera_run_idle: bool = False, run: bool = True) -> bytes:
    """Paquete cíclico de clase 1 listo para UDP."""
    carga = struct.pack("<H", contador & 0xFFFF)
    if cabecera_run_idle:
        carga += struct.pack("<I", 1 if run else 0)
    carga += bytes(datos)
    return struct.pack("<HHHIIHH", 2, 0x8002, 8, id_conexion, secuencia & 0xFFFFFFFF, 0x00B1, len(carga)) + carga


def interpretar_io(paquete: bytes) -> Optional[Tuple[int, int, bytes]]:
    """(id de conexión, secuencia, carga del ítem de datos conectados) o None si no es un paquete de E/S."""
    if len(paquete) < 18:
        return None
    try:
        n = struct.unpack_from("<H", paquete, 0)[0]
        pos, id_con, sec, carga = 2, None, 0, None
        for _ in range(n):
            tipo, longitud = struct.unpack_from("<HH", paquete, pos)
            pos += 4
            if tipo == 0x8002 and longitud >= 8:
                id_con, sec = struct.unpack_from("<II", paquete, pos)
            elif tipo == 0x00B1:
                carga = paquete[pos:pos + longitud]
            pos += longitud
        if id_con is None or carga is None:
            return None
        return id_con, sec, carga
    except struct.error:
        return None


class _ProtocoloUdp(asyncio.DatagramProtocol):
    def __init__(self, mux: "MuxUdp") -> None:
        self.mux = mux

    def datagram_received(self, data: bytes, addr) -> None:
        r = interpretar_io(data)
        if r is None:
            return
        id_con, sec, carga = r
        cb = self.mux.receptores.get(id_con)
        if cb is not None:
            try:
                cb(sec, carga, addr)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Error tratando un paquete de E/S: %s", exc)

    def error_received(self, exc) -> None:  # ICMP port unreachable, etc.
        logger.debug("UDP EtherNet/IP: %s", exc)


class MuxUdp:
    """
    El socket UDP de E/S. EtherNet/IP fija el puerto 2222 para TODOS los
    dispositivos, así que el proceso solo puede tener uno: se comparte y los
    paquetes se reparten por id de conexión T→O.
    """

    _instancias: Dict[Tuple[int, int], "MuxUdp"] = {}

    def __init__(self, puerto: int) -> None:
        self.puerto = puerto
        self.receptores: Dict[int, Callable[[int, bytes, tuple], None]] = {}
        self._transporte: Optional[asyncio.DatagramTransport] = None
        self._usuarios = 0

    @classmethod
    async def obtener(cls, puerto: int = PUERTO_UDP) -> "MuxUdp":
        bucle = asyncio.get_running_loop()
        clave = (id(bucle), int(puerto))
        mux = cls._instancias.get(clave)
        if mux is None or mux._transporte is None or mux._transporte.is_closing():
            mux = cls(int(puerto))
            try:
                mux._transporte, _ = await bucle.create_datagram_endpoint(
                    lambda: _ProtocoloUdp(mux), local_addr=("0.0.0.0", int(puerto)), reuse_port=False)
            except OSError as exc:
                raise ConnectionError(
                    f"No se pudo abrir el puerto UDP {puerto} para la E/S cíclica de EtherNet/IP: {exc}. "
                    f"¿Hay otro scanner EtherNet/IP en esta máquina? En Docker, publica el puerto "
                    f"({puerto}:{puerto}/udp).") from exc
            cls._instancias[clave] = mux
        mux._usuarios += 1
        return mux

    def registrar(self, id_t2o: int, receptor: Callable[[int, bytes, tuple], None]) -> None:
        self.receptores[id_t2o] = receptor

    def quitar(self, id_t2o: int) -> None:
        self.receptores.pop(id_t2o, None)

    def enviar(self, paquete: bytes, destino: Tuple[str, int]) -> None:
        if self._transporte is not None and not self._transporte.is_closing():
            self._transporte.sendto(paquete, destino)

    def soltar(self) -> None:
        self._usuarios -= 1
        if self._usuarios <= 0 and self._transporte is not None:
            self._transporte.close()
            self._transporte = None
            for k, v in list(self._instancias.items()):
                if v is self:
                    self._instancias.pop(k, None)


class ConexionIo:
    """
    Una conexión de E/S abierta: envía el paquete O→T cada intervalo y guarda
    el último T→O recibido. `al_recibir(datos)` se llama con cada bloque nuevo.
    """

    def __init__(self, sesion: SesionEnip, mux: MuxUdp, info: dict, tam_salida: int,
                 puerto_udp_destino: int = PUERTO_UDP,
                 al_recibir: Optional[Callable[[bytes], None]] = None) -> None:
        self.sesion, self.mux, self.info = sesion, mux, info
        self.salida = bytearray(tam_salida)
        self.entrada = b""
        self.ultima_rx = 0.0
        self.paquetes_rx = 0
        self.paquetes_tx = 0
        self.run = True
        self._destino = (sesion.host, int(puerto_udp_destino))
        self._al_recibir = al_recibir
        self._tarea: Optional[asyncio.Task] = None
        self._secuencia = 0
        self._contador = 0
        self.abierta = True
        mux.registrar(info["id_t2o"], self._recibido)

    @property
    def timeout_s(self) -> float:
        """Tiempo sin paquetes T→O tras el cual la conexión se da por caída (RPI × 4 × 2^multiplicador)."""
        return max(1.0, self.info["api_t2o_ms"] / 1000.0 * 4 * (2 ** self.info["multiplicador"]))

    def iniciar(self) -> None:
        self._tarea = asyncio.create_task(self._bucle_envio())

    def _recibido(self, _secuencia: int, carga: bytes, _addr) -> None:
        if len(carga) < 2:
            return
        self.entrada = bytes(carga[2:])           # sin el contador CIP de 16 bits
        self.ultima_rx = time.monotonic()
        self.paquetes_rx += 1
        if self._al_recibir is not None:
            self._al_recibir(self.entrada)

    async def _bucle_envio(self) -> None:
        periodo = max(0.002, self.info["api_o2t_ms"] / 1000.0)
        siguiente = time.monotonic()
        try:
            while self.abierta:
                self._secuencia += 1
                self._contador += 1
                datos = b"" if self.info["latido"] else bytes(self.salida)
                self.mux.enviar(paquete_io(self.info["id_o2t"], self._secuencia, self._contador, datos,
                                           cabecera_run_idle=self.info["cabecera_run_idle"], run=self.run),
                                self._destino)
                self.paquetes_tx += 1
                siguiente += periodo
                espera = siguiente - time.monotonic()
                if espera < -periodo:              # vamos tarde: no acumular retraso
                    siguiente = time.monotonic()
                    espera = 0
                await asyncio.sleep(max(0.0, espera))
        except asyncio.CancelledError:
            pass

    async def cerrar(self) -> None:
        self.abierta = False
        self.mux.quitar(self.info["id_t2o"])
        if self._tarea is not None:
            self._tarea.cancel()
            try:
                await self._tarea
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._tarea = None
        try:
            if self.sesion.abierta:
                await self.sesion.forward_close(self.info)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Forward_Close: %s", exc)
        self.mux.soltar()


async def identificar(host: str, puerto: int = PUERTO_TCP, timeout: float = 3.0) -> dict:
    """Abre una sesión, pregunta la identidad y cierra. Para el alta y el diagnóstico."""
    s = SesionEnip(host, puerto, timeout)
    await s.abrir()
    try:
        return await s.identidad()
    finally:
        await s.cerrar()
