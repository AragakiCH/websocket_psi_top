# -*- coding: utf-8 -*-
"""
planta_routes.py
================
Modelo de planta (líneas → máquinas → widgets → campos) y su estado vivo.

  GET  /planta                      el modelo completo (planta.json)
  PUT  /planta                      reemplazar el modelo (validado)          [API key]
  GET  /planta/resumen              cifras y enlace PLC lógico ↔ backend
  GET  /planta/estado               TODO el estado, ordenado como la planta
  GET  /planta/estado/{maquina}     una máquina
  GET  /planta/maquinas             lista corta (código, nombre, línea, PLC, estado)
  GET  /planta/plcs                 PLC lógicos y su enlace con el backend
  PUT  /planta/plcs/{nombre}        cambiar host / plc_id / dbs / s7_tags de un PLC lógico [API key]
  POST /planta/plcs/alta            dar de alta en el backend los PLC del modelo         [API key]
  POST /planta/importar-excel       subir el Excel de equivalencias y regenerar el modelo [API key]
  POST /planta/historizar           configurar el historizador con las variables del modelo [API key]
  POST /planta/sincronizar-bd       volcar el catálogo Maquinas / Variables_maquina a SQL Server [API key]

El mensaje WebSocket `planta` (cada `parametros.intervalo_ws_ms`) lleva lo
mismo que GET /planta/estado.
"""
from __future__ import annotations

from typing import Dict, Optional

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field

from app.api.deps import (
    auditar,
    con_bd,
    exigir_api_key,
    historizador_de,
    planta_de,
    plc_manager_de,
    repos_de,
)
from app.core.planta_importador import importar_excel, resumen_importacion

router = APIRouter(prefix="/planta", tags=["Planta (máquinas, widgets, estado)"])


@router.get("", summary="Modelo de planta completo",
            description="Es el contenido de `datos/planta.json`: parámetros, PLC lógicos, líneas, máquinas con sus "
                        "grupos/widgets y campos, y la vista de planta. Pesa (≈1 MB con 25 máquinas); para pintar "
                        "pantallas usa `/planta/estado`, que ya viene resuelto.")
async def ver_modelo(request: Request) -> dict:
    return planta_de(request).modelo.model_dump(mode="json")


@router.put("", summary="Reemplazar el modelo de planta",
            description="Valida (códigos únicos, PLC existentes, tipos de campo) y guarda. El estado en memoria "
                        "(promedios, inicio de estado) se reinicia.")
async def reemplazar_modelo(request: Request, cuerpo: dict = Body(...), usuario: str = Depends(exigir_api_key)) -> dict:
    try:
        nuevo = planta_de(request).reemplazar(cuerpo)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auditar(request, "planta.modelo", usuario, nuevo.nombre, {"maquinas": len(nuevo.maquinas)})
    return planta_de(request).resumen()


@router.get("/resumen", summary="Resumen del modelo y enlace con el backend")
async def resumen(request: Request) -> dict:
    return planta_de(request).resumen()


@router.get("/estado", summary="Estado vivo de toda la planta, ordenado",
            description="Líneas → máquinas (en el orden de la vista de planta) → grupos → campos con valor, texto "
                        "formateado, calidad (`ok`, `sin_comunicacion`, `sin_tag`, `sin_origen`, `sin_dato`, "
                        "`no_necesario`, `calculado`, `pendiente`), fuente resuelta, turno activo y, por máquina, el "
                        "estado EN MARCHA / DETENIDA / SIN COMUNICACIÓN / SIN ORIGEN con desde cuándo. Arriba, "
                        "contadores e indicadores de la vista de planta.")
async def estado(request: Request, maquina: Optional[str] = Query(default=None, description="Solo esa máquina (código)"),
                 detalle: bool = Query(default=True, description="false = máquinas sin `grupos` (estado, tarjeta y resumen)")) -> dict:
    try:
        return planta_de(request).estado(maquina, detalle=detalle)
    except KeyError as exc:
        raise HTTPException(404, str(exc).strip("'\""))


@router.get("/estado/{maquina}", summary="Estado vivo de una máquina")
async def estado_maquina(request: Request, maquina: str) -> dict:
    try:
        return planta_de(request).estado(maquina)
    except KeyError as exc:
        raise HTTPException(404, str(exc).strip("'\""))


