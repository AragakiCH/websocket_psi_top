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
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

from app.db.repositorios import PlcVrRepo, TurnosRepo, UsuariosRepo
from app.stores.base import escribir_json_atomico, leer_json_tolerante

logger = logging.getLogger("historizador")

FICHERO = "historizador.json"
MODOS = ("cambios", "muestreo")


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
                 usuarios: UsuariosRepo, cola_max: int = 50_000, snapshot_fn=None) -> None:
        self._ruta = carpeta / FICHERO
        self._manager = manager
        self._snapshot_fn = snapshot_fn      # para sembrar el modo muestreo con los últimos valores
        self._repo = plc_vr
        self._turnos = turnos
        self._usuarios = usuarios
        self._cola_max = cola_max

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
        self._reindexar()

        self._cola: Deque[dict] = deque()
        self._ultimos: Dict[tuple, dict] = {}     # para el modo muestreo
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._escritor: Optional[asyncio.Task] = None
        self._muestreador: Optional[asyncio.Task] = None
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

    def _guardar(self) -> None:
        escribir_json_atomico(self._ruta, {
            "activo": self.activo, "id_usuario": self.id_usuario, "id_turnos": self.id_turnos,
            "modo": self.modo, "intervalo_ms": self.intervalo_ms,
            "lote_max": self.lote_max, "lote_s": self.lote_s, "tags": self.tags})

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
        self._manager.registrar_observador(self._observar)
        self._escritor = asyncio.create_task(self._bucle_escritor())
        self._reprogramar_muestreo()
        logger.info("Historizador %s: %d tag(s) configurados, modo %s.",
                    "ACTIVO" if self.activo else "en pausa", len(self._indice), self.modo)

    async def stop(self) -> None:
        self._running = False
        self._manager.quitar_observador(self._observar)
        for t in (self._muestreador, self._escritor):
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
        if cfg is None:
            return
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
        if len(self._cola) >= self._cola_max:
            self._cola.popleft()
            self.descartadas += 1
        self._cola.append(fila)
        self.encoladas += 1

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
        }
