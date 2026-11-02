# -*- coding: utf-8 -*-
"""
grabador.py
===========
Grabaciones EN VIVO a Excel, sin pasar por la base de datos: se eligen
unos tags, se pulsa "grabar", el backend muestrea el último valor de cada
uno a intervalo fijo (tabla sin huecos) o anota cada cambio, y al parar
genera el `.xlsx` (con `export/excel.py`) y lo deja en la carpeta de
exportaciones para descargarlo cuando se quiera.

Como el historizador, es un OBSERVADOR del ConnectionManager: no abre
otra sesión con el PLC. Cada grabación vive en memoria mientras graba
(tope `max_muestras`) y en disco cuando termina.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from app.export.excel import construir_excel

logger = logging.getLogger("grabador")

MODOS = ("muestreo", "cambios")


def _ahora() -> datetime:
    return datetime.now()


def _fecha(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


def _valores_del_snapshot(snapshot_fn) -> List[dict]:
    """Mensajes de valor (con `tag`) a partir del snapshot global, si hay."""
    if snapshot_fn is None:
        return []
    try:
        snap = snapshot_fn()
    except Exception:  # noqa: BLE001
        return []
    return [v for v in (snap.get("tags") or {}).values() if v.get("value") is not None]


def _slug(texto: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", (texto or "").strip()).strip("_")
    return s[:60] or "grabacion"


class Grabacion:
    def __init__(self, nombre: str, tags: List[dict], intervalo_ms: int, modo: str,
                 max_muestras: int, usuario: str = "") -> None:
        self.id = uuid.uuid4().hex[:10]
        self.nombre = nombre or f"grabacion_{self.id}"
        self.usuario = usuario
        self.tags = tags                      # [{plc_id, tag, maquina, variable, unidad}]
        self.intervalo_ms = max(100, int(intervalo_ms))
        self.modo = modo if modo in MODOS else "muestreo"
        self.max_muestras = max(100, int(max_muestras))
        self.inicio = _ahora()
        self.fin: Optional[datetime] = None
        self.estado = "grabando"
        self.registros: List[dict] = []
        self.ultimos: Dict[tuple, dict] = {}
        self.descartadas = 0
        self.fichero: Optional[Path] = None
        self._indice = {(t["plc_id"], t["tag"]): t for t in tags}

    def observar(self, msg: dict) -> None:
        clave = (msg.get("plc"), msg.get("tag"))
        cfg = self._indice.get(clave)
        if cfg is None:
            return
        self.ultimos[clave] = msg
        if self.modo == "cambios":
            self._anotar(cfg, msg, _ahora())

    def _anotar(self, cfg: dict, msg: dict, cuando: datetime) -> None:
        valor = msg.get("value")
        if isinstance(valor, bool):
            valor = 1.0 if valor else 0.0
        if not isinstance(valor, (int, float)):
            return
        if len(self.registros) >= self.max_muestras:
            self.descartadas += 1
            return
        self.registros.append({
            "fecha_hora": _fecha(cuando), "maquina": cfg["maquina"], "variable": cfg["variable"],
            "valor": float(valor), "unidad": cfg.get("unidad") or "", "estado": "ok",
            "tag_plc": msg.get("tag"), "tipo": msg.get("type"), "registro": msg.get("plc"),
        })

    def muestrear(self) -> None:
        ahora = _ahora()
        for clave, cfg in self._indice.items():
            msg = self.ultimos.get(clave)
            if msg is not None:
                self._anotar(cfg, msg, ahora)

    def publico(self) -> dict:
        return {
            "id": self.id, "nombre": self.nombre, "usuario": self.usuario, "estado": self.estado,
            "modo": self.modo, "intervalo_ms": self.intervalo_ms,
            "inicio": self.inicio.isoformat(timespec="seconds"),
            "fin": self.fin.isoformat(timespec="seconds") if self.fin else None,
            "duracion_s": round(((self.fin or _ahora()) - self.inicio).total_seconds(), 1),
            "num_tags": len(self.tags), "tags": self.tags,
            "muestras": len(self.registros), "max_muestras": self.max_muestras,
            "descartadas": self.descartadas,
            "fichero": self.fichero.name if self.fichero else None,
        }


class Grabador:
    def __init__(self, manager, carpeta_export: Path, max_muestras: int = 200_000,
                 snapshot_fn=None) -> None:
        self._manager = manager
        # Función que devuelve el snapshot global (PlcManager.build_snapshot_message):
        # al empezar una grabación se siembran los últimos valores conocidos, para
        # que una variable que no cambie durante el ensayo salga igualmente.
        self._snapshot_fn = snapshot_fn
        self.carpeta = carpeta_export
        self.carpeta.mkdir(parents=True, exist_ok=True)
        self._max_muestras = max_muestras
        self._grabaciones: Dict[str, Grabacion] = {}
        self._tareas: Dict[str, asyncio.Task] = {}
        self._running = False

    async def start(self) -> None:
        self._running = True
        self._manager.registrar_observador(self._observar)

    async def stop(self) -> None:
        self._running = False
        self._manager.quitar_observador(self._observar)
        for gid in list(self._grabaciones):
            if self._grabaciones[gid].estado == "grabando":
                await self.detener(gid)

    def _observar(self, msg: dict) -> None:
        if not msg.get("tag"):
            return
        for g in self._grabaciones.values():
            if g.estado == "grabando":
                g.observar(msg)

    # ------------------------------------------------------------------ #
    def iniciar(self, nombre: str, tags: List[dict], intervalo_ms: int = 1000,
                modo: str = "muestreo", usuario: str = "", max_muestras: Optional[int] = None) -> dict:
        limpios = []
        for t in tags:
            plc_id, tag = (t.get("plc_id") or "").strip(), (t.get("tag") or "").strip()
            if plc_id and tag:
                limpios.append({"plc_id": plc_id, "tag": tag,
                                "maquina": (t.get("maquina") or plc_id).strip(),
                                "variable": (t.get("variable") or tag.rsplit(".", 1)[-1]).strip(),
                                "unidad": (t.get("unidad") or "").strip()})
        if not limpios:
            raise ValueError("Indica al menos un tag ({plc_id, tag}).")
        activas = sum(1 for g in self._grabaciones.values() if g.estado == "grabando")
        if activas >= 5:
            raise ValueError("Ya hay 5 grabaciones en curso; para alguna antes de empezar otra.")
        g = Grabacion(nombre, limpios, intervalo_ms, modo, max_muestras or self._max_muestras, usuario)
        for msg in _valores_del_snapshot(self._snapshot_fn):
            clave = (msg.get("plc"), msg.get("tag"))
            if clave in g._indice:
                g.ultimos[clave] = msg
        self._grabaciones[g.id] = g
        if g.modo == "muestreo":
            self._tareas[g.id] = asyncio.create_task(self._bucle(g))
        logger.info("Grabación '%s' (%s) iniciada: %d tag(s), %s cada %d ms.",
                    g.nombre, g.id, len(limpios), g.modo, g.intervalo_ms)
        return g.publico()

    async def _bucle(self, g: Grabacion) -> None:
        try:
            while self._running and g.estado == "grabando":
                t0 = time.monotonic()
                g.muestrear()
                resto = g.intervalo_ms / 1000.0 - (time.monotonic() - t0)
                await asyncio.sleep(resto if resto > 0 else 0.01)
        except asyncio.CancelledError:
            pass

    async def detener(self, gid: str) -> dict:
        g = self._grabaciones.get(gid)
        if g is None:
            raise KeyError(f"No existe la grabación '{gid}'.")
        if g.estado == "grabando":
            g.estado = "detenida"
            g.fin = _ahora()
            tarea = self._tareas.pop(gid, None)
            if tarea is not None:
                tarea.cancel()
                try:
                    await tarea
                except asyncio.CancelledError:
                    pass
            g.fichero = self.carpeta / f"grabacion_{g.inicio.strftime('%Y%m%d_%H%M%S')}_{_slug(g.nombre)}.xlsx"
            datos = await asyncio.to_thread(self.excel_bytes, g)
            await asyncio.to_thread(g.fichero.write_bytes, datos)
            logger.info("Grabación '%s' detenida: %d muestras -> %s", g.nombre, len(g.registros), g.fichero.name)
        return g.publico()

    def excel_bytes(self, g: Grabacion) -> bytes:
        return construir_excel(g.registros, titulo=f"Grabación · {g.nombre}", meta={
            "origen": "Grabación en vivo (WebSocket)",
            "Modo": "Muestreo a intervalo fijo" if g.modo == "muestreo" else "Cada cambio",
            "Intervalo (ms)": g.intervalo_ms if g.modo == "muestreo" else None,
            "Usuario": g.usuario, "Inicio": g.inicio.strftime("%Y-%m-%d %H:%M:%S"),
            "Fin": g.fin.strftime("%Y-%m-%d %H:%M:%S") if g.fin else "en curso",
            "Muestras descartadas (tope)": g.descartadas or None,
        })

    def obtener(self, gid: str) -> Optional[Grabacion]:
        return self._grabaciones.get(gid)

    def listar(self) -> List[dict]:
        salida = [g.publico() for g in sorted(self._grabaciones.values(), key=lambda x: x.inicio, reverse=True)]
        conocidos = {g["fichero"] for g in salida if g["fichero"]}
        # Ficheros de grabaciones anteriores (de antes de un reinicio).
        for p in sorted(self.carpeta.glob("grabacion_*.xlsx"), reverse=True):
            if p.name not in conocidos:
                salida.append({"id": None, "nombre": p.stem, "estado": "archivada", "fichero": p.name,
                               "bytes": p.stat().st_size,
                               "modificado": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")})
        return salida

    def eliminar(self, gid: str) -> bool:
        g = self._grabaciones.pop(gid, None)
        if g is None:
            return False
        tarea = self._tareas.pop(gid, None)
        if tarea is not None:
            tarea.cancel()
        if g.fichero and g.fichero.is_file():
            try:
                g.fichero.unlink()
            except OSError:
                pass
        return True
