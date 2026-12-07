# -*- coding: utf-8 -*-
"""
crud_routes.py
==============
CRUD de las tablas de `psi_top`. Lecturas libres; todo lo que modifica
exige la clave de API y queda en la auditoría.

  Usuarios     GET /usuarios · GET /usuarios/{id} · POST /usuarios · PUT /usuarios/{id}
               DELETE /usuarios/{id} · POST /usuarios/verificar
  Turnos       GET /turnos · GET /turnos/{id} · POST /turnos · PUT /turnos/{id}
               POST /turnos/{id}/cerrar · DELETE /turnos/{id} · GET /turnos/abierto/{id_usuario}
  Plc_VR       GET /plc-vr · GET /plc-vr/{id} · POST /plc-vr · POST /plc-vr/lote · PUT /plc-vr/{id}
               DELETE /plc-vr/{id} · DELETE /plc-vr (purga) · GET /plc-vr/ultimos
               GET /plc-vr/maquinas · GET /plc-vr/variables · GET /plc-vr/resumen
  VR_maquina   GET /vr-maquina · GET /vr-maquina/{id} · GET /plc-vr/{id}/vr-maquina
               POST /plc-vr/{id}/vr-maquina · PUT /vr-maquina/{id} · DELETE /vr-maquina/{id}
"""
from __future__ import annotations

from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.api.deps import auditar, con_bd, exigir_api_key, repos_de, sesion_de, sesiones_de

router = APIRouter()
T_USU, T_TUR, T_VR, T_VRM = ["Usuarios"], ["Turnos"], ["Plc_VR (lecturas)"], ["VR_maquina"]

ROLES = ("admin", "supervisor", "operador")
ESTADOS_TURNO = ("abierto", "cerrado", "anulado")


def _404(obj, que: str, id_: Any):
    if obj is None:
        raise HTTPException(404, f"No existe {que} {id_}.")
    return obj


# ====================================================================== #
# Usuarios
# ====================================================================== #
class UsuarioNuevo(BaseModel):
    """Todo opcional: la tabla admite NULL en todas las columnas."""
    nombre: Optional[str] = Field(default=None, max_length=100)
    correo: Optional[str] = Field(default=None, max_length=150, description="Único si se indica.")
    contrasena: Optional[str] = Field(default=None, min_length=4,
                                      description="Opcional. Se guarda como hash PBKDF2; nunca se devuelve.")
    rol: Optional[str] = Field(default="operador", description="admin | supervisor | operador")
    estado: Optional[bool] = True


class UsuarioCambio(BaseModel):
    nombre: Optional[str] = Field(default=None, max_length=100)
    correo: Optional[str] = Field(default=None, max_length=150)
    contrasena: Optional[str] = Field(default=None, min_length=4)
    rol: Optional[str] = None
    estado: Optional[bool] = None


class Credenciales(BaseModel):
    correo: str
    contrasena: str


@router.get("/usuarios", tags=T_USU, summary="Listar usuarios")
@con_bd
async def usuarios_listar(request: Request, rol: str = "", estado: Optional[bool] = None,
                          buscar: str = "", limite: int = Query(100, ge=1, le=5000), pagina: int = Query(1, ge=1)):
    return await repos_de(request).usuarios.listar(rol, estado, buscar, limite, pagina)


@router.get("/usuarios/yo", tags=T_USU, summary="Quién soy (el usuario del token)",
            description="Con `Authorization: Bearer <token>` devuelve `{id, nombre, correo, rol, expira}`; "
                        "401 si no hay token, no vale o caducó. Sirve para comprobar al abrir la app si la sesión "
                        "guardada sigue viva. No toca la base de datos.")
async def usuarios_yo(request: Request):
    sesion = sesion_de(request)
    if sesion is None:
        raise HTTPException(401, "Sin sesión: falta el token, no es válido o caducó.")
    return sesion


@router.get("/usuarios/{id_}", tags=T_USU, summary="Ver un usuario")
@con_bd
async def usuarios_ver(request: Request, id_: int):
    return _404(await repos_de(request).usuarios.obtener(id_), "el usuario", id_)