@router.get("/maquinas", summary="Lista corta de máquinas con su estado")
async def maquinas(request: Request) -> dict:
    s = planta_de(request).estado()
    salida = []
    for ln in s["lineas"]:
        for m in ln["maquinas"]:
            salida.append({"codigo": m["codigo"], "nombre": m["nombre"], "familia": m["familia"], "linea": m["linea"],
                           "orden": m["orden"], "plc": m["plc"], "plc_id": m["plc_id"], "maquina_fuente": m["maquina_fuente"],
                           "estado": m["estado"], "estado_desde": m["estado_desde"], "motivo": m["motivo"],
                           "turno_activo": m["turno_activo"], "resumen": m["resumen"]})
    return {"timestamp": s["timestamp"], "contadores": s["contadores"], "turno_planta": s["turno_planta"], "items": salida}


# ---------------------------------------------------------------------- #
# PLC lógicos
# ---------------------------------------------------------------------- #
class CambioPlcLogico(BaseModel):
    host: Optional[str] = Field(default=None, description="IP del PLC (o de la pasarela PROFIBUS→Ethernet).")
    plc_id: Optional[str] = Field(default=None, description="Id con el que está (o estará) dado de alta en el backend.")
    rack: Optional[int] = Field(default=None, ge=0, le=7)
    slot: Optional[int] = Field(default=None, ge=0, le=31)
    transporte: Optional[str] = Field(default=None, description="s7comm | opcua | ethernetip")
    enip_tags: Optional[str] = Field(default=None, description="Lista `nombre;IN|OUT;offset;TIPO[;factor]` (ethernetip).")
    enip: Optional[dict] = Field(default=None, description="Opciones EtherNet/IP: modo, entrada, salida, tamaños…")
    s7_tags: Optional[str] = Field(default=None, description="Lista `nombre;DB;offset;TIPO` para el alta S7comm.")
    dbs: Optional[Dict[str, int]] = Field(default=None, description="DB simbólico → número: {\"DB_DATA\": 5}.")
    observacion: Optional[str] = None


@router.get("/plcs", summary="PLC lógicos del modelo y su enlace con el backend")
async def plcs(request: Request) -> dict:
    r = planta_de(request).resumen()
    return {"items": r["plcs"], "altas_posibles": planta_de(request).plcs_para_alta()}


@router.put("/plcs/{nombre}", summary="Cambiar un PLC lógico (host, plc_id, dbs, s7_tags…)")
async def cambiar_plc_logico(request: Request, nombre: str, cuerpo: CambioPlcLogico,
                             usuario: str = Depends(exigir_api_key)) -> dict:
    planta = planta_de(request)
    p = planta.modelo.plc_logico(nombre)
    if p is None:
        raise HTTPException(404, f"No existe el PLC lógico '{nombre}'.")
    cambios = {k: v for k, v in cuerpo.model_dump().items() if v is not None}
    if "transporte" in cambios and cambios["transporte"] not in ("s7comm", "opcua", "ethernetip"):
        raise HTTPException(400, "transporte debe ser s7comm, opcua o ethernetip.")
    for k, v in cambios.items():
        setattr(p, k, v)
    planta.guardar()
    auditar(request, "planta.plc", usuario, nombre, {"campos": sorted(cambios)})
    return next(x for x in planta.resumen()["plcs"] if x["nombre"] == nombre)


@router.post("/plcs/alta", summary="Dar de alta en el backend los PLC del modelo",
             description="Para cada PLC lógico con `host`: si no está gestionado, `POST /plcs` con su transporte, "
                         "rack/slot y `s7_tags`. Los que no tengan lista de tags (S7comm) se saltan y se informa. "
                         "`solo` limita a una lista de nombres.")
