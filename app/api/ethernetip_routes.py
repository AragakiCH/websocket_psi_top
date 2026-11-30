# -*- coding: utf-8 -*-
"""
ethernetip_routes.py
====================
Utilidades EtherNet/IP previas al alta de un dispositivo (un gateway
PROFIBUS DP ↔ EtherNet/IP delante de un S7-300, una isla de E/S…):

  POST /ethernetip/identificar      ¿responde? ¿qué equipo es?
  POST /ethernetip/leer-assembly    el bloque crudo de una instancia (hex, por byte y como UINT)
  POST /ethernetip/probar-conexion  abre la conexión de E/S cíclica, espera un paquete y la cierra
  POST /ethernetip/validar-tags     comprueba la sintaxis de una lista enip_tags

Ninguno registra nada: abren una sesión temporal y la cierran. Sirven para
averiguar con el equipo delante las instancias de assembly, los tamaños y
el orden de bytes antes de dar de alta el dispositivo con POST /plcs.
"""
from __future__ import annotations

import asyncio
import time
from typing import Optional

from fastapi import APIRouter, Body, HTTPException
from pydantic import BaseModel, Field

from app.api.plc_routes import OpcionesEnip
from app.config.settings import get_settings
from app.core.endpoint import host_de
from app.drivers.enip_protocolo import ConexionIo, ErrorCip, ErrorEnip, MuxUdp, SesionEnip
from app.drivers.ethernetip_driver import (
    ORDENES,
    PUERTO_TCP,
    PUERTO_UDP,
    normalizar_opciones,
    parsear_endpoint_enip,
    parsear_tags_enip,
    volcado,
)

router = APIRouter(prefix="/ethernetip", tags=["EtherNet/IP"])


class DestinoEnip(BaseModel):
    host: str = Field(..., examples=["192.168.0.50"], description="IP del gateway / adaptador.")
    puerto: int = Field(default=PUERTO_TCP, ge=1, le=65535)
    timeout_s: float = Field(default=3.0, ge=0.5, le=20)


class LecturaAssembly(DestinoEnip):
    instancia: int = Field(..., ge=1, le=65535, examples=[100],
                           description="Instancia del objeto Assembly (la de entrada suele ser 100; viene en el manual o el EDS).")
    orden_bytes: str = Field(default="big", description=" | ".join(ORDENES))


class PruebaConexion(DestinoEnip):
    enip: OpcionesEnip = Field(..., description="Las mismas opciones que en el alta, con modo implícito.")
    espera_s: float = Field(default=2.0, ge=0.2, le=10, description="Cuánto esperar el primer paquete cíclico.")


class ValidarTags(BaseModel):
    enip_tags: str
    enip: Optional[OpcionesEnip] = None


def _destino(cuerpo: DestinoEnip) -> tuple:
    if "://" in cuerpo.host:
        return parsear_endpoint_enip(cuerpo.host)
    host = host_de(cuerpo.host)
    if not host:
        raise HTTPException(400, "Indica la IP del dispositivo.")
    return host, cuerpo.puerto


async def _abrir(cuerpo: DestinoEnip) -> SesionEnip:
    host, puerto = _destino(cuerpo)
    sesion = SesionEnip(host, puerto, cuerpo.timeout_s)
    try:
        await sesion.abrir()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"{host}:{puerto} no responde por EtherNet/IP: {exc}. Revisa la IP, el ping "
                                 f"y que el {puerto}/TCP no esté filtrado.")
    return sesion


@router.post("/identificar", summary="¿Responde por EtherNet/IP y qué equipo es?",
             description="Abre una sesión en el 44818/TCP y pide la identidad (ListIdentity): nombre del "
                         "producto, fabricante, revisión y número de serie.",
             responses={200: {"content": {"application/json": {"example": {
                 "ok": True, "host": "192.168.0.50", "producto": "Anybus X-gateway", "fabricante_id": 90,
                 "tipo_dispositivo": 12, "revision": "1.5", "serie": "A0123456"}}}}})
async def identificar(cuerpo: DestinoEnip) -> dict:
    sesion = await _abrir(cuerpo)
    try:
        ident = await sesion.identidad()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"El dispositivo aceptó la sesión pero no dio su identidad: {exc}")
    finally:
        await sesion.cerrar()
    return {"ok": True, "host": sesion.host, "puerto": sesion.puerto, **ident}


@router.post("/leer-assembly", summary="Leer el bloque crudo de una instancia de assembly",
             description="Get_Attribute_Single (clase 0x04, atributo 3). Devuelve los bytes en hex, uno a uno "
                         "y leídos como UINT/INT de 16 bits con el orden de bytes indicado. Es la forma de "
                         "comprobar con quien programó el PLC qué llega en cada posición (que mande 0x1234 = "
                         "4660 en el primer UInt y ver dónde y cómo aparece).",
             responses={200: {"content": {"application/json": {"example": {
                 "ok": True, "instancia": 100, "bytes": 8, "hex": "00 01 01 63 04 B0 00 2A",
                 "por_byte": [0, 1, 1, 99, 4, 176, 0, 42], "uint16": [1, 355, 1200, 42],
                 "int16": [1, 355, 1200, 42], "orden_bytes": "big"}}}}})
