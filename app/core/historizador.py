# -*- coding: utf-8 -*-
"""
historizador.py
===============
Lleva los valores de los PLCs que ya viajan por el WebSocket a la base de
datos: cada lectura es una fila de `Plc_VR` y, enlazada a ella, una fila de
`VR_maquina` con el tag, el tipo y el PLC de origen.

NO abre una segunda sesión con el PLC: se registra como OBSERVADOR del
`ConnectionManager` y ve exactamente los mismos mensajes que las pantallas.

CONFIGURACIÓN (persistida en datos/historizador.json)
    activo        ¿está grabando?
    id_usuario    usuario al que se atribuyen las lecturas (opcional: NULL en la BD)
    id_turnos     turno en el que se registran (opcional: NULL en la BD)
    modo          "cambios"   -> una fila por cada cambio que llega del PLC
                  "muestreo"  -> una fila por tag cada `intervalo_ms`, cambie o no
                                 (tabla regular, ideal para gráficos y Excel)
    intervalo_ms  periodo del modo muestreo
    tags          qué tags se guardan y con qué nombre de máquina/variable/unidad:
                  [{plc_id, tag, maquina, variable, unidad, activo}]

ESCRITURA EN LOTES. Las filas se encolan y un escritor las inserta cada
`lote_s` segundos o al juntar `lote_max`, en una transacción. Con la BD
caída la cola aguanta hasta `cola_max` filas y luego descarta las más
antiguas (se cuenta en `descartadas`): un PLC a 100 ms no puede esperar a
que vuelva el NAS.

DOS CAPAS QUE CONVIVEN
----------------------
MANUAL      la lista `tags` de arriba: la elige el usuario (PUT/POST
            /historico/tags) y graba mientras `activo` (POST /historico/iniciar),
            con el usuario y el turno indicados. PUT la reemplaza; no toca la
            otra capa.
AUTOMÁTICA  las variables del MODELO DE PLANTA, siempre, sin que nadie las
            elija ni pulse nada (`automatico.activo`). Cada variable tiene una
            CLASE que decide cada cuánto se guarda:

              estado     estado_maquina          al cambiar + latido cada 60 s
              turno      banderas BOOL de turno  al cambiar + latido cada hora
              velocidad  m/min                   cada 10 s
              contador   contadores, horas,      cada 60 s, solo si cambió
                         horómetro, %            (y un latido cada 15 min)

            Las muestras van alineadas al reloj (segundos 0, 10, 20…) y solo
            se guardan con el PLC en línea: un PLC caído deja un HUECO en el
            histórico, que es lo que las consultas enseñan como «sin datos».
            El LATIDO es lo que permite distinguir «no cambió» de «no se sabía».

SIN FILAS REPETIDAS. Si un tag está en las dos capas con la misma máquina y
variable, es UNA sola serie: se apunta la última escritura de cada serie y
la capa automática no escribe lo que la manual acaba de escribir (ni un
cambio que la manual ya recogió, ni una muestra dentro del mismo intervalo).

RETENCIÓN. Una tarea revisa cada `retencion.cada_min` cuántas filas hay y
cuánto ocupan (GET /historico → `almacenamiento`) y purga lo más antiguo:
por edad (`retencion.dias`) y por tamaño (`retencion.tamano_max_mb`), en
lotes cortos para no bloquear las inserciones.

El tope de tamaño se aplica en FILAS, no mirando el fichero: en PostgreSQL
el fichero no encoge al borrar (el hueco se reutiliza), así que comparar su
tamaño con el tope haría purgar en cada revisión. Se guarda lo que ocupa
una fila cuando la tabla no tiene huecos (`retencion.bytes_por_fila`, el
mínimo observado) y con eso se sabe cuántas filas caben en el tope.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from app.db.repositorios import PlcVrRepo, TurnosRepo, UsuariosRepo
from app.stores.base import escribir_json_atomico, leer_json_tolerante

logger = logging.getLogger("historizador")

FICHERO = "historizador.json"
MODOS = ("cambios", "muestreo")

# ---- capa automática: cómo se guarda cada clase de variable del modelo ---- #
CLASES_AUTO: Dict[str, dict] = {
    "estado":    {"modo": "cambios",  "intervalo_s": 0,  "latido_s": 60,   "solo_si_cambia": True},
    "turno":     {"modo": "cambios",  "intervalo_s": 0,  "latido_s": 3600, "solo_si_cambia": True},
    "velocidad": {"modo": "muestreo", "intervalo_s": 10, "latido_s": 0,    "solo_si_cambia": False},
    "contador":  {"modo": "muestreo", "intervalo_s": 60, "latido_s": 900,  "solo_si_cambia": True},
}
RETENCION_DEFECTO = {"dias": 0, "tamano_max_mb": 7000, "cada_min": 60}
LOTE_PURGA = 5000
PURGA_MAX_POR_CICLO = 2_000_000
FECHA_TOPE = "9999-12-31 00:00:00.000"


def _clase_valida(nombre: str, cfg: dict, base: Optional[dict] = None) -> dict:
    """Mezcla y valida la configuración de una clase (o de una variable suelta)."""
    salida = dict(base or {})
    for k, v in (cfg or {}).items():
        if v is None:
            continue
        if k == "modo":
            if v not in MODOS:
                raise ValueError(f"{nombre}: modo '{v}' no válido. Usa: {', '.join(MODOS)}.")
            salida[k] = v
        elif k in ("intervalo_s", "latido_s"):
            n = int(v)
            if n < 0 or n > 86_400:
                raise ValueError(f"{nombre}: {k} debe estar entre 0 y 86400 segundos.")
            salida[k] = n
        elif k in ("solo_si_cambia", "guardar"):
            salida[k] = bool(v)
        elif k == "clase":
            if v not in CLASES_AUTO:
                raise ValueError(f"{nombre}: clase '{v}' no válida. Usa: {', '.join(CLASES_AUTO)}.")
            salida[k] = v
        else:
            raise ValueError(f"{nombre}: '{k}' no es una opción (modo, intervalo_s, latido_s, solo_si_cambia).")
    if salida.get("modo") == "muestreo" and int(salida.get("intervalo_s") or 0) < 1:
        raise ValueError(f"{nombre}: en modo muestreo, intervalo_s tiene que ser al menos 1.")
    return salida


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


def _a_numero(valor: Any) -> Optional[float]:
    if isinstance(valor, bool):
        return 1.0 if valor else 0.0
    if isinstance(valor, (int, float)):
        return float(valor)
    if isinstance(valor, str):
        try:
            return float(valor.strip().replace(",", "."))
        except ValueError:
            return None
    return None


def _fecha_local(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


def _fecha_sql(ts: Optional[str]) -> str:
    """ISO del mensaje (UTC) -> 'YYYY-MM-DD HH:MM:SS.mmm' en hora local del servidor."""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else _ahora()
    except ValueError:
        dt = _ahora()
    if dt.tzinfo is not None:
        dt = dt.astimezone()          # hora local del backend (TZ del contenedor)
    return dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


class Historizador:
    def __init__(self, carpeta: Path, manager, plc_vr: PlcVrRepo, turnos: TurnosRepo,
                 usuarios: UsuariosRepo, cola_max: int = 50_000, snapshot_fn=None,
                 fuente_auto_fn: Optional[Callable[[], List[dict]]] = None,
                 salud_fn: Optional[Callable[[], Optional[Set[str]]]] = None,
                 bd_lista_fn: Optional[Callable[[], bool]] = None) -> None:
        self._ruta = carpeta / FICHERO
        self._manager = manager
        self._snapshot_fn = snapshot_fn      # para sembrar el modo muestreo con los últimos valores
        self._repo = plc_vr
        self._turnos = turnos
        self._usuarios = usuarios
        self._cola_max = cola_max
        # Capa automática: de dónde sale su lista (el modelo de planta), qué PLC están
        # en línea (None = no se sabe: se dan todos por buenos) y si hay BD configurada.
        self._fuente_auto_fn = fuente_auto_fn
        self._salud_fn = salud_fn
        self._bd_lista_fn = bd_lista_fn

        cfg = leer_json_tolerante(self._ruta, {}) or {}
        self.activo: bool = bool(cfg.get("activo", False))
        self.id_usuario: Optional[int] = cfg.get("id_usuario")
        self.id_turnos: Optional[int] = cfg.get("id_turnos")
        self.modo: str = cfg.get("modo") if cfg.get("modo") in MODOS else "cambios"
        self.intervalo_ms: int = max(100, int(cfg.get("intervalo_ms") or 1000))
        self.lote_max: int = max(1, int(cfg.get("lote_max") or 500))
        self.lote_s: float = max(0.2, float(cfg.get("lote_s") or 2.0))
        self.tags: List[dict] = [t for t in cfg.get("tags", []) if isinstance(t, dict)]
        self._indice: Dict[tuple, dict] = {}
        self._series_manuales: Set[Tuple[str, str]] = set()
        self._reindexar()

        # ---- capa automática ----
        auto = cfg.get("automatico") if isinstance(cfg.get("automatico"), dict) else {}
        self.auto_activo: bool = bool(auto.get("activo", True))
        self.auto_vr_maquina: bool = bool(auto.get("vr_maquina", False))
        self.auto_clases: Dict[str, dict] = {k: dict(v) for k, v in CLASES_AUTO.items()}
        for nombre, c in (auto.get("clases") or {}).items():
            if nombre in self.auto_clases and isinstance(c, dict):
                try:
                    self.auto_clases[nombre] = _clase_valida(nombre, c, self.auto_clases[nombre])
                except ValueError as exc:
                    logger.warning("historizador.json: clase automática ignorada (%s).", exc)
        self.auto_variables: Dict[str, dict] = {k: dict(v) for k, v in (auto.get("variables") or {}).items()
                                                if isinstance(v, dict)}
        self._auto: Dict[tuple, dict] = {}           # (plc_id, tag) → entrada con su cadencia resuelta
        self._auto_valores: Dict[tuple, dict] = {}   # último mensaje visto de cada tag automático
        self._auto_refresco = 0.0                    # cuándo se pidió la lista al modelo (monotonic)
        self._auto_prisa = 5                         # refrescos «rápidos» que quedan (ver _tic_automatico)
        self._auto_actualizado = ""
        self._plcs_validos: Optional[Set[str]] = None
        # Última escritura de cada serie (maquina, variable), la haga la capa que la haga:
        # (cuándo —monotonic—, valor). Es lo que evita filas repetidas entre capas.
        self._escrito: Dict[Tuple[str, str], Tuple[float, float]] = {}
        self.auto_encoladas = 0
        self.auto_cedidas = 0                        # muestras que no se escribieron porque ya lo hizo la manual

        # ---- retención y almacenamiento ----
        ret = cfg.get("retencion") if isinstance(cfg.get("retencion"), dict) else {}
        self.retencion: Dict[str, int] = {
            "dias": max(0, int(ret.get("dias", RETENCION_DEFECTO["dias"]) or 0)),
            "tamano_max_mb": max(0, int(ret.get("tamano_max_mb", RETENCION_DEFECTO["tamano_max_mb"]) or 0)),
            "cada_min": max(1, int(ret.get("cada_min", RETENCION_DEFECTO["cada_min"]) or 60)),
        }
        # Bytes que ocupa una lectura con la tabla sin huecos (ver la cabecera, RETENCIÓN). 0 = aún no medido.
        self._bytes_por_fila: float = max(0.0, float(ret.get("bytes_por_fila") or 0.0))
        self._almacenamiento: Dict[str, Any] = {}
        self._almacenamiento_t = 0.0
        self.ultima_revision = ""
        self.ultima_purga: Dict[str, Any] = {}
        self.error_mantenimiento = ""
        self._purgando = False
        self._parando = False

        self._cola: Deque[dict] = deque()
        self._ultimos: Dict[tuple, dict] = {}     # para el modo muestreo
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._escritor: Optional[asyncio.Task] = None
        self._muestreador: Optional[asyncio.Task] = None
        self._automatico: Optional[asyncio.Task] = None
        self._mantenimiento: Optional[asyncio.Task] = None
        self._running = False

        self.encoladas = 0
        self.insertadas = 0
        self.descartadas = 0
        self.no_numericas = 0
        self.repetidas = 0
        self.ultimo_insert: str = ""
        self.ultimo_error: str = ""

    # ------------------------------------------------------------------ #
    # Configuración
    # ------------------------------------------------------------------ #
    def _reindexar(self) -> None:
        self._indice = {(t["plc_id"], t["tag"]): t for t in self.tags
                        if t.get("activo", True) and t.get("plc_id") and t.get("tag")}
        self._series_manuales = {(t.get("maquina"), t.get("variable")) for t in self._indice.values()}

    def _guardar(self) -> None:
        escribir_json_atomico(self._ruta, {
            "activo": self.activo, "id_usuario": self.id_usuario, "id_turnos": self.id_turnos,
            "modo": self.modo, "intervalo_ms": self.intervalo_ms,
            "lote_max": self.lote_max, "lote_s": self.lote_s, "tags": self.tags,
            "automatico": {"activo": self.auto_activo, "vr_maquina": self.auto_vr_maquina,
                           "clases": self.auto_clases, "variables": self.auto_variables},
            "retencion": {**self.retencion, "bytes_por_fila": self._bytes_por_fila}})

    def fijar_tags(self, tags: List[dict]) -> List[dict]:
        """Reemplaza la lista completa de tags a historizar."""
        limpios: List[dict] = []
        vistos = set()
        for t in tags:
            plc_id, tag = (t.get("plc_id") or "").strip(), (t.get("tag") or "").strip()
            if not plc_id or not tag or (plc_id, tag) in vistos:
                continue
            vistos.add((plc_id, tag))
            limpios.append({
                "plc_id": plc_id, "tag": tag,
                "maquina": (t.get("maquina") or plc_id).strip()[:100],
                "variable": (t.get("variable") or tag.rsplit(".", 1)[-1]).strip()[:100],
                "unidad": (t.get("unidad") or "").strip()[:20],
                "activo": bool(t.get("activo", True)),
            })
        self.tags = limpios
        self._reindexar()
        self._guardar()
        return self.tags

    def agregar_tags(self, tags: List[dict]) -> List[dict]:
        actuales = {(t["plc_id"], t["tag"]): t for t in self.tags}
        for t in tags:
            clave = ((t.get("plc_id") or "").strip(), (t.get("tag") or "").strip())
            if clave[0] and clave[1]:
                actuales[clave] = {**actuales.get(clave, {}), **t}
        return self.fijar_tags(list(actuales.values()))

    def quitar_tag(self, plc_id: str, tag: str) -> bool:
        antes = len(self.tags)
        self.tags = [t for t in self.tags if not (t["plc_id"] == plc_id and t["tag"] == tag)]
        self._reindexar()
        self._guardar()
        return len(self.tags) < antes

    def configurar(self, modo: Optional[str] = None, intervalo_ms: Optional[int] = None,
                   lote_max: Optional[int] = None, lote_s: Optional[float] = None) -> dict:
        if modo:
            if modo not in MODOS:
                raise ValueError(f"Modo '{modo}' no válido. Usa: {', '.join(MODOS)}.")
            self.modo = modo
        if intervalo_ms is not None:
            self.intervalo_ms = max(100, int(intervalo_ms))
        if lote_max is not None:
            self.lote_max = max(1, int(lote_max))
        if lote_s is not None:
            self.lote_s = max(0.2, float(lote_s))
        self._guardar()
        self._reprogramar_muestreo()
        return self.estado()

    # ------------------------------------------------------------------ #
    # Ciclo de vida
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._running = True
        self._parando = False
        self._manager.registrar_observador(self._observar)
        self._escritor = asyncio.create_task(self._bucle_escritor())
        self._reprogramar_muestreo()
        self._automatico = asyncio.create_task(self._bucle_automatico())
        self._mantenimiento = asyncio.create_task(self._bucle_mantenimiento())
        logger.info("Historizador manual %s: %d tag(s), modo %s. Automático (modelo de planta): %s.",
                    "ACTIVO" if self.activo else "en pausa", len(self._indice), self.modo,
                    "activo" if self.auto_activo else "desactivado")

    async def stop(self) -> None:
        self._running = False
        self._parando = True
        self._manager.quitar_observador(self._observar)
        for t in (self._muestreador, self._automatico, self._mantenimiento, self._escritor):
            if t is not None:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        # Último intento de volcar lo pendiente.
        try:
            await self._volcar()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Historizador: quedaron %d filas sin guardar (%s).", len(self._cola), exc)

    async def iniciar(self, id_usuario: Optional[int] = None, id_turnos: Optional[int] = None,
                      turno: str = "", modo: Optional[str] = None,
                      intervalo_ms: Optional[int] = None) -> dict:
        """
        Empieza a grabar. Usuario y turno son opcionales (las columnas admiten
        NULL): sin ellos las lecturas se guardan igual, con id_usuario e
        id_turnos vacíos.
          * `id_usuario` dado -> tiene que existir.
          * `id_turnos` dado  -> tiene que existir.
          * sin `id_turnos` pero con `id_usuario` o con nombre `turno` -> se
            usa el turno abierto (del usuario, o sin usuario) o se abre uno.
          * sin nada -> no se toca la tabla Turnos.
        """
        if id_usuario is not None:
            usuario = await self._usuarios.obtener(id_usuario)
            if usuario is None:
                raise KeyError(f"No existe el usuario {id_usuario}.")
        if id_turnos is not None:
            t = await self._turnos.obtener(id_turnos)
            if t is None:
                raise KeyError(f"No existe el turno {id_turnos}.")
        elif id_usuario is not None or turno:
            t = await self._turnos.abierto_de(id_usuario)
            if t is None:
                t = await self._turnos.crear(id_usuario, turno or "Automático")
            id_turnos = t["id"]
        if modo or intervalo_ms is not None:
            self.configurar(modo=modo, intervalo_ms=intervalo_ms)
        if not self._indice:
            raise ValueError("No hay tags configurados: añade alguno con PUT /historico/tags.")
        self.id_usuario, self.id_turnos, self.activo = id_usuario, id_turnos, True
        self._guardar()
        self._reprogramar_muestreo()
        logger.info("Historizador iniciado: usuario %s, turno %s, %d tag(s), modo %s.",
                    id_usuario, id_turnos, len(self._indice), self.modo)
        return self.estado()

    async def detener(self, cerrar_turno: bool = False) -> dict:
        self.activo = False
        self._guardar()
        self._reprogramar_muestreo()
        await self._volcar()
        if cerrar_turno and self.id_turnos is not None:
            await self._turnos.cerrar(self.id_turnos)
        logger.info("Historizador detenido.")
        return self.estado()

    # ------------------------------------------------------------------ #
    # Observador (síncrono, dentro del broadcast: solo encolar)
    # ------------------------------------------------------------------ #
    def _observar(self, msg: dict) -> None:
        tag = msg.get("tag")
        if not tag or not isinstance(msg, dict):
            return
        clave = (msg.get("plc"), tag)
        cfg = self._indice.get(clave)
        if cfg is not None:
            self._observar_manual(clave, cfg, msg)        # primero la manual: la automática cede ante ella
        auto = self._auto.get(clave)
        if auto is not None:
            self._auto_valores[clave] = msg
            if auto["modo"] == "cambios" and self._auto_en_marcha():
                self._auto_cambio(clave, auto, msg)

    def _observar_manual(self, clave: tuple, cfg: dict, msg: dict) -> None:
        if self.modo == "muestreo":
            self._ultimos[clave] = msg          # lo recoge el muestreador
            return
        if not self.activo:
            return
        # Modo cambios: solo si el valor CAMBIÓ. La reconciliación del handler
        # puede repetir un valor que la subscription ya entregó; sin esto
        # acabarían dos filas iguales con milisegundos de diferencia.
        previo = self._ultimos.get(clave)
        if previo is not None and previo.get("value") == msg.get("value"):
            self.repetidas += 1
            return
        self._ultimos[clave] = msg
        self._encolar(cfg, msg)

    def _fila(self, cfg: dict, msg: dict, fecha_sql: str) -> Optional[dict]:
        valor = _a_numero(msg.get("value"))
        if valor is None:
            self.no_numericas += 1
            return None
        return {
            "id_usuario": self.id_usuario, "id_turnos": self.id_turnos,
            "maquina": cfg["maquina"], "variable": cfg["variable"], "valor": valor,
            "unidad": cfg.get("unidad") or None, "fecha_hora": fecha_sql, "estado": "ok",
            "tag_plc": msg.get("tag"), "tipo": (msg.get("type") or "")[:30] or None,
            "registro": (msg.get("plc") or "")[:100] or None,
        }

    def _encolar(self, cfg: dict, msg: dict, fecha_sql: Optional[str] = None) -> None:
        fila = self._fila(cfg, msg, fecha_sql or _fecha_sql(msg.get("source_ts") or msg.get("timestamp")))
        if fila is None:
            return
        self._meter(fila)

    def _meter(self, fila: dict) -> None:
        if len(self._cola) >= self._cola_max:
            self._cola.popleft()
            self.descartadas += 1
        self._cola.append(fila)
        self.encoladas += 1
        self._escrito[(fila["maquina"], fila["variable"])] = (time.monotonic(), fila["valor"])

    # ------------------------------------------------------------------ #
    # Muestreo a intervalo fijo
    # ------------------------------------------------------------------ #
    def _reprogramar_muestreo(self) -> None:
        if self._muestreador is not None:
            self._muestreador.cancel()
            self._muestreador = None
        if self._running and self.activo and self.modo == "muestreo":
            self._sembrar_ultimos()
            self._muestreador = asyncio.create_task(self._bucle_muestreo())

    def _sembrar_ultimos(self) -> None:
        """Últimos valores conocidos del snapshot: así un tag que no cambie también se muestrea."""
        if self._snapshot_fn is None:
            return
        try:
            snap = self._snapshot_fn()
        except Exception:  # noqa: BLE001
            return
        for v in (snap.get("tags") or {}).values():
            clave = (v.get("plc"), v.get("tag"))
            if clave in self._indice and v.get("value") is not None:
                self._ultimos.setdefault(clave, v)

    async def _bucle_muestreo(self) -> None:
        try:
            while self._running and self.activo and self.modo == "muestreo":
                t0 = time.monotonic()
                fecha = _fecha_sql(None)
                for clave, cfg in self._indice.items():
                    msg = self._ultimos.get(clave)
                    if msg is not None:
                        self._encolar(cfg, msg, fecha)
                resto = self.intervalo_ms / 1000.0 - (time.monotonic() - t0)
                await asyncio.sleep(resto if resto > 0 else 0.01)
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------ #
    # Capa automática (variables del modelo de planta)
    # ------------------------------------------------------------------ #
    def configurar_automatico(self, activo: Optional[bool] = None, clases: Optional[Dict[str, dict]] = None,
                              variables: Optional[Dict[str, Optional[dict]]] = None,
                              vr_maquina: Optional[bool] = None) -> dict:
        """
        Cambia la capa automática. `clases` y `variables` se MEZCLAN con lo
        que hay (para quitar el ajuste de una variable, mándala con null).
        Las claves de `variables` son el código de la variable (`horometro`)
        o `MAQUINA.variable` (`I1A.vel_salida`), que manda sobre la otra.
        """
        nuevas = {k: dict(v) for k, v in self.auto_clases.items()}
        for nombre, c in (clases or {}).items():
            if nombre not in nuevas:
                raise ValueError(f"Clase '{nombre}' no válida. Usa: {', '.join(CLASES_AUTO)}.")
            nuevas[nombre] = _clase_valida(nombre, {k: v for k, v in (c or {}).items() if k not in ("clase", "guardar")},
                                           nuevas[nombre])
        sueltas = {k: dict(v) for k, v in self.auto_variables.items()}
        for nombre, c in (variables or {}).items():
            nombre = (nombre or "").strip()
            if not nombre:
                continue
            if c is None:
                sueltas.pop(nombre, None)
                continue
            limpio = _clase_valida(nombre, c)
            if limpio.get("modo") == "muestreo" and "intervalo_s" not in limpio:
                raise ValueError(f"{nombre}: falta intervalo_s.")
            sueltas[nombre] = limpio
        self.auto_clases, self.auto_variables = nuevas, sueltas
        if activo is not None:
            self.auto_activo = bool(activo)
        if vr_maquina is not None:
            if bool(vr_maquina) != self.auto_vr_maquina:
                self._bytes_por_fila = 0.0           # cambia lo que ocupa cada lectura: se vuelve a medir
            self.auto_vr_maquina = bool(vr_maquina)
        self._guardar()
        self._auto_prisa = 5
        self._refrescar_automatico()       # recalcular ya la cadencia de cada tag
        return self.estado()

    def latido_estado_s(self) -> float:
        """Cada cuánto hay, como mucho, una fila de estado: lo usan las consultas para ver huecos."""
        c = self.auto_clases["estado"]
        n = c["latido_s"] if c["modo"] == "cambios" else c["intervalo_s"]
        return float(n or 300)

    def _auto_en_marcha(self) -> bool:
        if not self.auto_activo or self._fuente_auto_fn is None:
            return False
        if self._bd_lista_fn is not None:
            try:
                return bool(self._bd_lista_fn())
            except Exception:  # noqa: BLE001
                return False
        return True

    def _cadencia(self, t: dict) -> Optional[dict]:
        """Clase + ajustes de la variable → cómo se guarda ese tag (None = no se guarda)."""
        suelta = {**self.auto_variables.get(t["variable"], {}),
                  **self.auto_variables.get(f"{t['maquina']}.{t['variable']}", {})}
        if suelta.get("guardar") is False:
            return None
        clase = suelta.get("clase") or t.get("clase")
        if clase not in self.auto_clases:
            return None
        c = {**self.auto_clases[clase], **{k: v for k, v in suelta.items() if k not in ("clase", "guardar")}}
        if c["modo"] == "muestreo" and int(c.get("intervalo_s") or 0) < 1:
            c["intervalo_s"] = 60
        return {"clase": clase, "modo": c["modo"], "intervalo_s": int(c.get("intervalo_s") or 0),
                "latido_s": int(c.get("latido_s") or 0), "solo_si_cambia": bool(c.get("solo_si_cambia"))}

    def _refrescar_automatico(self) -> None:
        """Pide al modelo de planta su lista y siembra los últimos valores conocidos."""
        self._auto_refresco = time.monotonic()
        if self._fuente_auto_fn is None:
            self._auto = {}
            return
        try:
            lista = self._fuente_auto_fn() or []
        except Exception as exc:  # noqa: BLE001
            logger.warning("Historizador automático: no se pudo leer la lista del modelo (%s).", exc)
            return
        nuevo: Dict[tuple, dict] = {}
        for t in lista:
            plc_id, tag = t.get("plc_id"), t.get("tag")
            if not plc_id or not tag or not t.get("maquina") or not t.get("variable"):
                continue
            cad = self._cadencia(t)
            if cad is None:
                continue
            nuevo[(plc_id, tag)] = {"plc_id": plc_id, "tag": tag, "maquina": str(t["maquina"])[:100],
                                    "variable": str(t["variable"])[:100], "unidad": (t.get("unidad") or "")[:20],
                                    **cad}
        if set(nuevo) != set(self._auto):
            logger.info("Historizador automático: %d variable(s) del modelo de planta.", len(nuevo))
        self._auto = nuevo
        self._auto_actualizado = _ahora().isoformat()
        for clave in [c for c in self._auto_valores if c not in nuevo]:
            del self._auto_valores[clave]
        if self._snapshot_fn is None or not nuevo:
            return
        try:
            snap = self._snapshot_fn()
        except Exception:  # noqa: BLE001
            return
        for v in (snap.get("tags") or {}).values():
            clave = (v.get("plc"), v.get("tag"))
            if clave in nuevo and v.get("value") is not None:
                self._auto_valores.setdefault(clave, v)

    def _manual_la_cubre(self, serie: Tuple[str, str]) -> bool:
        """¿La capa manual está grabando esa serie ahora mismo y recoge sus cambios en ≤ 2 s?"""
        return (self.activo and serie in self._series_manuales
                and (self.modo == "cambios" or self.intervalo_ms <= 2000))

    def _fila_auto(self, a: dict, msg: dict, valor: float, fecha_sql: str) -> dict:
        return {"id_usuario": None, "id_turnos": None, "maquina": a["maquina"], "variable": a["variable"],
                "valor": valor, "unidad": a["unidad"] or None, "fecha_hora": fecha_sql, "estado": "ok",
                "tag_plc": a["tag"] if self.auto_vr_maquina else None,
                "tipo": (msg.get("type") or "")[:30] or None, "registro": (a["plc_id"] or "")[:100] or None}

    def _auto_cambio(self, clave: tuple, a: dict, msg: dict) -> None:
        """Llega un valor de una variable que se guarda «al cambiar»."""
        valor = _a_numero(msg.get("value"))
        if valor is None:
            return
        serie = (a["maquina"], a["variable"])
        previo = self._escrito.get(serie)
        if previo is not None and previo[1] == valor:
            return                                   # no cambió (o lo acaba de escribir la capa manual)
        if self._manual_la_cubre(serie):
            self.auto_cedidas += 1                   # la manual lo recoge en su próximo muestreo
            return
        if self._plcs_validos is not None and clave[0] not in self._plcs_validos:
            return
        self._meter(self._fila_auto(a, msg, valor, _fecha_sql(msg.get("source_ts") or msg.get("timestamp"))))
        self.auto_encoladas += 1

    def _tic_automatico(self, epoch: float) -> int:
        """
        Una pasada por segundo. Escribe las muestras que tocan en ese segundo
        (las de cada 10 s en :00, :10…; las de 60 s en :00) y los latidos
        vencidos. Devuelve cuántas filas encoló.
        """
        if not self._auto_en_marcha():
            return 0
        mono = time.monotonic()
        validos: Optional[Set[str]] = None
        if self._salud_fn is not None:
            try:
                validos = self._salud_fn()
            except Exception:  # noqa: BLE001
                validos = None
        if validos is not None:
            previos = self._plcs_validos
            if previos is not None:
                for plc in previos - validos:        # se cayó: lo último que se supo ya no vale
                    for clave in [c for c in self._auto_valores if c[0] == plc]:
                        del self._auto_valores[clave]
                if validos - previos:                # volvió: sembrar de nuevo sus valores
                    self._auto_refresco, self._auto_prisa = 0.0, 5
        self._plcs_validos = validos
        # La lista se pide al modelo cada 30 s. Recién conectado un PLC puede que aún no haya
        # publicado sus tags (el modelo no sabe todavía cómo se llaman en el backend): mientras
        # falte el valor de alguno de un PLC en línea se reintenta cada 3 s, unas pocas veces.
        espera = 30.0
        if self._auto_prisa > 0 and any(c not in self._auto_valores and (validos is None or c[0] in validos)
                                        for c in self._auto):
            espera = 3.0
        if mono - self._auto_refresco >= espera:
            if espera < 30.0:
                self._auto_prisa -= 1
            self._refrescar_automatico()
        if not self._auto:
            return 0
        seg = int(epoch)
        fecha = _fecha_local(datetime.fromtimestamp(seg))
        n = 0
        for clave, a in self._auto.items():
            if validos is not None and clave[0] not in validos:
                continue
            msg = self._auto_valores.get(clave)
            if msg is None:
                continue
            valor = _a_numero(msg.get("value"))
            if valor is None:
                continue
            serie = (a["maquina"], a["variable"])
            previo = self._escrito.get(serie)
            edad = (mono - previo[0]) if previo is not None else None
            latido = a["latido_s"]
            if a["modo"] == "cambios":
                if previo is not None:
                    vencido = bool(latido) and edad >= latido - 0.5
                    cambio = previo[1] != valor and not self._manual_la_cubre(serie)
                    if not vencido and not cambio:
                        continue
            else:
                paso = a["intervalo_s"]
                if seg % paso:
                    continue
                if edad is not None and edad < 0.9 * paso:
                    self.auto_cedidas += 1           # esa serie ya tiene su muestra (la escribió la manual)
                    continue
                if (a["solo_si_cambia"] and previo is not None and previo[1] == valor
                        and (not latido or edad < latido - 0.5)):
                    continue
            self._meter(self._fila_auto(a, msg, valor, fecha))
            self.auto_encoladas += 1
            n += 1
        return n

    async def _bucle_automatico(self) -> None:
        try:
            while self._running:
                ahora = time.time()
                await asyncio.sleep(1.0 - (ahora % 1.0) + 0.003)     # al empezar cada segundo
                try:
                    self._tic_automatico(time.time())
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Historizador automático: %s", exc)
        except asyncio.CancelledError:
            pass

    def _resumen_automatico(self) -> dict:
        por_clase: Dict[str, int] = {}
        techo = 0.0
        for a in self._auto.values():
            por_clase[a["clase"]] = por_clase.get(a["clase"], 0) + 1
            periodo = a["intervalo_s"] if a["modo"] == "muestreo" else a["latido_s"]
            techo += (86_400.0 / periodo) if periodo else 0.0
        sin_com = sorted({c[0] for c in self._auto} - self._plcs_validos) if self._plcs_validos is not None else []
        if not self.auto_activo:
            motivo = "desactivado (PUT /historico/automatico)"
        elif self._fuente_auto_fn is None:
            motivo = "sin modelo de planta"
        elif not self._auto_en_marcha():
            motivo = "la base de datos no está configurada (POST /db/conexion)"
        elif not self._auto:
            motivo = "el modelo de planta no tiene variables con PLC"
        else:
            motivo = ""
        return {"activo": self.auto_activo, "grabando": self._auto_en_marcha() and bool(self._auto), "motivo": motivo,
                "vr_maquina": self.auto_vr_maquina, "clases": self.auto_clases, "variables": self.auto_variables,
                "num_tags": len(self._auto), "por_clase": por_clase, "filas_dia_max": int(round(techo)),
                "encoladas": self.auto_encoladas, "cedidas_a_manual": self.auto_cedidas,
                "plcs_sin_comunicacion": sin_com, "lista_actualizada": self._auto_actualizado}

    def tags_automaticos(self) -> List[dict]:
        """
        La lista de la capa automática, con la cadencia de cada tag. Se pide
        al modelo en el momento, así que vale también para ver qué guardaría
        cuando aún no hay base de datos.
        """
        if self.auto_activo and self._fuente_auto_fn is not None:
            self._refrescar_automatico()
        return sorted(self._auto.values(), key=lambda a: (a["maquina"], a["variable"]))

    # ------------------------------------------------------------------ #
    # Almacenamiento y retención
    # ------------------------------------------------------------------ #
    def configurar_retencion(self, dias: Optional[int] = None, tamano_max_mb: Optional[int] = None,
                             cada_min: Optional[int] = None) -> dict:
        if dias is not None:
            if int(dias) < 0:
                raise ValueError("dias no puede ser negativo (0 = no purgar por edad).")
            self.retencion["dias"] = int(dias)
        if tamano_max_mb is not None:
            if int(tamano_max_mb) < 0:
                raise ValueError("tamano_max_mb no puede ser negativo (0 = no purgar por tamaño).")
            self.retencion["tamano_max_mb"] = int(tamano_max_mb)
        if cada_min is not None:
            self.retencion["cada_min"] = max(1, int(cada_min))
        self._guardar()
        return self.estado()

    def _bd_lista(self) -> bool:
        if self._bd_lista_fn is None:
            return True
        try:
            return bool(self._bd_lista_fn())
        except Exception:  # noqa: BLE001
            return False

    async def refrescar_almacenamiento(self, max_edad_s: float = 0.0) -> dict:
        """Cuenta filas y tamaño (vistas de sistema: barato). Con `max_edad_s` reutiliza lo reciente."""
        if max_edad_s and self._almacenamiento and time.monotonic() - self._almacenamiento_t < max_edad_s:
            return self._almacenamiento
        if not self._bd_lista() or not hasattr(self._repo, "almacenamiento"):
            return self._almacenamiento
        alm = await self._repo.almacenamiento()
        self._almacenamiento = {**alm, "actualizado": datetime.now().replace(microsecond=0).isoformat()}
        self._almacenamiento_t = time.monotonic()
        return self._almacenamiento

    async def _purgar_lotes(self, hasta: str, maximo: int) -> int:
        """Borra lo más antiguo, anterior a `hasta`, en lotes cortos; como mucho `maximo` filas."""
        total = 0
        while total < maximo and not self._parando:
            n = await self._repo.purgar_lote(hasta, min(LOTE_PURGA, maximo - total))
            total += int(n or 0)
            if not n:
                break
            await asyncio.sleep(0.02)                # dejar pasar las inserciones
        return total

    async def mantener(self) -> dict:
        """
        Revisa el almacenamiento y aplica la retención. Devuelve lo que hizo:
        {borradas_por_edad, borradas_por_tamano, almacenamiento}.
        """
        salida: Dict[str, Any] = {"borradas_por_edad": 0, "borradas_por_tamano": 0, "motivo": ""}
        if not self._bd_lista() or not hasattr(self._repo, "almacenamiento"):
            salida["motivo"] = "la base de datos no está configurada"
            return salida
        if self._purgando:
            salida["motivo"] = "ya hay una revisión en curso"
            return salida
        self._purgando = True
        try:
            alm = await self.refrescar_almacenamiento()
            dias, tope = self.retencion["dias"], self.retencion["tamano_max_mb"]
            if dias > 0:
                corte = _fecha_local(datetime.now() - timedelta(days=dias))
                salida["borradas_por_edad"] = await self._purgar_lotes(corte, PURGA_MAX_POR_CICLO)
                salida["corte"] = corte[:19].replace(" ", "T")
            filas = alm.get("filas")
            ocupado = alm.get("bytes") or (float(alm["mb"]) * 1_048_576 if alm.get("mb") else 0)
            if filas and ocupado:
                # Lo que ocupa una fila sin huecos: el mínimo que se haya visto (con pocas filas no es fiable).
                ahora_ = ocupado / filas
                if filas >= 1000 and (not self._bytes_por_fila or ahora_ < self._bytes_por_fila * 0.99):
                    self._bytes_por_fila = round(ahora_, 1)
                    self._guardar()
                densidad = min(x for x in (self._bytes_por_fila, ahora_) if x)
                if tope > 0:
                    filas_max = int(tope * 1_048_576 / densidad)
                    salida["filas_max"] = filas_max
                    quedan = filas - salida["borradas_por_edad"]
                    if quedan > filas_max:
                        # Se baja al 90 % del tope: así no se purga en cada revisión.
                        sobran = min(quedan - int(0.9 * filas_max), PURGA_MAX_POR_CICLO)
                        salida["borradas_por_tamano"] = await self._purgar_lotes(FECHA_TOPE, sobran)
            borradas = salida["borradas_por_edad"] + salida["borradas_por_tamano"]
            if borradas:
                alm = await self.refrescar_almacenamiento()
                self.ultima_purga = {"fecha": datetime.now().replace(microsecond=0).isoformat(),
                                     "borradas_por_edad": salida["borradas_por_edad"],
                                     "borradas_por_tamano": salida["borradas_por_tamano"]}
                logger.info("Retención: %d fila(s) borradas por edad y %d por tamaño. Quedan %s (%s MB).",
                            salida["borradas_por_edad"], salida["borradas_por_tamano"], alm.get("filas"), alm.get("mb"))
            self.ultima_revision = datetime.now().replace(microsecond=0).isoformat()
            self.error_mantenimiento = ""
            salida["almacenamiento"] = self._almacenamiento_publico()
            return salida
        finally:
            self._purgando = False

    async def _bucle_mantenimiento(self) -> None:
        try:
            await asyncio.sleep(20.0)
            while self._running:
                try:
                    await self.mantener()
                except Exception as exc:  # noqa: BLE001  (BD caída, sin permisos…): se reintenta en la próxima
                    self.error_mantenimiento = f"{type(exc).__name__}: {exc}"[:300]
                await asyncio.sleep(self.retencion["cada_min"] * 60.0)
        except asyncio.CancelledError:
            pass

    def _almacenamiento_publico(self) -> dict:
        alm = dict(self._almacenamiento)
        if not alm:
            return {"filas": None, "mb": None, "bd_mb": None, "limite_mb": None,
                    "motivo": ("la base de datos no está configurada" if not self._bd_lista()
                               else self.error_mantenimiento or "todavía no se ha consultado")}
        for k in ("primera", "ultima"):              # hora local sin zona, como el resto de la API
            if alm.get(k):
                alm[k] = str(alm[k])[:19].replace(" ", "T")
        filas, mb, bd, limite = alm.get("filas"), alm.get("mb"), alm.get("bd_mb"), alm.get("limite_mb")
        # La medida sin huecos si ya se tiene; si no, lo que ocupa el fichero entre las filas que hay.
        alm["bytes_por_fila"] = (round(self._bytes_por_fila) if self._bytes_por_fila
                                 else round(float(mb) * 1_048_576 / filas) if mb and filas else None)
        alm["pct_limite"] = round(100.0 * float(bd) / limite, 1) if bd and limite else None
        techo = self._resumen_automatico()["filas_dia_max"]
        alm["mb_dia_max"] = (round(techo * alm["bytes_por_fila"] / 1_048_576, 1)
                             if alm["bytes_por_fila"] and techo else None)
        return alm

    # ------------------------------------------------------------------ #
    # Escritor por lotes
    # ------------------------------------------------------------------ #
    async def _bucle_escritor(self) -> None:
        try:
            while self._running:
                espera = self.lote_s
                t0 = time.monotonic()
                while time.monotonic() - t0 < espera and len(self._cola) < self.lote_max:
                    await asyncio.sleep(0.1)
                if self._cola:
                    try:
                        await self._volcar()
                    except Exception as exc:  # noqa: BLE001
                        self.ultimo_error = f"{type(exc).__name__}: {exc}"[:300]
                        await asyncio.sleep(2.0)   # la BD no está: no martillear
        except asyncio.CancelledError:
            pass

    async def _volcar(self) -> None:
        if not self._cola:
            return
        lote = [self._cola.popleft() for _ in range(min(self.lote_max, len(self._cola)))]
        try:
            n = await self._repo.insertar_lote(lote)
        except Exception:
            # Devolver el lote al frente de la cola para no perderlo.
            for f in reversed(lote):
                self._cola.appendleft(f)
            raise
        self.insertadas += n
        self.ultimo_insert = _ahora().isoformat()
        self.ultimo_error = ""

    # ------------------------------------------------------------------ #
    def estado(self) -> dict:
        return {
            "activo": self.activo, "id_usuario": self.id_usuario, "id_turnos": self.id_turnos,
            "modo": self.modo, "intervalo_ms": self.intervalo_ms,
            "lote_max": self.lote_max, "lote_s": self.lote_s,
            "num_tags": len(self._indice), "tags": self.tags,
            "cola": len(self._cola), "encoladas": self.encoladas, "insertadas": self.insertadas,
            "descartadas": self.descartadas, "no_numericas": self.no_numericas, "repetidas": self.repetidas,
            "ultimo_insert": self.ultimo_insert, "ultimo_error": self.ultimo_error,
            "fichero": str(self._ruta),
            "automatico": self._resumen_automatico(),
            "retencion": {**self.retencion, "bytes_por_fila": self._bytes_por_fila or None,
                          "ultima_revision": self.ultima_revision,
                          "ultima_purga": self.ultima_purga, "error": self.error_mantenimiento},
            "almacenamiento": self._almacenamiento_publico(),
        }
