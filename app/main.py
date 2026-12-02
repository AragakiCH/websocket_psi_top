# -*- coding: utf-8 -*-
"""
main.py
=======
Punto de entrada de la aplicación FastAPI.

  * Configura el logging.
  * Construye los componentes (ConnectionManager, PlcManager, stores,
    auditoría) e inyecta las dependencias en `app.state`.
  * Arranca los supervisores de PLC al iniciar (lifespan startup) y cierra
    todo limpiamente al apagar (lifespan shutdown).
  * Registra los routers REST y el WebSocket.

Arrancar con:
    python run.py
    uvicorn app.main:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import __version__
from app.api import (
    crud_routes,
    db_routes,
    escritura_routes,
    ethernetip_routes,
    export_routes,
    historico_routes,
    planta_routes,
    plc_routes,
    siemens_routes,
    websocket_routes,
)
from app.config.rutas import describir, resolver_carpeta_datos
from app.config.settings import get_settings
from app.core.auditoria import Auditoria
from app.core.connection_manager import ConnectionManager
from app.core.grabador import Grabador
from app.core.historico_consultas import ConsultasHistorico
from app.core.historizador import Historizador
from app.core.planta import Planta, alta_desde_modelo
from app.core.plc_manager import PlcManager
from app.core.sesiones import Sesiones
from app.db.conexion import ConexionDb, ConfigDb
from app.db.repositorios import HistoricoRepo, MaquinasRepo, PlcVrRepo, TurnosRepo, UsuariosRepo
from app.stores.escritura_store import EscrituraStore


class Repos:
    """Los repositorios de la base de datos, juntos para inyectarlos en app.state."""

    def __init__(self, db: ConexionDb) -> None:
        self.usuarios = UsuariosRepo(db)
        self.turnos = TurnosRepo(db)
        self.plc_vr = PlcVrRepo(db)
        self.maquinas = MaquinasRepo(db)
        self.historico = HistoricoRepo(db)


def configurar_logging(nivel: str) -> None:
    """
    asyncua es MUY verboso en INFO (cada PublishResult): se sube a WARNING
    salvo que se pida DEBUG explícitamente.
    """
    logging.basicConfig(
        level=getattr(logging, nivel.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    nivel_libs = logging.DEBUG if nivel.upper() == "DEBUG" else logging.WARNING
    for nombre in ("asyncua", "asyncua.client", "asyncua.common.subscription",
                   "asyncua.client.ua_client", "asyncua.uaprotocol", "snap7"):
        logging.getLogger(nombre).setLevel(nivel_libs)


async def _difundir_planta(planta: Planta, manager: ConnectionManager) -> None:
    """
    Cada `parametros.intervalo_ws_ms` evalúa el estado de planta (así se
    sigue el inicio de cada estado aunque nadie pregunte) y, si hay clientes
    WebSocket, les manda el mensaje `planta`. 0 = solo evaluar cada 5 s.
    """
    log = logging.getLogger("planta")
    while True:
        intervalo = int(planta.modelo.parametros.intervalo_ws_ms or 0)
        await asyncio.sleep((intervalo / 1000.0) if intervalo else 5.0)
        if not planta.modelo.maquinas:
            continue
        try:
            completo = (planta.modelo.parametros.ws_detalle or "resumen").lower() == "completo"
            estado = planta.estado(detalle=completo)
            if intervalo and manager.count():
                await manager.broadcast(estado)
        except Exception as exc:  # noqa: BLE001
            log.warning("No se pudo evaluar/difundir el estado de planta: %s", exc)


async def _refrescar_totales_mes(planta: Planta, consultas: ConsultasHistorico, db: ConexionDb,
                                 cada_s: float = 300.0) -> None:
    """
    Horas y metros del mes en curso de cada máquina: se calculan del histórico
    cada 5 minutos y `GET /planta/estado` solo los enseña (campos «totales del
    mes»). Sin base de datos, esos campos salen `sin_dato` con su motivo.
    """
    await asyncio.sleep(10.0)
    while True:
        try:
            if db.config is None:
                planta.fijar_totales_mes(None, "la base de datos no está configurada (POST /db/conexion)")
            elif db.estado != "conectada":
                planta.fijar_totales_mes(None, f"la base de datos no está conectada ({db.estado})")
            elif planta.modelo.maquinas:
                planta.fijar_totales_mes(await consultas.totales_mes())
        except Exception as exc:  # noqa: BLE001
            planta.fijar_totales_mes(None, f"no se pudieron calcular: {type(exc).__name__}: {exc}"[:200])
        await asyncio.sleep(cada_s)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configurar_logging(settings.log_level)
    logger = logging.getLogger("main")

    carpeta: Path = resolver_carpeta_datos(settings.datos_dir or None)
    manager = ConnectionManager()
    plc_manager = PlcManager(manager, settings, carpeta)
    escritura_store = EscrituraStore(carpeta)
    auditoria = Auditoria(carpeta)

    # Base de datos: la conexión vive aquí y se reconecta sola.
    db = ConexionDb(carpeta, healthcheck_interval=settings.db_healthcheck_interval)
    if db.config is None and settings.db_host:
        # Primer arranque con PLC_DB_HOST en el .env: se adopta como configuración inicial.
        db.config = ConfigDb(host=settings.db_host, port=settings.db_port, database=settings.db_name,
                             usuario=settings.db_user, password=settings.db_password)
        db._guardar(db.config)
        db.estado = "desconectada"
    repos = Repos(db)
    # Modelo de planta: máquinas/widgets/campos sobre los tags de los PLC.
    inicial = settings.planta_inicial.strip()
    ruta_inicial = None
    if inicial:
        ruta_inicial = Path(inicial)
        if not ruta_inicial.is_absolute():
            ruta_inicial = Path(__file__).resolve().parents[1] / ruta_inicial
    planta = Planta(carpeta, snapshot_fn=plc_manager.build_snapshot_message, hosts_fn=plc_manager.hosts,
                    inicial=ruta_inicial)
    planta.cargar()

    def _plcs_en_linea() -> set:
        """PLC de los que hay datos frescos (la misma regla que usa el modelo de planta)."""
        max_s = float(planta.modelo.parametros.antiguedad_max_s or 15)
        en_linea = set()
        for p in plc_manager.get_health()["plcs"]:
            sin = p.get("sin_actividad_s")
            if p.get("conectado") and (sin is None or float(sin) <= max_s):
                en_linea.add(p["plc"])
        return en_linea

    # El historizador guarda lo que elige el usuario (capa manual) y, sola, las variables
    # del modelo de planta (capa automática), siempre que haya base de datos configurada.
    historizador = Historizador(carpeta, manager, repos.plc_vr, repos.turnos, repos.usuarios,
                                snapshot_fn=plc_manager.build_snapshot_message,
                                fuente_auto_fn=planta.tags_automaticos, salud_fn=_plcs_en_linea,
                                bd_lista_fn=lambda: db.config is not None)
    consultas = ConsultasHistorico(repos.historico, planta, latido_fn=historizador.latido_estado_s)
    carpeta_export = Path(settings.export_dir) if settings.export_dir else carpeta / "exportaciones"
    grabador = Grabador(manager, carpeta_export, snapshot_fn=plc_manager.build_snapshot_message)

    app.state.settings = settings
    app.state.carpeta_datos = carpeta
    app.state.manager = manager
    app.state.plc_manager = plc_manager
    app.state.escritura_store = escritura_store
    app.state.auditoria = auditoria
    app.state.sesiones = Sesiones(carpeta, settings.token_horas)
    app.state.db = db
    app.state.repos = repos
    app.state.historizador = historizador
    app.state.consultas = consultas
    app.state.grabador = grabador
    app.state.planta = planta

    logger.info("=== PSI Top · backend Siemens (OPC UA + S7comm) v%s ===", __version__)
    logger.info("Datos en: %s | API key: %s | autostart=%s",
                carpeta, "activa" if settings.api_key else "SIN proteger",
                settings.autostart_plcs)

    auditoria.start()
    auditoria.registrar("servicio.arranque", detalle={"version": __version__})
    # Los supervisores corren en segundo plano: la API arranca aunque ningún
    # PLC esté disponible todavía.
    await plc_manager.start()
    if settings.planta_autoalta:
        # Los PLC del modelo de planta que tienen IP y lista de tags quedan
        # dados de alta sin que nadie llame a la API. No hace falta que estén
        # en la red: cada uno reintenta la conexión por su cuenta.
        try:
            altas = await alta_desde_modelo(planta, plc_manager, automatica=True)
            nuevos = [a["plc"] for a in altas if a["ok"] and "ya estaba" not in a["mensaje"]]
            sin_lista = [a["plc"] for a in altas if not a["ok"]]
            if nuevos:
                logger.info("Planta: %d PLC dados de alta desde el modelo: %s", len(nuevos), ", ".join(nuevos))
            if sin_lista:
                logger.info("Planta: sin dar de alta (falta su lista de tags): %s", ", ".join(sin_lista))
        except Exception as exc:  # noqa: BLE001
            logger.error("No se pudieron dar de alta los PLC del modelo de planta: %s", exc)
    await db.start()
    await historizador.start()
    await grabador.start()
    tarea_planta = asyncio.create_task(_difundir_planta(planta, manager))
    tarea_totales = asyncio.create_task(_refrescar_totales_mes(planta, consultas, db))
    logger.info("BD: %s | historizador manual: %s, automático: %s | exportaciones en %s | planta: %d máquinas (%s)",
                db.estado, "activo" if historizador.activo else "en pausa",
                "activo" if historizador.auto_activo else "desactivado", carpeta_export,
                len(planta.modelo.maquinas), planta.cargado_de or "sin modelo")
    try:
        yield
    finally:
        logger.info("=== Apagando servicio: cierre limpio ===")
        auditoria.registrar("servicio.parada")
        for tarea in (tarea_planta, tarea_totales):
            tarea.cancel()
            try:
                await tarea
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        planta._guardar_memoria(forzar=True)
        # Primero quienes CONSUMEN el flujo (vuelcan lo pendiente), luego los PLCs, luego la BD.
        await grabador.stop()
        await historizador.stop()
        await plc_manager.stop()
        await db.stop()
        auditoria.stop()


_DESCRIPCION = """
Backend de conexión con PLCs **Siemens** y transmisión en tiempo real por **WebSocket**.

