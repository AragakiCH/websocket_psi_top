# -*- coding: utf-8 -*-
"""
historico_routes.py
===================
El historizador: qué tags del WebSocket se guardan en `Plc_VR`/`VR_maquina`.

  GET    /historico                 estado, configuración y contadores
  PUT    /historico/tags            reemplazar la lista de tags a guardar     [API key]
  POST   /historico/tags            añadir / modificar tags                   [API key]
  DELETE /historico/tags/{plc_id}/{tag}  quitar uno                           [API key]
  PUT    /historico/config          modo (cambios|muestreo), intervalo, lotes [API key]
  POST   /historico/iniciar         empezar a guardar (usuario + turno)       [API key]
  POST   /historico/detener         parar (opcionalmente cerrar el turno)     [API key]
  GET    /historico/candidatos      tags disponibles en los PLCs para elegir
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.deps import auditar, con_bd, exigir_api_key, historizador_de, plc_manager_de

router = APIRouter(prefix="/historico", tags=["Historizador (PLC → BD)"])


class TagHistorico(BaseModel):
    plc_id: str = Field(..., examples=["192.168.0.1"])
    tag: str = Field(..., description="`full_name` del tag, como en GET /tags.", examples=["DB_Datos.temperatura"])
    maquina: str = Field(default="", max_length=100, description="Columna `maquina` de Plc_VR. Vacío = plc_id.")
    variable: str = Field(default="", max_length=100, description="Columna `variable`. Vacío = último tramo del tag.")
    unidad: str = Field(default="", max_length=20, examples=["°C"])
    activo: bool = True


class ListaTags(BaseModel):
    tags: List[TagHistorico]


class ConfigHistorico(BaseModel):
    modo: Optional[str] = Field(default=None, description="`cambios`: una fila por cambio que llega del PLC. "
                                                          "`muestreo`: una fila por tag cada `intervalo_ms`.")
    intervalo_ms: Optional[int] = Field(default=None, ge=100, le=3_600_000)
    lote_max: Optional[int] = Field(default=None, ge=1, le=5000, description="Filas por transacción.")
    lote_s: Optional[float] = Field(default=None, ge=0.2, le=60, description="Segundos entre volcados.")


class Iniciar(BaseModel):
    id_usuario: Optional[int] = Field(default=None, description="Usuario al que se atribuyen las lecturas (opcional).")
    id_turnos: Optional[int] = Field(default=None, description="Turno (opcional). Si se da usuario o nombre de "
                                                              "turno y no id: se usa el abierto o se abre uno.")
    turno: str = Field(default="", max_length=30, description="Nombre del turno si hay que abrirlo (p. ej. 'Mañana').")
    modo: Optional[str] = None
    intervalo_ms: Optional[int] = Field(default=None, ge=100, le=3_600_000)


class Detener(BaseModel):
    cerrar_turno: bool = Field(default=False, description="Poner fin al turno al parar.")


@router.get("", summary="Estado del historizador",
            responses={200: {"content": {"application/json": {"example": {
                "activo": True, "id_usuario": 1, "id_turnos": 3, "modo": "cambios", "intervalo_ms": 1000,
                "lote_max": 500, "lote_s": 2.0, "num_tags": 2,
                "tags": [{"plc_id": "192.168.0.1", "tag": "DB_Datos.temperatura", "maquina": "Linea 1",
                          "variable": "temperatura", "unidad": "°C", "activo": True}],
                "cola": 0, "encoladas": 1532, "insertadas": 1532, "descartadas": 0, "no_numericas": 0,
                "ultimo_insert": "…", "ultimo_error": ""}}}}})
async def estado(request: Request) -> dict:
    return historizador_de(request).estado()


@router.get("/candidatos", summary="Tags disponibles para historizar",
            description="Los tags de todos los PLCs (o de `?plc=`) marcando cuáles ya se guardan. "
                        "Sugiere `maquina`/`variable` para rellenar la lista.")
async def candidatos(request: Request, plc: Optional[str] = None) -> dict:
    h = historizador_de(request)
    activos = {(t["plc_id"], t["tag"]) for t in h.tags if t.get("activo", True)}
    salida = []
    for t in plc_manager_de(request).get_tags(plc):
        salida.append({"plc_id": t["plc"], "tag": t["tag"], "type": t["type"], "db": t["db"],
                       "valor_actual": t["value"], "historizando": (t["plc"], t["tag"]) in activos,
                       "sugerencia": {"maquina": t["plc"], "variable": t["name"]}})
    return {"num": len(salida), "items": salida}


@router.put("/tags", summary="Reemplazar la lista de tags a historizar")
async def fijar_tags(request: Request, cuerpo: ListaTags, usuario: str = Depends(exigir_api_key)) -> dict:
    tags = historizador_de(request).fijar_tags([t.model_dump() for t in cuerpo.tags])
    auditar(request, "historico.tags", usuario, "", {"num_tags": len(tags)})
    return {"ok": True, "num_tags": len(tags), "tags": tags}


@router.post("/tags", summary="Añadir o modificar tags (sin tocar los demás)")
async def agregar_tags(request: Request, cuerpo: ListaTags, usuario: str = Depends(exigir_api_key)) -> dict:
    tags = historizador_de(request).agregar_tags([t.model_dump() for t in cuerpo.tags])
    auditar(request, "historico.tags.agregar", usuario, "", {"agregados": len(cuerpo.tags)})
    return {"ok": True, "num_tags": len(tags), "tags": tags}


@router.delete("/tags/{plc_id}/{tag:path}", summary="Quitar un tag")
async def quitar_tag(request: Request, plc_id: str, tag: str, usuario: str = Depends(exigir_api_key)) -> dict:
    if not historizador_de(request).quitar_tag(plc_id, tag):
        raise HTTPException(404, f"'{tag}' de '{plc_id}' no estaba en la lista.")
    auditar(request, "historico.tags.quitar", usuario, f"{plc_id}|{tag}")
    return {"ok": True}


@router.put("/config", summary="Modo, intervalo y tamaño de lote")
async def configurar(request: Request, cuerpo: ConfigHistorico, usuario: str = Depends(exigir_api_key)) -> dict:
    try:
        estado_ = historizador_de(request).configurar(**cuerpo.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auditar(request, "historico.config", usuario, "", cuerpo.model_dump(exclude_none=True))
    return estado_


@router.post("/iniciar", summary="Empezar a guardar en la base de datos",
             description="Necesita la conexión a la BD configurada y al menos un tag. Usuario y turno son "
                         "opcionales: sin ellos las lecturas se guardan con id_usuario e id_turnos NULL. "
                         "Si se indica usuario o nombre de turno sin `id_turnos`, usa el turno abierto o abre uno.")
@con_bd
async def iniciar(request: Request, cuerpo: Iniciar = Body(..., examples=[{}, {"id_usuario": 1, "turno": "Mañana"}]),
                  usuario: str = Depends(exigir_api_key)) -> dict:
    try:
        estado_ = await historizador_de(request).iniciar(cuerpo.id_usuario, cuerpo.id_turnos, cuerpo.turno,
                                                         cuerpo.modo, cuerpo.intervalo_ms)
    except KeyError as exc:
        raise HTTPException(404, str(exc).strip("'\""))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auditar(request, "historico.iniciar", usuario, "", {"id_usuario": cuerpo.id_usuario, "id_turnos": estado_["id_turnos"]})
    return estado_


@router.post("/detener", summary="Parar de guardar")
@con_bd
async def detener(request: Request, cuerpo: Detener = Body(default=Detener()),
                  usuario: str = Depends(exigir_api_key)) -> dict:
    estado_ = await historizador_de(request).detener(cuerpo.cerrar_turno)
    auditar(request, "historico.detener", usuario, "", {"cerrar_turno": cuerpo.cerrar_turno})
    return estado_
