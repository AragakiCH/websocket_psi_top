# -*- coding: utf-8 -*-
"""
db_routes.py
============
La conexión con SQL Server que vive en el backend.

  GET    /db/conexion          estado (configurada, conectada, versión, pool)
  POST   /db/conexion          guardar credenciales y conectar (persisten)   [API key]
  POST   /db/conexion/probar   probar unas credenciales SIN guardarlas       [API key]
  POST   /db/conexion/reconectar  forzar reconexión con las guardadas       [API key]
  DELETE /db/conexion          olvidar la conexión                           [API key]
  GET    /db/tablas            tablas de la base con su número de filas
"""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.deps import auditar, db_de, exigir_api_key
from app.db.conexion import ConfigDb, ErrorBd

router = APIRouter(prefix="/db", tags=["Base de datos"])


class NuevaConexion(BaseModel):
    host: str = Field(..., examples=["192.168.1.50"], description="IP o nombre del NAS / servidor SQL.")
    port: int = Field(default=1433, ge=1, le=65535, description="1435 para el contenedor psi_top_db del NAS.")
    database: str = Field(default="psi_top")
    usuario: str = Field(default="sa")
    password: str = Field(...)
    login_timeout: int = Field(default=10, ge=1, le=120)
    query_timeout: int = Field(default=30, ge=1, le=600)
    pool_size: int = Field(default=4, ge=1, le=32)

    def a_config(self) -> ConfigDb:
        return ConfigDb(host=self.host.strip(), port=self.port, database=self.database.strip(),
                        usuario=self.usuario.strip(), password=self.password,
                        login_timeout=self.login_timeout, query_timeout=self.query_timeout,
                        pool_size=self.pool_size)


@router.get("/conexion", summary="Estado de la conexión con la base de datos",
            responses={200: {"content": {"application/json": {"example": {
                "configurada": True, "estado": "conectada",
                "conexion": {"host": "192.168.1.50", "port": 1435, "database": "psi_top", "usuario": "sa",
                             "password": "********", "login_timeout": 10, "query_timeout": 30, "pool_size": 4},
                "version_servidor": "Microsoft SQL Server 2022 (RTM-CU…)", "conectada_desde": "…",
                "ultimo_error": "", "reconexiones": 0, "pool": {"libres": 1, "en_uso": 0}}}}}})
async def estado(request: Request) -> dict:
    return db_de(request).publico()


@router.post("/conexion", summary="Guardar la conexión y conectar",
             description="Guarda host, puerto, base, usuario y contraseña (cifrada) en la carpeta de datos "
                         "y abre la conexión. Queda viva en el backend: si el servidor se reinicia, "
                         "reconecta solo. Para cambiarla, vuelve a llamar con los datos nuevos.")
async def configurar(request: Request, cuerpo: NuevaConexion = Body(..., examples=[
        {"host": "192.168.1.50", "port": 1435, "database": "psi_top", "usuario": "sa", "password": "…"}]),
        usuario: str = Depends(exigir_api_key)) -> dict:
    db = db_de(request)
    resultado = await db.configurar(cuerpo.a_config())
    auditar(request, "db.conexion.guardada", usuario, f"{cuerpo.host}:{cuerpo.port}/{cuerpo.database}",
            {"usuario_bd": cuerpo.usuario, "estado": resultado["estado"]},
            "ok" if resultado["estado"] == "conectada" else "error")
    if resultado["estado"] != "conectada":
        # Se guarda igualmente (el supervisor seguirá intentando), pero se avisa.
        raise HTTPException(502, f"Configuración guardada, pero no se pudo conectar: {resultado['ultimo_error']}")
    return resultado


@router.post("/conexion/probar", summary="Probar unas credenciales sin guardarlas",
             description="Abre una sesión, lee la versión, la base, el usuario y las tablas, y cierra.")
async def probar(request: Request, cuerpo: NuevaConexion, usuario: str = Depends(exigir_api_key)) -> dict:
    resultado = await db_de(request).probar(cuerpo.a_config())
    if not resultado.get("ok"):
        raise HTTPException(502, resultado.get("error", "No se pudo conectar."))
    return resultado


@router.post("/conexion/reconectar", summary="Forzar la reconexión con las credenciales guardadas")
async def reconectar(request: Request, usuario: str = Depends(exigir_api_key)) -> dict:
    db = db_de(request)
    if db.config is None:
        raise HTTPException(404, "No hay ninguna conexión configurada.")
    return await db.configurar(db.config)


@router.delete("/conexion", summary="Olvidar la conexión")
async def eliminar(request: Request, usuario: str = Depends(exigir_api_key)) -> dict:
    await db_de(request).eliminar()
    auditar(request, "db.conexion.eliminada", usuario)
    return {"ok": True, "mensaje": "Conexión eliminada. El historizador no podrá guardar hasta configurar otra."}


@router.get("/tablas", summary="Tablas de la base y número de filas")
async def tablas(request: Request) -> dict:
    try:
        filas = await db_de(request).consultar(
            "SELECT t.name AS tabla, SUM(p.rows) AS filas FROM sys.tables t "
            "JOIN sys.partitions p ON p.object_id = t.object_id AND p.index_id IN (0, 1) "
            "GROUP BY t.name ORDER BY t.name")
    except ErrorBd as exc:
        raise HTTPException(503, str(exc))
    return {"tablas": filas}