@router.post("/usuarios", tags=T_USU, summary="Crear usuario", status_code=201)
@con_bd
async def usuarios_crear(request: Request, cuerpo: UsuarioNuevo, usuario: str = Depends(exigir_api_key)):
    if cuerpo.rol not in ROLES:
        raise HTTPException(400, f"Rol '{cuerpo.rol}' no válido. Usa: {', '.join(ROLES)}.")
    nuevo = await repos_de(request).usuarios.crear(cuerpo.nombre, cuerpo.correo, cuerpo.contrasena,
                                                   cuerpo.rol, cuerpo.estado)
    auditar(request, "usuario.alta", usuario, cuerpo.correo, {"id": nuevo["id"], "rol": cuerpo.rol})
    return nuevo


@router.put("/usuarios/{id_}", tags=T_USU, summary="Modificar usuario")
@con_bd
async def usuarios_cambiar(request: Request, id_: int, cuerpo: UsuarioCambio, usuario: str = Depends(exigir_api_key)):
    if cuerpo.rol is not None and cuerpo.rol not in ROLES:
        raise HTTPException(400, f"Rol '{cuerpo.rol}' no válido. Usa: {', '.join(ROLES)}.")
    repo = repos_de(request).usuarios
    _404(await repo.obtener(id_), "el usuario", id_)
    cambios = cuerpo.model_dump(exclude_none=True)
    salida = await repo.actualizar(id_, cambios)
    auditar(request, "usuario.cambio", usuario, str(id_), {"campos": sorted(cambios)})
    return salida


@router.delete("/usuarios/{id_}", tags=T_USU, summary="Eliminar usuario",
               description="Falla con 409 si tiene turnos o lecturas asociadas (claves foráneas). "
                           "En ese caso, desactívalo (`estado: false`).")
@con_bd
async def usuarios_borrar(request: Request, id_: int, usuario: str = Depends(exigir_api_key)):
    if not await repos_de(request).usuarios.eliminar(id_):
        raise HTTPException(404, f"No existe el usuario {id_}.")
    auditar(request, "usuario.baja", usuario, str(id_))
    return {"ok": True}


@router.post("/usuarios/verificar", tags=T_USU, summary="Entrar: comprobar correo + contraseña y obtener el token",
             description="Devuelve el usuario (sin contraseña) si coinciden y está activo; 401 si no. "
                         "Actualiza `ultimo_acceso`. Además entrega la SESIÓN: `token`, `token_tipo` (`Bearer`), "
                         "`expira` (hora local) y `expira_en_s`. El token se manda después en "
                         "`Authorization: Bearer <token>` (REST) o en `/ws?token=<token>`, y vale donde vale la "
                         "clave de API. Caduca a las `PLC_TOKEN_HORAS` (12 por defecto).")
@con_bd
async def usuarios_verificar(request: Request, cuerpo: Credenciales):
    u = await repos_de(request).usuarios.verificar(cuerpo.correo, cuerpo.contrasena)
    if u is None:
        raise HTTPException(401, "Correo o contraseña incorrectos, o usuario inactivo.")
    ses = sesiones_de(request)
    if ses is not None:
        u = {**u, **ses.emitir(u)}
        auditar(request, "usuarios.entrar", str(u.get("nombre") or u.get("correo") or ""), str(u.get("id")))
    return u


# ====================================================================== #
# Turnos
# ====================================================================== #
class TurnoNuevo(BaseModel):
    id_usuario: Optional[int] = Field(default=None, description="Opcional (NULL = turno sin usuario).")
    turno: Optional[str] = Field(default=None, max_length=30, examples=["Mañana"])
    inicio: Optional[str] = Field(default=None, description="ISO 8601. Vacío = ahora.")
    fin: Optional[str] = None
    estado: Optional[str] = Field(default="abierto")


class TurnoCambio(BaseModel):
    id_usuario: Optional[int] = None
    turno: Optional[str] = Field(default=None, max_length=30)
    inicio: Optional[str] = None
    fin: Optional[str] = None
    estado: Optional[str] = None