async def leer_assembly(cuerpo: LecturaAssembly) -> dict:
    if cuerpo.orden_bytes not in ORDENES:
        raise HTTPException(400, f"orden_bytes debe ser uno de: {', '.join(ORDENES)}.")
    sesion = await _abrir(cuerpo)
    try:
        datos = await sesion.leer_assembly(cuerpo.instancia)
    except ErrorCip as exc:
        raise HTTPException(400, f"El dispositivo no entrega la instancia {cuerpo.instancia}: {exc}. Algunos "
                                 f"equipos solo dan los datos por la conexión de E/S: prueba "
                                 f"POST /ethernetip/probar-conexion (modo implícito).")
    except (ErrorEnip, ConnectionError) as exc:
        raise HTTPException(502, str(exc))
    finally:
        await sesion.cerrar()
    todos = {o: volcado(datos, o)["uint16"] for o in ORDENES}
    return {"ok": True, "host": sesion.host, "instancia": cuerpo.instancia, **volcado(datos, cuerpo.orden_bytes),
            "uint16_segun_orden": todos}


@router.post("/probar-conexion", summary="Probar la conexión de E/S cíclica (modo implícito)",
             description="Hace el Forward_Open con las instancias y tamaños indicados, espera el primer paquete "
                         "cíclico y cierra. Si el dispositivo rechaza la conexión, el mensaje dice qué parámetro "
                         "no le gusta (instancia, tamaño, propiedad…).")
async def probar_conexion(cuerpo: PruebaConexion = Body(..., examples=[{
        "host": "192.168.0.50",
        "enip": {"modo": "implicito", "conexion": "exclusive_owner", "entrada": 100, "salida": 150, "config": 1,
                 "tam_entrada": 8, "tam_salida": 8, "rpi_ms": 100}}])) -> dict:
    try:
        o = normalizar_opciones({**cuerpo.enip.model_dump(exclude_none=True), "modo": "implicito"})
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    puerto_local = int(getattr(get_settings(), "enip_udp_puerto", PUERTO_UDP) or PUERTO_UDP)
    sesion = await _abrir(cuerpo)
    duenio = o["conexion"] == "exclusive_owner"
    io: Optional[ConexionIo] = None
    try:
        try:
            mux = await MuxUdp.obtener(puerto_local)
        except ConnectionError as exc:
            raise HTTPException(500, str(exc))
        try:
            info = await sesion.forward_open(
                config=o["config"], o2t=o["salida"] if duenio else o["latido"], t2o=o["entrada"],
                tam_o2t=o["tam_salida"] if duenio else 0, tam_t2o=o["tam_entrada"], rpi_ms=o["rpi_ms"],
                cabecera_run_idle=o["run_idle"], puerto_udp_local=puerto_local)
        except ErrorCip as exc:
            mux.soltar()
            raise HTTPException(400, f"El dispositivo rechazó la conexión de E/S: {exc}")
        except (ErrorEnip, ConnectionError) as exc:
            mux.soltar()
            raise HTTPException(502, str(exc))
        io = ConexionIo(sesion, mux, info, o["tam_salida"] if duenio else 0, puerto_udp_destino=o["puerto_udp"])
        io.iniciar()
        limite = time.monotonic() + cuerpo.espera_s
        while time.monotonic() < limite and not io.paquetes_rx:
            await asyncio.sleep(0.02)
        recibidos, entrada = io.paquetes_rx, bytes(io.entrada)
        resultado = {"ok": bool(recibidos), "host": sesion.host, "conexion": o["conexion"],
                     "rpi_ms": info["api_t2o_ms"], "paquetes_recibidos": recibidos, "puerto_udp_local": puerto_local}
        if recibidos:
            resultado.update(volcado(entrada[o["salto_entrada"]:], o["orden_bytes"]))
            resultado["mensaje"] = "Conexión de E/S correcta: el dispositivo envía su bloque cíclicamente."
        else:
            resultado["mensaje"] = (
                f"El dispositivo aceptó la conexión pero no llegó ningún paquete por UDP {puerto_local} en "
                f"{cuerpo.espera_s:.1f} s. Revisa el firewall (UDP {puerto_local} de entrada) y, en Docker, que el "
                f"puerto esté publicado ('{puerto_local}:{puerto_local}/udp').")
        return resultado
    finally:
        if io is not None:
            await io.cerrar()
        await sesion.cerrar()


@router.post("/validar-tags", summary="Comprobar una lista de tags EtherNet/IP",
             description="Devuelve cada tag con su área, bytes que ocupa y tipo, y cuántos bytes hacen falta en "
                         "la entrada y en la salida. 400 con el número de línea si algo no se entiende.")
async def validar_tags(cuerpo: ValidarTags) -> dict:
    try:
        lista = parsear_tags_enip(cuerpo.enip_tags)
        opciones = normalizar_opciones(cuerpo.enip.model_dump(exclude_none=True)) if cuerpo.enip else None
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    necesario = {"IN": 0, "OUT": 0}
    items = []
    for t in lista:
        necesario[t.area] = max(necesario[t.area], t.offset + t.tamano)
        items.append({"nombre": t.nombre, "full_name": f"{t.area}.{t.nombre}", "area": t.area, "offset": t.offset,
                      "bit": t.bit if t.tipo == "BOOL" else None, "tipo": t.tipo, "bytes": t.tamano,
                      "hasta_byte": t.offset + t.tamano - 1, "factor": t.factor, "tipo_en_api": t.tipo_legible})
    avisos = []
    if opciones:
        for area, clave in (("IN", "tam_entrada"), ("OUT", "tam_salida")):
            tam = opciones[clave] - (opciones["salto_entrada"] if area == "IN" else 0)
            if opciones[clave] and necesario[area] > tam:
                avisos.append(f"Los tags del área {area} llegan al byte {necesario[area] - 1} y el bloque tiene {tam} bytes.")
    return {"ok": not avisos, "tags": len(items), "bytes_necesarios": {"entrada": necesario["IN"], "salida": necesario["OUT"]},
            "avisos": avisos, "items": items}
