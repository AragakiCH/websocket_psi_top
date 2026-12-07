# -*- coding: utf-8 -*-
"""
deps.py
=======
Dependencias comunes de los routers: acceso a los componentes que `main.py`
deja en `app.state`, y la protección por clave de API.

SEGURIDAD
---------
Este backend no lleva gestor de usuarios (eso vive en la aplicación que lo
consuma). Lo que sí lleva es una barrera mínima para lo que MODIFICA algo:

  * Si `PLC_API_KEY` está vacía, todo está abierto (desarrollo).
  * Si tiene valor, los endpoints que alteran estado (alta/baja de PLC,
    escritura, lista blanca) exigen la cabecera `X-API-Key` (REST) o el
    parámetro `?api_key=` (WebSocket). Los de solo lectura siguen abiertos.
  * En lugar de la clave vale una SESIÓN de usuario: el token que entrega
    `POST /usuarios/verificar`, en `Authorization: Bearer <token>` (REST) o
    `?token=` (WebSocket). Ver `app/core/sesiones.py`.

La identidad para la auditoría sale de la sesión (nombre del usuario) o, con
clave de API, de la cabecera opcional `X-Usuario`.
"""
from __future__ import annotations

import hmac
from typing import Optional

from fastapi import Header, HTTPException, Request

from app.config.settings import Settings


def settings_de(request: Request) -> Settings:
    return request.app.state.settings


def plc_manager_de(request: Request):
    m = getattr(request.app.state, "plc_manager", None)
    if m is None:
        raise HTTPException(503, "El gestor de PLCs no está disponible.")
    return m


def db_de(request: Request):
    """La ConexionDb (siempre existe; puede estar sin configurar)."""
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(503, "La capa de base de datos no está disponible.")
    return db


def repos_de(request: Request):
    """(UsuariosRepo, TurnosRepo, PlcVrRepo)."""
    r = getattr(request.app.state, "repos", None)
    if r is None:
        raise HTTPException(503, "Los repositorios no están disponibles.")
    return r


def historizador_de(request: Request):
    h = getattr(request.app.state, "historizador", None)
    if h is None:
        raise HTTPException(503, "El historizador no está disponible.")
    return h


def grabador_de(request: Request):
    g = getattr(request.app.state, "grabador", None)
    if g is None:
        raise HTTPException(503, "El grabador no está disponible.")
    return g


def planta_de(request: Request):
    p = getattr(request.app.state, "planta", None)
    if p is None:
        raise HTTPException(503, "El modelo de planta no está disponible.")
    return p


def consultas_de(request: Request):
    """Las consultas del histórico (series, resumen, paradas…)."""
    c = getattr(request.app.state, "consultas", None)
    if c is None:
        raise HTTPException(503, "Las consultas del histórico no están disponibles.")
    return c


def con_bd(fn):
    """
    Decorador para endpoints que usan la BD: traduce `ErrorBd` a 503 (la base
    no está) y los errores de PostgreSQL a 409 (dato duplicado o en uso) o
    400 con el mensaje del servidor, para que el cliente sepa si el problema
    es de conexión o de datos.
    """
    import functools
    import inspect
    import typing

    from app.db.conexion import BdNoConfigurada, ErrorBd

    @functools.wraps(fn)
    async def envoltura(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except BdNoConfigurada as exc:
            raise HTTPException(503, f"{exc} Configúrala con POST /db/conexion.")
        except ErrorBd as exc:
            raise HTTPException(503, str(exc))
        except Exception as exc:  # noqa: BLE001
            import psycopg2
            if isinstance(exc, psycopg2.IntegrityError):
                raise HTTPException(409, _mensaje_sql(exc))
            if isinstance(exc, psycopg2.Error):
                raise HTTPException(400, _mensaje_sql(exc))
            raise

    # FastAPI lee la firma del envoltorio y resuelve las anotaciones (que con
    # `from __future__ import annotations` son cadenas) en el módulo del
    # envoltorio, no en el del endpoint. Se le entrega la firma con los tipos
    # ya resueltos para que encuentre los modelos del router.
    hints = typing.get_type_hints(fn, include_extras=True)
    firma = inspect.signature(fn)
    envoltura.__signature__ = firma.replace(
        parameters=[p.replace(annotation=hints.get(p.name, p.annotation)) for p in firma.parameters.values()],
        return_annotation=hints.get("return", firma.return_annotation))
    return envoltura


def _mensaje_sql(exc: Exception) -> str:
    """El mensaje principal del servidor, con su código SQLSTATE y el detalle si lo trae."""
    diag = getattr(exc, "diag", None)
    principal = (getattr(diag, "message_primary", None) or str(exc)).strip()
    detalle = (getattr(diag, "message_detail", None) or "").strip()
    codigo = getattr(exc, "pgcode", None)
    texto = f"PostgreSQL ({codigo}): {principal}" if codigo else f"PostgreSQL: {principal}"
    return f"{texto} {detalle}".strip()


def escritura_store_de(request: Request):
    s = getattr(request.app.state, "escritura_store", None)
    if s is None:
        raise HTTPException(503, "El almacén de escritura no está disponible.")
    return s


def auditar(request: Request, accion: str, usuario: str = "", recurso: str = "",
            detalle: Optional[dict] = None, resultado: str = "ok") -> None:
    aud = getattr(request.app.state, "auditoria", None)
    if aud is not None:
        aud.registrar(accion, usuario=usuario, recurso=recurso, detalle=detalle, resultado=resultado)


def sesiones_de(request: Request):
    return getattr(request.app.state, "sesiones", None)


def sesion_de(request: Request, authorization: Optional[str] = None) -> Optional[dict]:
    """El usuario de la sesión ({id, nombre, correo, rol, expira}) si la petición trae un token válido."""
    from app.core.sesiones import token_de_cabecera

    ses = sesiones_de(request)
    if ses is None:
        return None
    if authorization is None:
        authorization = request.headers.get("authorization")
    return ses.validar(token_de_cabecera(authorization))


def nombre_de_sesion(sesion: dict) -> str:
    return str(sesion.get("nombre") or sesion.get("correo") or f"usuario {sesion.get('id')}")[:80]


def clave_valida(settings: Settings, clave: Optional[str]) -> bool:
    """Comparación en tiempo constante. Sin clave configurada, todo pasa."""
    if not settings.api_key:
        return True
    return bool(clave) and hmac.compare_digest(clave, settings.api_key)


async def exigir_api_key(
    request: Request,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    x_usuario: Optional[str] = Header(default=None, alias="X-Usuario"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> str:
    """
    Dependencia para los endpoints que MODIFICAN algo. Pasa con la clave de
    API (`X-API-Key`) o con una sesión de usuario (`Authorization: Bearer`).
    Devuelve el nombre de usuario para la auditoría ("" si no se sabe).
    """
    sesion = sesion_de(request, authorization or "")
    if sesion is not None:
        request.state.sesion = sesion
        return nombre_de_sesion(sesion)
    if not clave_valida(settings_de(request), x_api_key):
        if authorization:
            raise HTTPException(401, "Sesión caducada o token inválido: vuelve a entrar (POST /usuarios/verificar).")
        raise HTTPException(401, "Clave de API inválida o ausente (cabecera X-API-Key), o falta la sesión "
                                 "(Authorization: Bearer <token>).")
    return (x_usuario or "").strip()[:80]