@router.get("/turnos", tags=T_TUR, summary="Listar turnos",
            description="Incluye el nombre del usuario y cuántas lecturas tiene cada turno.")
@con_bd
async def turnos_listar(request: Request, id_usuario: Optional[int] = None, estado: str = "",
                        desde: Optional[str] = None, hasta: Optional[str] = None,
                        limite: int = Query(100, ge=1, le=5000), pagina: int = Query(1, ge=1)):
    return await repos_de(request).turnos.listar(id_usuario, estado, desde, hasta, limite, pagina)


@router.get("/turnos/abierto/{id_usuario}", tags=T_TUR, summary="Turno abierto de un usuario (o 404)")
@con_bd
async def turnos_abierto(request: Request, id_usuario: int):
    t = await repos_de(request).turnos.abierto_de(id_usuario)
    if t is None:
        raise HTTPException(404, f"El usuario {id_usuario} no tiene ningún turno abierto.")
    return t


@router.get("/turnos/{id_}", tags=T_TUR, summary="Ver un turno")
@con_bd
async def turnos_ver(request: Request, id_: int):
    return _404(await repos_de(request).turnos.obtener(id_), "el turno", id_)


@router.post("/turnos", tags=T_TUR, summary="Abrir / crear turno", status_code=201)
@con_bd
async def turnos_crear(request: Request, cuerpo: TurnoNuevo, usuario: str = Depends(exigir_api_key)):
    if cuerpo.estado and cuerpo.estado not in ESTADOS_TURNO:
        raise HTTPException(400, f"Estado '{cuerpo.estado}' no válido. Usa: {', '.join(ESTADOS_TURNO)}.")
    nuevo = await repos_de(request).turnos.crear(cuerpo.id_usuario, cuerpo.turno, cuerpo.inicio,
                                                 cuerpo.fin, cuerpo.estado)
    auditar(request, "turno.alta", usuario, str(nuevo["id"]), {"id_usuario": cuerpo.id_usuario, "turno": cuerpo.turno})
    return nuevo


@router.put("/turnos/{id_}", tags=T_TUR, summary="Modificar turno")
@con_bd
async def turnos_cambiar(request: Request, id_: int, cuerpo: TurnoCambio, usuario: str = Depends(exigir_api_key)):
    if cuerpo.estado is not None and cuerpo.estado not in ESTADOS_TURNO:
        raise HTTPException(400, f"Estado '{cuerpo.estado}' no válido. Usa: {', '.join(ESTADOS_TURNO)}.")
    repo = repos_de(request).turnos
    _404(await repo.obtener(id_), "el turno", id_)
    cambios = cuerpo.model_dump(exclude_none=True)
    salida = await repo.actualizar(id_, cambios)
    auditar(request, "turno.cambio", usuario, str(id_), {"campos": sorted(cambios)})
    return salida


@router.post("/turnos/{id_}/cerrar", tags=T_TUR, summary="Cerrar turno (fin = ahora, estado = cerrado)")
@con_bd
async def turnos_cerrar(request: Request, id_: int, usuario: str = Depends(exigir_api_key)):
    repo = repos_de(request).turnos
    _404(await repo.obtener(id_), "el turno", id_)
    salida = await repo.cerrar(id_)
    auditar(request, "turno.cierre", usuario, str(id_))
    return salida


@router.delete("/turnos/{id_}", tags=T_TUR, summary="Eliminar turno",
               description="Falla con 409 si tiene lecturas asociadas.")
@con_bd
async def turnos_borrar(request: Request, id_: int, usuario: str = Depends(exigir_api_key)):
    if not await repos_de(request).turnos.eliminar(id_):
        raise HTTPException(404, f"No existe el turno {id_}.")
    auditar(request, "turno.baja", usuario, str(id_))
    return {"ok": True}


# ====================================================================== #
# Plc_VR (lecturas)
# ====================================================================== #
class VrMaquinaDatos(BaseModel):
    tag_plc: Optional[str] = Field(default=None, max_length=200)
    tipo: Optional[str] = Field(default=None, max_length=30)
    registro: Optional[str] = Field(default=None, max_length=100)