| Transporte | PLCs | Cómo obtiene los tags | Tiempo real |
|---|---|---|---|
| **OPC UA** (puerto 4840) | S7-1500 · S7-1200 FW ≥ 4.4 con servidor activado | Browse automático de `DataBlocksGlobal` | Subscription nativa |
| **S7comm** (puerto 102) | S7-1200 (cualquier FW) · S7-300/400 · ET 200SP | Lista `nombre;DB;offset;TIPO` (calculable desde las fuentes de TIA) | Polling, solo cambios |

## Flujo de uso

1. `POST /siemens/identificar` → qué CPU es y qué transporte usar.
2. (S7comm) `POST /siemens/importar` → calcular la lista de tags desde las fuentes de TIA.
3. `POST /plcs` → dar de alta el PLC.
4. `ws://<host>:8000/ws` → recibir snapshot y cambios en vivo.
5. `GET /health` · `GET /tags` → estado y últimos valores.
6. `PUT /escritura/permitidos` + `POST /escritura` → escribir (con lista blanca y auditoría).
7. `GET /planta/estado` → la planta ordenada (líneas → máquinas → widgets → campos) con el estado
   EN MARCHA / DETENIDA / SIN COMUNICACIÓN / SIN ORIGEN de cada máquina (ver `docs/PLANTA.md`).