async def alta_plcs(request: Request, solo: Optional[list] = Body(default=None, embed=True),
                    usuario: str = Depends(exigir_api_key)) -> dict:
    planta, manager = planta_de(request), plc_manager_de(request)
    resultados = []
    gestionados = set(manager.list_plc_ids())
    hosts = manager.hosts()
    for cuerpo in planta.plcs_para_alta():
        nombre = cuerpo["nombre"]
        if solo and nombre not in solo:
            continue
        pid = cuerpo["plc_id"]
        if pid in gestionados or cuerpo["host"] in hosts.values():
            resultados.append({"plc": nombre, "ok": True, "mensaje": "ya estaba dado de alta", "plc_id": pid})
            continue
        if cuerpo["transporte"] == "s7comm" and not any(
                l.strip() and not l.strip().startswith("#") for l in (cuerpo.get("s7_tags") or "").splitlines()):
            resultados.append({"plc": nombre, "ok": False, "mensaje": "sin lista de tags S7comm con offsets: "
                                                                     "complétala en PUT /planta/plcs/{nombre} (s7_tags)"})
            continue
        if cuerpo["transporte"] == "ethernetip" and not (cuerpo.get("enip_tags") or "").strip():
            resultados.append({"plc": nombre, "ok": False, "mensaje": "sin lista de tags EtherNet/IP: complétala en "
                                                                     "PUT /planta/plcs/{nombre} (enip_tags y enip)"})
            continue
        r = await manager.add_plc(**cuerpo)
        resultados.append({"plc": nombre, "ok": bool(r.get("ok")), "mensaje": r.get("mensaje", ""), "plc_id": r.get("plc_id")})
    auditar(request, "planta.alta_plcs", usuario, "", {"ok": sum(1 for r in resultados if r["ok"]), "total": len(resultados)})
    return {"items": resultados}


# ---------------------------------------------------------------------- #
# Importar / historizar / BD
# ---------------------------------------------------------------------- #
@router.post("/importar-excel", summary="Importar el Excel de equivalencias (TIA → PSI TOPS)",
             description="Sube el libro (multipart `fichero`). Con `aplicar=true` (defecto) sustituye el modelo; "
                         "con `aplicar=false` solo devuelve el resumen y el modelo generado para revisarlo. Los "
                         "`host`, `plc_id`, `dbs` y `s7_tags` ya configurados en los PLC lógicos se conservan "
                         "si `conservar_plcs=true`.")
async def importar(request: Request, fichero: UploadFile = File(...), aplicar: bool = Query(default=True),
                   conservar_plcs: bool = Query(default=True), usuario: str = Depends(exigir_api_key)) -> dict:
    datos = await fichero.read()
    if not datos:
        raise HTTPException(400, "El fichero está vacío.")
    try:
        modelo = importar_excel(datos, fichero.filename or "excel")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"No se pudo importar el Excel: {exc}")
    planta = planta_de(request)
    if conservar_plcs:
        previos = {p.nombre: p for p in planta.modelo.plcs}
        for p in modelo["plcs"]:
            ant = previos.get(p["nombre"])
            if ant is None:
                continue
            for k in ("host", "plc_id", "rack", "slot", "transporte", "dbs"):
                v = getattr(ant, k, None)
                if v not in (None, "", 0, {}):
                    p[k] = v
            if ant.s7_tags and not ant.s7_tags.lstrip().startswith("#"):
                p["s7_tags"] = ant.s7_tags
        modelo["parametros"] = {**modelo["parametros"], **planta.modelo.parametros.model_dump()}
    resumen_ = resumen_importacion(modelo)
    if aplicar:
        try:
            planta.reemplazar(modelo)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        auditar(request, "planta.importar", usuario, fichero.filename or "", resumen_)
    return {"aplicado": aplicar, "resumen": resumen_, **({} if aplicar else {"modelo": modelo})}


@router.post("/historizar", summary="Configurar el historizador con las variables del modelo",
             description="Genera la lista de tags del historizador (máquina = código, variable = nombre canónico, "
                         "unidad) a partir del modelo, una sola vez por tag aunque lo compartan varias máquinas. "
                         "`reemplazar=true` sustituye la lista actual; si no, añade.")
async def historizar(request: Request, reemplazar: bool = Query(default=True),
                     usuario: str = Depends(exigir_api_key)) -> dict:
    tags = planta_de(request).tags_para_historizar()
    h = historizador_de(request)
    lista = h.fijar_tags(tags) if reemplazar else h.agregar_tags(tags)
    auditar(request, "planta.historizar", usuario, "", {"tags": len(tags), "reemplazar": reemplazar})
    return {"configurados": len(lista), "generados": len(tags), "tags": tags}


@router.post("/sincronizar-bd", summary="Volcar el catálogo de máquinas y variables a SQL Server")
@con_bd
async def sincronizar_bd(request: Request, usuario: str = Depends(exigir_api_key)) -> dict:
    maquinas, variables = planta_de(request).catalogo_bd()
    r = await repos_de(request).maquinas.sincronizar(maquinas, variables)
    auditar(request, "planta.sincronizar_bd", usuario, "", r)
    return r