class LecturaNueva(BaseModel):
    """Todas las columnas opcionales (NULL en la BD si no vienen)."""
    id_usuario: Optional[int] = None
    id_turnos: Optional[int] = None
    maquina: Optional[str] = Field(default=None, max_length=100)
    variable: Optional[str] = Field(default=None, max_length=100)
    valor: Optional[float] = None
    unidad: Optional[str] = Field(default="", max_length=20)
    fecha_hora: Optional[str] = Field(default=None, description="ISO 8601. Vacío = ahora.")
    estado: Optional[str] = Field(default="ok", max_length=20)
    vr_maquina: Optional[VrMaquinaDatos] = None


class LecturaCambio(BaseModel):
    id_usuario: Optional[int] = None
    id_turnos: Optional[int] = None
    maquina: Optional[str] = None
    variable: Optional[str] = None
    valor: Optional[float] = None
    unidad: Optional[str] = None
    fecha_hora: Optional[str] = None
    estado: Optional[str] = None


class LoteLecturas(BaseModel):
    lecturas: List[LecturaNueva] = Field(..., min_length=1, max_length=5000)


@router.get("/plc-vr", tags=T_VR, summary="Listar lecturas (con su VR_maquina)",
            description="Filtros: maquina, variable, id_turnos, id_usuario, desde, hasta (ISO), estado. "
                        "`orden=asc` para cronológico. Paginado.")
@con_bd
async def vr_listar(request: Request, maquina: str = "", variable: str = "", id_turnos: Optional[int] = None,
                    id_usuario: Optional[int] = None, desde: Optional[str] = None, hasta: Optional[str] = None,
                    estado: str = "", orden: str = "desc",
                    limite: int = Query(200, ge=1, le=5000), pagina: int = Query(1, ge=1)):
    return await repos_de(request).plc_vr.listar(limite, pagina, orden, maquina=maquina, variable=variable,
                                                 id_turnos=id_turnos, id_usuario=id_usuario, desde=desde,
                                                 hasta=hasta, estado=estado)


@router.get("/plc-vr/ultimos", tags=T_VR, summary="Último valor guardado de cada máquina·variable")
@con_bd
async def vr_ultimos(request: Request, maquina: str = ""):
    return {"items": await repos_de(request).plc_vr.ultimos(maquina)}


@router.get("/plc-vr/maquinas", tags=T_VR, summary="Máquinas con lecturas guardadas")
@con_bd
async def vr_maquinas(request: Request):
    return {"items": await repos_de(request).plc_vr.maquinas()}


@router.get("/plc-vr/variables", tags=T_VR, summary="Variables guardadas (por máquina)")
@con_bd
async def vr_variables(request: Request, maquina: str = ""):
    return {"items": await repos_de(request).plc_vr.variables(maquina)}


@router.get("/plc-vr/resumen", tags=T_VR, summary="Totales de la tabla Plc_VR")
@con_bd
async def vr_resumen(request: Request):
    return await repos_de(request).plc_vr.resumen()


@router.get("/plc-vr/{id_}", tags=T_VR, summary="Ver una lectura con sus VR_maquina")
@con_bd
async def vr_ver(request: Request, id_: int):
    return _404(await repos_de(request).plc_vr.obtener(id_), "la lectura", id_)


@router.post("/plc-vr", tags=T_VR, summary="Insertar una lectura a mano", status_code=201)
@con_bd
async def vr_crear(request: Request, cuerpo: LecturaNueva, usuario: str = Depends(exigir_api_key)):
    d = cuerpo.model_dump()
    d["vr_maquina"] = cuerpo.vr_maquina.model_dump() if cuerpo.vr_maquina else None
    nuevo = await repos_de(request).plc_vr.crear(**d)
    auditar(request, "plc_vr.alta", usuario, str(nuevo["id"]), {"maquina": cuerpo.maquina, "variable": cuerpo.variable})
    return nuevo