## WebSocket `/ws`

Mensajes que envía el servidor (la clave de `tags` es `"<plc_id>|<tag>"`):

```json
{"type":"snapshot","plcs":{"192.168.0.10":{"estado":"conectado","modelo":"CPU 1516-3 PN/DP"}},
 "tags":{"192.168.0.10|DB_Datos.temperatura":{"plc":"192.168.0.10","tag":"DB_Datos.temperatura",
 "value":53.09,"type":"Float","timestamp":"...","source_ts":"...","delta_ms":512}}}
```
```json
{"timestamp":"...","plc":"192.168.0.10","tag":"DB_Datos.temperatura","value":49.36,
 "type":"Float","source_ts":"...","server_ts":"...","delta_ms":480}
```
```json
{"type":"status","plc":"192.168.0.10","status":"conectado|reconectando","timestamp":"..."}
{"type":"plc_removed","plc_removed":"192.168.0.10","timestamp":"..."}
{"type":"presence","usuarios":[...],"num_clientes":3}
```

Si el mensaje trae `tag`, es un cambio de valor; si no, es de control.
Comandos del cliente: `{"tipo":"ping"}`, `{"tipo":"snapshot"}`,
`{"tipo":"write","plc_id":"...","tag":"...","valor":...}` (requiere `?api_key=`).

