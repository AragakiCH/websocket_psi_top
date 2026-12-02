# -*- coding: utf-8 -*-
"""
historico_routes.py
===================
El historizador: qué tags del WebSocket se guardan en `Plc_VR`/`VR_maquina`,
y las CONSULTAS sobre lo guardado.

GRABADO MANUAL (la lista que elige el usuario)
  GET    /historico                 estado, configuración, contadores, capa automática,
                                    retención y almacenamiento (filas y MB)
  PUT    /historico/tags            reemplazar la lista de tags a guardar     [API key]
  POST   /historico/tags            añadir / modificar tags                   [API key]
  DELETE /historico/tags/{plc_id}/{tag}  quitar uno                           [API key]
  PUT    /historico/config          modo (cambios|muestreo), intervalo, lotes [API key]
  POST   /historico/iniciar         empezar a guardar (usuario + turno)       [API key]
  POST   /historico/detener         parar (opcionalmente cerrar el turno)     [API key]
  GET    /historico/candidatos      tags disponibles en los PLCs para elegir

GRABADO AUTOMÁTICO DEL MODELO DE PLANTA, RETENCIÓN
  PUT    /historico/automatico      activar/desactivar y cadencia por clase   [API key]
  GET    /historico/automatico/tags los tags que guarda sola y cada cuánto
  PUT    /historico/retencion       días que se conservan y tope de tamaño    [API key]
  POST   /historico/purgar          aplicar la retención ahora                [API key]
  GET    /historico/almacenamiento  filas y tamaño, recién consultados

CONSULTAS (fechas en hora local sin zona: 2026-12-02T06:00:00)
  GET    /historico/serie              puntos ya reducidos para las gráficas
  GET    /historico/resumen            horas, disponibilidad, paradas, velocidad, producción
  GET    /historico/produccion-diaria  metros por día
  GET    /historico/horas-turno        horas en marcha / detenida por turno
  GET    /historico/paradas            cada parada con su duración y turno
"""
from __future__ import annotations

from typing import Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.api.deps import (
    auditar,
    con_bd,
    consultas_de,
    exigir_api_key,
    historizador_de,
    plc_manager_de,
)

router = APIRouter(prefix="/historico", tags=["Historizador (PLC → BD)"])
T_CONSULTAS = ["Histórico · consultas (series, resumen, paradas)"]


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
    h = historizador_de(request)
    try:
        # Filas y tamaño: dos lecturas de vistas de sistema, como mucho una vez por minuto.
        await h.refrescar_almacenamiento(max_edad_s=60.0)
    except Exception:  # noqa: BLE001  (BD caída: se enseña lo último que se supo)
        pass
    return h.estado()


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
    # Con sesión de usuario y sin `id_usuario` en el cuerpo, graba a nombre de quien entró.
    sesion = getattr(request.state, "sesion", None)
    if cuerpo.id_usuario is None and sesion and sesion.get("id") is not None:
        cuerpo.id_usuario = int(sesion["id"])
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


# ====================================================================== #
# Capa automática (modelo de planta), retención y almacenamiento
# ====================================================================== #
class ClaseAuto(BaseModel):
    modo: Optional[str] = Field(default=None, description="`cambios` (una fila al cambiar + latido) o `muestreo` "
                                                          "(una fila cada `intervalo_s`).")
    intervalo_s: Optional[int] = Field(default=None, ge=0, le=86_400, description="Periodo del modo muestreo.")
    latido_s: Optional[int] = Field(default=None, ge=0, le=86_400,
                                    description="Cada cuánto se escribe aunque no cambie (0 = nunca).")
    solo_si_cambia: Optional[bool] = Field(default=None, description="En muestreo: saltarse la muestra si vale lo "
                                                                     "mismo que la última escrita.")


class VariableAuto(ClaseAuto):
    clase: Optional[str] = Field(default=None, description="estado | turno | velocidad | contador")
    guardar: Optional[bool] = Field(default=None, description="false = esa variable no se historiza sola.")


class ConfigAutomatico(BaseModel):
    activo: Optional[bool] = Field(default=None, description="Guardar solas las variables del modelo de planta.")
    vr_maquina: Optional[bool] = Field(default=None, description="Escribir también la fila de VR_maquina (tag y PLC) "
                                                                 "de cada lectura automática. Dobla lo que ocupa.")
    clases: Optional[Dict[str, ClaseAuto]] = Field(
        default=None, examples=[{"velocidad": {"intervalo_s": 5}, "contador": {"intervalo_s": 120}}])
    variables: Optional[Dict[str, Optional[VariableAuto]]] = Field(
        default=None, description="Ajuste por variable (`horometro`) o por máquina y variable (`I1A.vel_salida`). "
                                  "null quita el ajuste.",
        examples=[{"horometro": {"intervalo_s": 600}, "disponibilidad_t1": {"guardar": False}}])