@router.post("/plc-vr/lote", tags=T_VR, summary="Insertar muchas lecturas en una transacción", status_code=201)
@con_bd
async def vr_lote(request: Request, cuerpo: LoteLecturas, usuario: str = Depends(exigir_api_key)):
    filas = []
    for l in cuerpo.lecturas:
        d = l.model_dump(exclude={"vr_maquina"})
        d["fecha_hora"] = d["fecha_hora"] or None
        if l.vr_maquina:
            d.update(l.vr_maquina.model_dump())
        filas.append(d)
    # Las filas sin fecha usan la hora del servidor.
    from datetime import datetime
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S.000")
    for f in filas:
        f["fecha_hora"] = f["fecha_hora"] or ahora
    n = await repos_de(request).plc_vr.insertar_lote(filas)
    auditar(request, "plc_vr.lote", usuario, "", {"insertadas": n})
    return {"ok": True, "insertadas": n}


@router.put("/plc-vr/{id_}", tags=T_VR, summary="Modificar una lectura")
@con_bd
async def vr_cambiar(request: Request, id_: int, cuerpo: LecturaCambio, usuario: str = Depends(exigir_api_key)):
    repo = repos_de(request).plc_vr
    _404(await repo.obtener(id_), "la lectura", id_)
    cambios = cuerpo.model_dump(exclude_none=True)
    salida = await repo.actualizar(id_, cambios)
    auditar(request, "plc_vr.cambio", usuario, str(id_), {"campos": sorted(cambios)})
    return salida


@router.delete("/plc-vr/{id_}", tags=T_VR, summary="Eliminar una lectura (y sus VR_maquina)")
@con_bd
async def vr_borrar(request: Request, id_: int, usuario: str = Depends(exigir_api_key)):
    if not await repos_de(request).plc_vr.eliminar(id_):
        raise HTTPException(404, f"No existe la lectura {id_}.")
    auditar(request, "plc_vr.baja", usuario, str(id_))
    return {"ok": True}


@router.delete("/plc-vr", tags=T_VR, summary="Purgar lecturas anteriores a una fecha",
               description="Mantenimiento a mano (la retención automática está en PUT /historico/retencion). "
                           "`hasta` en ISO 8601; opcionalmente solo una `maquina`.")
@con_bd
async def vr_purgar(request: Request, hasta: str = Query(...), maquina: str = "",
                    usuario: str = Depends(exigir_api_key)):
    n = await repos_de(request).plc_vr.purgar(hasta, maquina)
    auditar(request, "plc_vr.purga", usuario, maquina or "*", {"hasta": hasta, "borradas": n})
    return {"ok": True, "borradas": n}


# ====================================================================== #
# VR_maquina
# ====================================================================== #
class VrMaquinaCambio(BaseModel):
    tag_plc: Optional[str] = Field(default=None, max_length=200)
    tipo: Optional[str] = Field(default=None, max_length=30)
    registro: Optional[str] = Field(default=None, max_length=100)


@router.get("/vr-maquina", tags=T_VRM, summary="Buscar entradas VR_maquina por tag (con su lectura)")
@con_bd
async def vrm_buscar(request: Request, tag_plc: str = "", limite: int = Query(200, ge=1, le=5000),
                     pagina: int = Query(1, ge=1)):
    return await repos_de(request).plc_vr.vr_buscar(tag_plc, limite, pagina)


@router.get("/vr-maquina/{id_}", tags=T_VRM, summary="Ver una entrada VR_maquina")
@con_bd
async def vrm_ver(request: Request, id_: int):
    return _404(await repos_de(request).plc_vr.vr_obtener(id_), "la entrada VR_maquina", id_)


@router.get("/plc-vr/{id_}/vr-maquina", tags=T_VRM, summary="VR_maquina de una lectura")
@con_bd
async def vrm_de_lectura(request: Request, id_: int):
    repo = repos_de(request).plc_vr
    _404(await repo.obtener(id_), "la lectura", id_)
    return {"items": await repo.vr_listar(id_)}