## Base de datos, histórico y Excel

| Qué | Dónde |
|---|---|
| Conexión con SQL Server (vive en el backend, reconecta sola) | `POST /db/conexion` · `GET /db/conexion` |
| CRUD de `Usuarios`, `Turnos`, `Plc_VR`, `VR_maquina` | `/usuarios` · `/turnos` · `/plc-vr` · `/vr-maquina` |
| Guardar tags del WebSocket en `Plc_VR` + `VR_maquina` | `PUT /historico/tags` → `POST /historico/iniciar` |
| Variables del modelo de planta: se guardan solas (cadencia por clase) | `PUT /historico/automatico` · `PUT /historico/retencion` |
| Series reducidas y resumen del histórico | `GET /historico/serie` · `/resumen` · `/produccion-diaria` · `/horas-turno` · `/paradas` |
| Excel del histórico o de una grabación en vivo | `GET /export/excel` · `POST /export/grabaciones` |
| Periodo de muestreo por variable | `PUT /plcs/{id}/intervalos` |

Documentación completa en la carpeta `docs/` del proyecto (`API.md`, `API_DB.md`, `HISTORICO.md`).
"""

app = FastAPI(
    title="PSI Top · Backend Siemens OPC UA / S7comm → WebSocket",
    description=_DESCRIPCION,
    version=__version__,
    lifespan=lifespan,
)

# CORS: por defecto cualquier origen (PLC_CORS_ORIGINS=*). Con "*" se usa un
# regex que acepta todo y DEVUELVE el origen concreto, no "*": así las
# peticiones con credenciales (cookies, fetch credentials:"include") también
# pasan en el navegador. Se exponen las cabeceras que lee la web al descargar
# Excel (`Content-Disposition`, `X-Guardado-En`).
_settings_cors = get_settings()
_origenes = _settings_cors.cors_origins or ["*"]
_cors_kwargs = ({"allow_origin_regex": ".*"} if "*" in _origenes else {"allow_origins": _origenes})
app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "X-Guardado-En", "Content-Length"],
    max_age=600,
    **_cors_kwargs,
)

app.include_router(plc_routes.router)
app.include_router(siemens_routes.router)
app.include_router(ethernetip_routes.router)
app.include_router(escritura_routes.router)
app.include_router(db_routes.router)
app.include_router(crud_routes.router)
app.include_router(historico_routes.router)
app.include_router(export_routes.router)
app.include_router(planta_routes.router)
app.include_router(websocket_routes.router, tags=["WebSocket"])


@app.get("/", include_in_schema=False)
async def root():
    return JSONResponse({
        "servicio": "PSI Top · backend Siemens",
        "version": __version__,
        "docs": "/docs",
        "endpoints": ["/health", "/plcs", "/tags", "/browse", "/siemens/identificar",
                      "/siemens/importar", "/escritura", "/ws", "/db/conexion", "/usuarios", "/turnos",
                      "/plc-vr", "/vr-maquina", "/historico", "/historico/serie", "/historico/resumen",
                      "/export/excel", "/export/grabaciones", "/planta/estado"],
    })


@app.get("/sistema", tags=["Sistema"], summary="Información del servicio y la carpeta de datos")
async def sistema():
    s = app.state.settings
    return {
        "version": __version__,
        "datos": describir(app.state.carpeta_datos),
        "api_key_activa": bool(s.api_key),
        "base_de_datos": app.state.db.publico() if hasattr(app.state, "db") else None,
        "historizador": app.state.historizador.estado() if hasattr(app.state, "historizador") else None,
        "planta": ({"nombre": app.state.planta.modelo.nombre, "maquinas": len(app.state.planta.modelo.maquinas),
                    "plcs": len(app.state.planta.modelo.plcs), "cargado_de": app.state.planta.cargado_de,
                    "intervalo_ws_ms": app.state.planta.modelo.parametros.intervalo_ws_ms}
                   if hasattr(app.state, "planta") else None),
        "cors": _origenes,
        "autostart_plcs": s.autostart_plcs,
        "siemens_transporte_por_defecto": s.siemens_transporte,
        "intervalos": {
            "publishing_interval_ms": s.publishing_interval_ms,
            "sampling_interval_ms": s.sampling_interval_ms,
            "s7_poll_interval_ms": s.s7_poll_interval_ms,
            "healthcheck_interval_s": s.healthcheck_interval,
        },
    }