class ConfigRetencion(BaseModel):
    dias: Optional[int] = Field(default=None, ge=0, le=36_500, description="Borrar lo anterior a N días. 0 = no "
                                                                           "purgar por edad.")
    tamano_max_mb: Optional[int] = Field(default=None, ge=0, le=10_000_000,
                                         description="Si Plc_VR + VR_maquina pasan de este tamaño, se borra lo más "
                                                     "antiguo hasta dejarlo al 90 %. 0 = no purgar por tamaño.")
    cada_min: Optional[int] = Field(default=None, ge=1, le=10_080, description="Cada cuántos minutos se revisa.")


@router.put("/automatico", summary="Historización automática del modelo de planta",
            description="Las variables del modelo se guardan solas, cada una con la cadencia de su clase: `estado` "
                        "(al cambiar + latido 60 s), `turno` (al cambiar + latido 1 h), `velocidad` (cada 10 s), "
                        "`contador` (cada 60 s si cambió + latido 15 min). Lo que se mande se mezcla con lo que hay. "
                        "No toca la lista manual de `PUT /historico/tags`.")
async def configurar_automatico(request: Request, cuerpo: ConfigAutomatico,
                                usuario: str = Depends(exigir_api_key)) -> dict:
    try:
        estado_ = historizador_de(request).configurar_automatico(
            activo=cuerpo.activo, vr_maquina=cuerpo.vr_maquina,
            clases={k: v.model_dump(exclude_none=True) for k, v in (cuerpo.clases or {}).items()},
            variables={k: (v.model_dump(exclude_none=True) if v is not None else None)
                       for k, v in (cuerpo.variables or {}).items()})
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auditar(request, "historico.automatico", usuario, "", cuerpo.model_dump(exclude_none=True))
    return estado_


@router.get("/automatico/tags", summary="Tags que guarda sola la capa automática, con su cadencia")
async def tags_automaticos(request: Request) -> dict:
    tags = historizador_de(request).tags_automaticos()
    return {"num": len(tags), "tags": tags}