@router.post("/plc-vr/{id_}/vr-maquina", tags=T_VRM, summary="Añadir VR_maquina a una lectura", status_code=201)
@con_bd
async def vrm_crear(request: Request, id_: int, cuerpo: VrMaquinaDatos, usuario: str = Depends(exigir_api_key)):
    repo = repos_de(request).plc_vr
    _404(await repo.obtener(id_), "la lectura", id_)
    nuevo = await repo.vr_crear(id_, cuerpo.tag_plc, cuerpo.tipo, cuerpo.registro)
    auditar(request, "vr_maquina.alta", usuario, str(nuevo["id"]), {"id_plc_VR": id_, "tag_plc": cuerpo.tag_plc})
    return nuevo


@router.put("/vr-maquina/{id_}", tags=T_VRM, summary="Modificar una entrada VR_maquina")
@con_bd
async def vrm_cambiar(request: Request, id_: int, cuerpo: VrMaquinaCambio, usuario: str = Depends(exigir_api_key)):
    repo = repos_de(request).plc_vr
    _404(await repo.vr_obtener(id_), "la entrada VR_maquina", id_)
    cambios = cuerpo.model_dump(exclude_none=True)
    salida = await repo.vr_actualizar(id_, cambios)
    auditar(request, "vr_maquina.cambio", usuario, str(id_), {"campos": sorted(cambios)})
    return salida


@router.delete("/vr-maquina/{id_}", tags=T_VRM, summary="Eliminar una entrada VR_maquina")
@con_bd
async def vrm_borrar(request: Request, id_: int, usuario: str = Depends(exigir_api_key)):
    if not await repos_de(request).plc_vr.vr_eliminar(id_):
        raise HTTPException(404, f"No existe la entrada VR_maquina {id_}.")
    auditar(request, "vr_maquina.baja", usuario, str(id_))
    return {"ok": True}


# ====================================================================== #
# Catálogo de planta: Maquinas y Variables_maquina
# ====================================================================== #
T_MAQ = ["Maquinas (catálogo de planta)"]


class MaquinaNueva(BaseModel):
    codigo: str = Field(..., min_length=1, max_length=20, examples=["R1A"])
    nombre: Optional[str] = Field(default=None, max_length=100)
    familia: Optional[str] = Field(default=None, max_length=30, description="Rompedoras | Integrados")
    linea: Optional[str] = Field(default=None, max_length=10)
    orden: Optional[int] = None
    plc_origen: Optional[str] = Field(default=None, max_length=50)
    plc_host: Optional[str] = Field(default=None, max_length=50)
    maquina_fuente: Optional[str] = Field(default=None, max_length=20)
    estado: Optional[str] = Field(default="activa", max_length=20, description="activa | sin_origen | retirada")
    observacion: Optional[str] = Field(default=None, max_length=500)


class MaquinaCambio(BaseModel):
    nombre: Optional[str] = None
    familia: Optional[str] = None
    linea: Optional[str] = None
    orden: Optional[int] = None
    plc_origen: Optional[str] = None
    plc_host: Optional[str] = None
    maquina_fuente: Optional[str] = None
    estado: Optional[str] = None
    observacion: Optional[str] = None


class VariableMaquinaNueva(BaseModel):
    variable: str = Field(..., min_length=1, max_length=100, examples=["vel_salida"])
    nombre: Optional[str] = Field(default=None, max_length=150)
    grupo: Optional[str] = Field(default=None, max_length=100)
    orden: Optional[int] = None
    unidad: Optional[str] = Field(default=None, max_length=20)
    tag_plc: Optional[str] = Field(default=None, max_length=200)
    plc: Optional[str] = Field(default=None, max_length=50)
    tipo: Optional[str] = Field(default=None, max_length=30)
    factor: Optional[float] = None
    activo: Optional[bool] = True


class VariableMaquinaCambio(BaseModel):
    variable: Optional[str] = None
    nombre: Optional[str] = None
    grupo: Optional[str] = None
    orden: Optional[int] = None
    unidad: Optional[str] = None
    tag_plc: Optional[str] = None
    plc: Optional[str] = None
    tipo: Optional[str] = None
    factor: Optional[float] = None
    activo: Optional[bool] = None


