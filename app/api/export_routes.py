# -*- coding: utf-8 -*-
"""
export_routes.py
================
Excel presentable con los datos de los PLCs.

  Desde la BASE DE DATOS (histórico ya guardado):
    GET  /export/excel?maquina=&variable=&desde=&hasta=&id_turnos=&guardar_en=
         -> descarga el .xlsx (el navegador pregunta dónde guardarlo).
            Con `guardar_en=<carpeta del servidor>` además lo escribe ahí.
    POST /export/excel     igual, con el cuerpo JSON (varias variables, título…)

  GRABACIONES EN VIVO (sin pasar por la BD):
    GET    /export/grabaciones             lista (en curso, detenidas y archivadas)
    POST   /export/grabaciones             empezar: tags, intervalo, modo        [API key]
    GET    /export/grabaciones/{id}        estado y muestras
    POST   /export/grabaciones/{id}/detener  parar y generar el .xlsx            [API key]
    GET    /export/grabaciones/{id}/excel  descargar (también en curso: snapshot)
    DELETE /export/grabaciones/{id}                                             [API key]
    GET    /export/ficheros                .xlsx que hay en la carpeta de exportaciones
    GET    /export/ficheros/{nombre}       descargar uno
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.api.deps import auditar, con_bd, exigir_api_key, grabador_de, repos_de
from app.export.excel import construir_excel, nombre_fichero

router = APIRouter(prefix="/export", tags=["Exportar a Excel"])

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_FILAS_EXPORT = 500_000


def _respuesta_xlsx(datos: bytes, nombre: str) -> Response:
    return Response(content=datos, media_type=XLSX, headers={
        "Content-Disposition": f"attachment; filename=\"{nombre}\"; filename*=UTF-8''{quote(nombre)}",
        "Content-Length": str(len(datos)),
    })


def _guardar_en(datos: bytes, carpeta: str, nombre: str) -> str:
    """Escribe también en una carpeta del SERVIDOR (ruta absoluta o relativa a exportaciones)."""
    destino = Path(carpeta)
    destino.mkdir(parents=True, exist_ok=True)
    ruta = destino / nombre
    ruta.write_bytes(datos)
    return str(ruta)


class ExportDb(BaseModel):
    titulo: str = Field(default="Histórico de variables", max_length=120)
    maquina: str = ""
    variables: List[str] = Field(default_factory=list, description="Vacío = todas las de la máquina.")
    id_turnos: Optional[int] = None
    id_usuario: Optional[int] = None
    desde: Optional[str] = Field(default=None, description="ISO 8601, p. ej. 2026-11-02T06:00:00")
    hasta: Optional[str] = None
    guardar_en: str = Field(default="", description="Carpeta del servidor donde dejar también una copia. "
                                                    "Vacío = solo descarga.")
    nombre_fichero: str = Field(default="", description="Vacío = historico_<fecha>.xlsx")


async def _exportar_db(request: Request, p: ExportDb, usuario: str) -> Response:
    repo = repos_de(request).plc_vr
    registros: List[dict] = []
    variables = [v for v in p.variables if v] or [""]
    for v in variables:
        registros += await repo.serie(maquina=p.maquina, variable=v, id_turnos=p.id_turnos,
                                      id_usuario=p.id_usuario, desde=p.desde, hasta=p.hasta)
        if len(registros) > MAX_FILAS_EXPORT:
            raise HTTPException(413, f"Más de {MAX_FILAS_EXPORT} filas: acota el rango de fechas.")
    if not registros:
        raise HTTPException(404, "No hay lecturas con esos filtros.")
    meta = {"origen": "Base de datos psi_top", "Máquina": p.maquina or "todas",
            "Variables": p.variables or "todas", "Turno": p.id_turnos, "Usuario (id)": p.id_usuario,
            "Desde": p.desde, "Hasta": p.hasta, "Exportado por": usuario}
    datos = await asyncio.to_thread(construir_excel, registros, p.titulo, meta)
    nombre = (p.nombre_fichero.strip() or nombre_fichero("historico"))
    if not nombre.lower().endswith(".xlsx"):
        nombre += ".xlsx"
    nombre = re.sub(r"[\\/:*?\"<>|]+", "_", nombre)
    guardado = ""
    if p.guardar_en:
        try:
            guardado = await asyncio.to_thread(_guardar_en, datos, p.guardar_en, nombre)
        except OSError as exc:
            raise HTTPException(400, f"No se pudo escribir en '{p.guardar_en}': {exc}")
    auditar(request, "export.excel", usuario, nombre, {"filas": len(registros), "guardado_en": guardado or None})
    resp = _respuesta_xlsx(datos, nombre)
    if guardado:
        resp.headers["X-Guardado-En"] = quote(guardado)
    return resp


@router.get("/excel", summary="Excel del histórico (filtros en la URL)",
            description="Responde el .xlsx como descarga. Desde un navegador: `window.open(url)` o un "
                        "enlace con `download`; el navegador pregunta dónde guardarlo si así está "
                        "configurado. `guardar_en` escribe además una copia en esa carpeta del servidor "
                        "(cabecera `X-Guardado-En` con la ruta).")
@con_bd
async def excel_get(request: Request, maquina: str = "", variable: str = "", id_turnos: Optional[int] = None,
                    id_usuario: Optional[int] = None, desde: Optional[str] = None, hasta: Optional[str] = None,
                    titulo: str = "Histórico de variables", guardar_en: str = "", nombre_fichero: str = "",
                    usuario: str = Query(default="", description="Para la hoja Información y la auditoría.")):
    p = ExportDb(titulo=titulo, maquina=maquina, variables=[variable] if variable else [], id_turnos=id_turnos,
                 id_usuario=id_usuario, desde=desde, hasta=hasta, guardar_en=guardar_en, nombre_fichero=nombre_fichero)
    return await _exportar_db(request, p, usuario)


@router.post("/excel", summary="Excel del histórico (filtros en el cuerpo)")
@con_bd
async def excel_post(request: Request, cuerpo: ExportDb = Body(..., examples=[{
        "titulo": "Línea 1 · turno mañana", "maquina": "192.168.0.1",
        "variables": ["temperatura", "presion"], "desde": "2026-11-02T06:00:00", "hasta": "2026-11-02T14:00:00",
        "guardar_en": "/data/exportaciones"}]),
        usuario: str = Depends(exigir_api_key)):
    return await _exportar_db(request, cuerpo, usuario)


# ====================================================================== #
# Grabaciones en vivo
# ====================================================================== #
class TagGrabacion(BaseModel):
    plc_id: str
    tag: str
    maquina: str = ""
    variable: str = ""
    unidad: str = ""


class NuevaGrabacion(BaseModel):
    nombre: str = Field(default="", max_length=60, examples=["arranque_linea1"])
    tags: List[TagGrabacion] = Field(..., min_length=1)
    intervalo_ms: int = Field(default=1000, ge=100, le=3_600_000)
    modo: str = Field(default="muestreo", description="`muestreo` (una fila cada intervalo, tabla sin huecos) "
                                                       "o `cambios` (una fila por cambio).")
    max_muestras: Optional[int] = Field(default=None, ge=100, le=2_000_000)


@router.get("/grabaciones", summary="Listar grabaciones")
async def grabaciones_listar(request: Request) -> dict:
    return {"items": grabador_de(request).listar(), "carpeta": str(grabador_de(request).carpeta)}


@router.post("/grabaciones", summary="Empezar una grabación en vivo", status_code=201)
async def grabaciones_iniciar(request: Request, cuerpo: NuevaGrabacion, usuario: str = Depends(exigir_api_key)) -> dict:
    try:
        g = grabador_de(request).iniciar(cuerpo.nombre, [t.model_dump() for t in cuerpo.tags],
                                         cuerpo.intervalo_ms, cuerpo.modo, usuario, cuerpo.max_muestras)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auditar(request, "grabacion.inicio", usuario, g["id"], {"nombre": g["nombre"], "tags": g["num_tags"]})
    return g


@router.get("/grabaciones/{gid}", summary="Estado de una grabación")
async def grabaciones_ver(request: Request, gid: str) -> dict:
    g = grabador_de(request).obtener(gid)
    if g is None:
        raise HTTPException(404, f"No existe la grabación '{gid}'.")
    return g.publico()


@router.post("/grabaciones/{gid}/detener", summary="Parar y generar el Excel")
async def grabaciones_detener(request: Request, gid: str, usuario: str = Depends(exigir_api_key)) -> dict:
    try:
        g = await grabador_de(request).detener(gid)
    except KeyError as exc:
        raise HTTPException(404, str(exc).strip("'\""))
    auditar(request, "grabacion.fin", usuario, gid, {"muestras": g["muestras"], "fichero": g["fichero"]})
    return g


@router.get("/grabaciones/{gid}/excel", summary="Descargar el Excel de una grabación",
            description="Si sigue grabando, devuelve una instantánea con lo acumulado hasta ahora.")
async def grabaciones_excel(request: Request, gid: str, guardar_en: str = ""):
    grab = grabador_de(request)
    g = grab.obtener(gid)
    if g is None:
        raise HTTPException(404, f"No existe la grabación '{gid}'.")
    if g.estado == "detenida" and g.fichero and g.fichero.is_file():
        datos = await asyncio.to_thread(g.fichero.read_bytes)
        nombre = g.fichero.name
    else:
        datos = await asyncio.to_thread(grab.excel_bytes, g)
        nombre = f"grabacion_{g.nombre}_en_curso.xlsx"
    resp = _respuesta_xlsx(datos, nombre)
    if guardar_en:
        try:
            resp.headers["X-Guardado-En"] = quote(await asyncio.to_thread(_guardar_en, datos, guardar_en, nombre))
        except OSError as exc:
            raise HTTPException(400, f"No se pudo escribir en '{guardar_en}': {exc}")
    return resp


@router.delete("/grabaciones/{gid}", summary="Eliminar una grabación (y su fichero)")
async def grabaciones_borrar(request: Request, gid: str, usuario: str = Depends(exigir_api_key)) -> dict:
    if not grabador_de(request).eliminar(gid):
        raise HTTPException(404, f"No existe la grabación '{gid}'.")
    auditar(request, "grabacion.baja", usuario, gid)
    return {"ok": True}


@router.get("/ficheros", summary="Ficheros .xlsx en la carpeta de exportaciones")
async def ficheros(request: Request) -> dict:
    carpeta: Path = grabador_de(request).carpeta
    salida = []
    for p in sorted(carpeta.glob("*.xlsx"), key=lambda x: x.stat().st_mtime, reverse=True):
        salida.append({"nombre": p.name, "bytes": p.stat().st_size,
                       "modificado": __import__("datetime").datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds"),
                       "url": f"/export/ficheros/{quote(p.name)}"})
    return {"carpeta": str(carpeta), "items": salida}


@router.get("/ficheros/{nombre}", summary="Descargar un fichero de la carpeta de exportaciones")
async def fichero(request: Request, nombre: str):
    carpeta: Path = grabador_de(request).carpeta
    ruta = (carpeta / nombre).resolve()
    if ruta.parent != carpeta.resolve() or not ruta.is_file() or ruta.suffix.lower() != ".xlsx":
        raise HTTPException(404, "No existe ese fichero.")
    return FileResponse(str(ruta), media_type=XLSX, filename=ruta.name)