@router.put("/retencion", summary="Retención: días que se conservan y tope de tamaño")
async def configurar_retencion(request: Request, cuerpo: ConfigRetencion,
                               usuario: str = Depends(exigir_api_key)) -> dict:
    try:
        estado_ = historizador_de(request).configurar_retencion(**cuerpo.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auditar(request, "historico.retencion", usuario, "", cuerpo.model_dump(exclude_none=True))
    return estado_


@router.post("/purgar", summary="Aplicar la retención ahora",
             description="Hace en el momento lo que la tarea de mantenimiento hace cada `retencion.cada_min`: cuenta "
                         "filas y tamaño y borra lo más antiguo según `retencion`. Para borrar un rango concreto está "
                         "`DELETE /plc-vr?hasta=`.")
@con_bd
async def purgar(request: Request, usuario: str = Depends(exigir_api_key)) -> dict:
    r = await historizador_de(request).mantener()
    auditar(request, "historico.purgar", usuario, "", {k: r.get(k) for k in ("borradas_por_edad", "borradas_por_tamano")})
    return r


@router.get("/almacenamiento", summary="Cuántas filas hay y cuánto ocupan")
@con_bd
async def almacenamiento(request: Request) -> dict:
    h = historizador_de(request)
    await h.refrescar_almacenamiento()
    return h.estado()["almacenamiento"]


# ====================================================================== #
# Consultas sobre lo guardado
# ====================================================================== #
def _lista(valores: Optional[List[str]]) -> List[str]:
    """`?maquina=I1A&maquina=I3A` o `?maquina=I1A,I3A`."""
    salida: List[str] = []
    for v in valores or []:
        salida.extend(x.strip() for x in str(v).split(",") if x.strip())
    return salida


_DESDE = Query(..., description="Inicio del rango, hora local sin zona.", examples=["2026-12-02T06:00:00"])
_HASTA = Query(default=None, description="Fin del rango. Vacío = ahora.", examples=["2026-12-02T14:00:00"])
_MAQUINAS = Query(default=[], description="Código de máquina; repetible (o separadas por comas). "
                                          "Vacío = todas las del modelo con PLC.")
_HUECO = Query(default=None, ge=0, le=86_400,
               description="Segundos sin lecturas de estado a partir de los cuales el rato cuenta como «sin datos». "
                           "Por defecto, 3 latidos de estado (180 s). 0 = nunca.")


@router.get("/serie", tags=T_CONSULTAS, summary="Series para gráficas, ya reducidas en el servidor",
            description="Un punto por intervalo (`promedio` o `ultimo`) o un punto por cambio de valor (`cambios`, "
                        "para `estado_maquina`: incluye el valor vigente al empezar el rango). El intervalo se elige "
                        "«redondo» (1, 2, 5, 10, 15, 30, 60 s, 2, 5, 10, 15, 30 min, 1 h…) para no pasar de `puntos`. "
                        "Si la máquina lee de otra (`maquina_fuente`), se resuelve aquí: se pide I3A y se reciben "
                        "sus datos (`maquina_datos` dice de cuál salieron).")
@con_bd
async def serie(request: Request,
                maquina: List[str] = Query(..., description="Código de máquina; repetible."),
                variable: List[str] = Query(..., description="Variable; repetible.", examples=["vel_salida"]),
                desde: str = _DESDE, hasta: Optional[str] = _HASTA,
                puntos: int = Query(default=600, ge=1, le=2000),
                agregacion: str = Query(default="promedio", description="promedio | ultimo | cambios"),
                hueco_s: Optional[int] = Query(
                    default=None, ge=0, le=86_400,
                    description="Solo con `cambios`: añade puntos `{\"valor\": null, \"sin_datos\": true}` donde "
                                "las lecturas se interrumpen más de estos segundos (180 = 3 latidos de estado). "
                                "Sin él, solo los cambios de valor.")) -> dict:
    try:
        return await consultas_de(request).serie(_lista(maquina), _lista(variable), desde, hasta, puntos, agregacion,
                                                 hueco_s)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/resumen", tags=T_CONSULTAS, summary="Resumen del histórico por máquina en un rango",
            description="De `estado_maquina` salen las horas en marcha / detenida, la disponibilidad y las paradas; "
                        "de la velocidad principal, promedio, máximo y mínimo en marcha; de los contadores de "
                        "producción de turno, los metros (sumando incrementos y tratando sus reinicios). Lo que no se "
                        "puede calcular va a `null` y su razón a `motivos` (y a `motivo`, en una frase).")
@con_bd
async def resumen(request: Request, maquina: List[str] = _MAQUINAS, desde: str = _DESDE,
                  hasta: Optional[str] = _HASTA, hueco_s: Optional[int] = _HUECO,
                  min_parada_s: float = Query(default=0, ge=0, description="Ignorar paradas más cortas.")) -> dict:
    try:
        return await consultas_de(request).resumen(_lista(maquina), desde, hasta, hueco_s, min_parada_s)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/produccion-diaria", tags=T_CONSULTAS, summary="Metros producidos por día y máquina")
@con_bd
async def produccion_diaria(request: Request, maquina: List[str] = _MAQUINAS, desde: str = _DESDE,
                            hasta: Optional[str] = _HASTA) -> List[dict]:
    try:
        return await consultas_de(request).produccion_diaria(_lista(maquina), desde, hasta)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/horas-turno", tags=T_CONSULTAS, summary="Horas en marcha y detenida por turno",
            description="Reparte los ratos en marcha / detenida del rango entre los turnos, según el horario leído "
                        "del PLC (TURNOn_INI / TURNOn_FIN) o `parametros.turnos` del modelo.")
@con_bd
async def horas_turno(request: Request, maquina: List[str] = _MAQUINAS, desde: str = _DESDE,
                      hasta: Optional[str] = _HASTA, hueco_s: Optional[int] = _HUECO) -> List[dict]:
    try:
        return await consultas_de(request).horas_turno(_lista(maquina), desde, hasta, hueco_s)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/paradas", tags=T_CONSULTAS, summary="Paradas de un rango, una por una")
@con_bd
async def paradas(request: Request, maquina: List[str] = _MAQUINAS, desde: str = _DESDE,
                  hasta: Optional[str] = _HASTA, hueco_s: Optional[int] = _HUECO,
                  min_s: float = Query(default=0, ge=0, description="Solo paradas de al menos estos segundos.")) -> List[dict]:
    try:
        return await consultas_de(request).paradas(_lista(maquina), desde, hasta, hueco_s, min_s)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