@router.get("/maquinas", tags=T_MAQ, summary="Listar máquinas del catálogo (orden de planta)")
@con_bd
async def maquinas_listar(request: Request, linea: str = "", familia: str = "", estado: str = ""):
    return {"items": await repos_de(request).maquinas.listar(linea, familia, estado)}


@router.get("/maquinas/variables", tags=T_MAQ, summary="Todas las variables del catálogo")
@con_bd
async def maquinas_variables_todas(request: Request):
    return {"items": await repos_de(request).maquinas.variables()}


@router.get("/maquinas/{codigo}", tags=T_MAQ, summary="Ver una máquina con sus variables")
@con_bd
async def maquinas_ver(request: Request, codigo: str):
    return _404(await repos_de(request).maquinas.obtener(codigo), "la máquina", codigo)


@router.post("/maquinas", tags=T_MAQ, summary="Crear máquina", status_code=201)
@con_bd
async def maquinas_crear(request: Request, cuerpo: MaquinaNueva, usuario: str = Depends(exigir_api_key)):
    try:
        nueva = await repos_de(request).maquinas.crear(**cuerpo.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auditar(request, "maquina.alta", usuario, cuerpo.codigo)
    return nueva


@router.put("/maquinas/{codigo}", tags=T_MAQ, summary="Modificar máquina")
@con_bd
async def maquinas_cambiar(request: Request, codigo: str, cuerpo: MaquinaCambio, usuario: str = Depends(exigir_api_key)):
    repo = repos_de(request).maquinas
    _404(await repo.obtener(codigo), "la máquina", codigo)
    cambios = cuerpo.model_dump(exclude_none=True)
    auditar(request, "maquina.cambio", usuario, codigo, {"campos": sorted(cambios)})
    return await repo.actualizar(codigo, cambios)


@router.delete("/maquinas/{codigo}", tags=T_MAQ, summary="Eliminar máquina (y sus variables del catálogo)")
@con_bd
async def maquinas_eliminar(request: Request, codigo: str, usuario: str = Depends(exigir_api_key)):
    n = await repos_de(request).maquinas.eliminar(codigo)
    if not n:
        raise HTTPException(404, f"No existe la máquina {codigo}.")
    auditar(request, "maquina.baja", usuario, codigo)
    return {"ok": True}


@router.get("/maquinas/{codigo}/variables", tags=T_MAQ, summary="Variables de una máquina")
@con_bd
async def maquinas_variables(request: Request, codigo: str):
    return {"items": await repos_de(request).maquinas.variables(codigo)}


@router.post("/maquinas/{codigo}/variables", tags=T_MAQ, summary="Añadir variable a una máquina", status_code=201)
@con_bd
async def maquinas_variable_crear(request: Request, codigo: str, cuerpo: VariableMaquinaNueva,
                                  usuario: str = Depends(exigir_api_key)):
    try:
        nueva = await repos_de(request).maquinas.variable_crear(codigo, **cuerpo.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    auditar(request, "maquina.variable.alta", usuario, f"{codigo}/{cuerpo.variable}")
    return nueva


@router.put("/maquinas/variables/{id_}", tags=T_MAQ, summary="Modificar una variable del catálogo")
@con_bd
async def maquinas_variable_cambiar(request: Request, id_: int, cuerpo: VariableMaquinaCambio,
                                    usuario: str = Depends(exigir_api_key)):
    repo = repos_de(request).maquinas
    _404(await repo.variable_obtener(id_), "la variable", id_)
    cambios = cuerpo.model_dump(exclude_none=True)
    auditar(request, "maquina.variable.cambio", usuario, str(id_), {"campos": sorted(cambios)})
    return await repo.variable_actualizar(id_, cambios)


@router.delete("/maquinas/variables/{id_}", tags=T_MAQ, summary="Eliminar una variable del catálogo")
@con_bd
async def maquinas_variable_eliminar(request: Request, id_: int, usuario: str = Depends(exigir_api_key)):
    if not await repos_de(request).maquinas.variable_eliminar(id_):
        raise HTTPException(404, f"No existe la variable {id_}.")
    auditar(request, "maquina.variable.baja", usuario, str(id_))
    return {"ok": True}
