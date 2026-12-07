# -*- coding: utf-8 -*-
"""
conexion.py
===========
La conexión con PostgreSQL (`psi_top`) que VIVE en el backend.

  * La configuración (host, puerto, base, usuario, contraseña) se guarda en
    `datos/db_conexion.json` con la contraseña cifrada (misma clave Fernet
    que `plcs.json`). Se da de alta o se cambia con `POST /db/conexion`;
    sobrevive a reinicios del servicio.
  * Un SUPERVISOR abre un pequeño pool de conexiones `psycopg2`, lo vigila
    con `SELECT 1` cada pocos segundos y, si el servidor se cae o se
    reinicia, reconecta solo con backoff exponencial. Nadie tiene que
    volver a introducir credenciales.
  * Al conectar aplica `esquema.sql` (idempotente): en una base recién
    creada deja las tablas hechas; en una que ya las tiene no toca nada.
  * Todo el acceso pasa por `consultar` / `ejecutar` / `ejecutar_muchos`,
    que corren el trabajo bloqueante del driver en un hilo para no parar
    el bucle asyncio donde viven los PLCs y el WebSocket.

psycopg2-binary trae libpq dentro del wheel: no hay que instalar nada más
en el contenedor. Placeholders: `%s` (posicionales) o `%(nombre)s`; un `%`
literal en una sentencia con parámetros se escribe `%%`. NUNCA se interpola
un valor en el SQL con f-strings.

FECHAS. Todas las columnas son TIMESTAMP sin zona, en hora local de planta.
Cada sesión fija su zona (la de la variable TZ del backend o, si no la hay,
el desfase del reloj local) para que LOCALTIMESTAMP —los valores por
defecto— dé esa misma hora local sea cual sea la zona del servidor.

Hasta la v1.6 la base era SQL Server (pymssql). Para traer los datos de
allí: `python -m app.db.migrar_sqlserver` (ver docs/POSTGRES.md).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from app.stores.base import Cifrador, escribir_json_atomico, leer_json_tolerante

logger = logging.getLogger("db.conexion")

FICHERO = "db_conexion.json"
ESQUEMA = Path(__file__).with_name("esquema.sql")
PUERTO = 5432
USUARIO = "psi_top"


def _ahora_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _params(params: Any) -> Any:
    """Sin parámetros se pasa None: así un `%` literal en el SQL no se toma por marcador."""
    if isinstance(params, (list, tuple)):
        return tuple(params) if params else None
    return params or None


def _version_corta(texto: Any) -> str:
    """`PostgreSQL 16.4 (Debian…) on x86_64…` → `PostgreSQL 16.4 (Debian…)`."""
    linea = str(texto or "").splitlines()[0] if texto else ""
    return linea.split(" on ")[0].strip()


def _zona_de_sesion() -> str:
    """
    Sentencia que fija la zona horaria de la sesión a la hora local del
    backend: por nombre si TZ lo da (`America/Lima`), y si no por el desfase
    actual del reloj (`-05:00`).
    """
    tz = (os.environ.get("TZ") or "").strip()
    if tz and re.fullmatch(r"[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){1,2}", tz):
        return f"SET TIME ZONE '{tz}'"
    desfase = datetime.now().astimezone().utcoffset()
    minutos = int(desfase.total_seconds() // 60) if desfase is not None else 0
    signo = "-" if minutos < 0 else "+"
    return f"SET TIME ZONE INTERVAL '{signo}{abs(minutos) // 60:02d}:{abs(minutos) % 60:02d}' HOUR TO MINUTE"


def _deshacer(conn) -> None:
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001  (la conexión ya estaba caída)
        pass


def _autocommit(conn) -> None:
    try:
        conn.autocommit = True
    except Exception:  # noqa: BLE001
        pass


class ErrorBd(RuntimeError):
    """La base de datos no está disponible o la operación falló."""


class BdNoConfigurada(ErrorBd):
    """Todavía no se ha dado de alta ninguna conexión."""


@dataclass
class ConfigDb:
    host: str
    port: int = PUERTO
    database: str = "psi_top"
    usuario: str = USUARIO
    password: str = ""
    login_timeout: int = 10     # s para abrir sesión
    query_timeout: int = 30     # s por consulta
    pool_size: int = 4

    def publico(self) -> dict:
        d = asdict(self)
        d["password"] = "********" if self.password else ""
        return d


class ConexionDb:
    """Pool de conexiones psycopg2 con supervisor de reconexión."""

    def __init__(self, carpeta: Path, healthcheck_interval: float = 15.0,
                 reconnect_max_delay: float = 30.0) -> None:
        self._ruta = carpeta / FICHERO
        self._cifrador = Cifrador(carpeta)
        self._healthcheck_interval = healthcheck_interval
        self._reconnect_max_delay = reconnect_max_delay

        self.config: Optional[ConfigDb] = self._cargar()
        self.estado: str = "sin_configurar" if self.config is None else "desconectada"
        self.ultimo_error: str = ""
        self.conectada_desde: str = ""
        self.reconexiones: int = 0
        self.version_servidor: str = ""

        self._pool: List[Any] = []
        self._pool_lock = threading.Lock()
        self._en_uso = 0
        self._running = False
        self._supervisor: Optional[asyncio.Task] = None
        self._despertar: Optional[asyncio.Event] = None

    # ------------------------------------------------------------------ #
    # Configuración persistida
    # ------------------------------------------------------------------ #
    def _cargar(self) -> Optional[ConfigDb]:
        d = leer_json_tolerante(self._ruta, None)
        if not isinstance(d, dict) or not d.get("host"):
            return None
        try:
            return ConfigDb(
                host=str(d["host"]), port=int(d.get("port") or PUERTO),
                database=str(d.get("database") or "psi_top"),
                usuario=str(d.get("usuario") or USUARIO),
                password=self._cifrador.descifrar(d.get("password", "") or ""),
                login_timeout=int(d.get("login_timeout") or 10),
                query_timeout=int(d.get("query_timeout") or 30),
                pool_size=int(d.get("pool_size") or 4))
        except Exception as exc:  # noqa: BLE001
            logger.error("db_conexion.json ilegible (%s); sin conexión configurada.", exc)
            return None

    def _guardar(self, cfg: ConfigDb) -> None:
        d = asdict(cfg)
        d["password"] = self._cifrador.cifrar(cfg.password or "")
        d["actualizado_en"] = _ahora_iso()
        escribir_json_atomico(self._ruta, d)

    # ------------------------------------------------------------------ #
    # Ciclo de vida
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        self._running = True
        self._despertar = asyncio.Event()
        self._supervisor = asyncio.create_task(self._bucle_supervisor())
        if self.config is None:
            logger.info("Base de datos sin configurar: dala de alta con POST /db/conexion.")

    async def stop(self) -> None:
        self._running = False
        if self._supervisor is not None:
            self._supervisor.cancel()
            try:
                await self._supervisor
            except asyncio.CancelledError:
                pass
        await asyncio.to_thread(self._cerrar_pool)
        self.estado = "desconectada" if self.config else "sin_configurar"

    async def configurar(self, cfg: ConfigDb) -> dict:
        """Guarda una configuración nueva, cierra el pool y reconecta YA."""
        self._guardar(cfg)
        self.config = cfg
        self.ultimo_error = ""
        await asyncio.to_thread(self._cerrar_pool)
        self.estado = "desconectada"
        if self._despertar is not None:
            self._despertar.set()
        # Un intento inmediato para poder responder si las credenciales valen.
        try:
            await asyncio.to_thread(self._conectar_pool)
        except Exception as exc:  # noqa: BLE001
            self.estado = "error"
            self.ultimo_error = f"{type(exc).__name__}: {exc}"[:400]
        return self.publico()

    async def eliminar(self) -> None:
        await asyncio.to_thread(self._cerrar_pool)
        self.config = None
        self.estado = "sin_configurar"
        self.ultimo_error = ""
        try:
            self._ruta.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("No se pudo borrar %s: %s", self._ruta, exc)

    async def probar(self, cfg: ConfigDb) -> dict:
        """Abre UNA sesión con esa configuración, consulta y cierra. No guarda nada."""
        def _probar():
            conn = self._abrir(cfg)
            try:
                cur = self._cursor(conn)
                cur.execute("SELECT version() AS version, current_database() AS base, current_user AS usuario, "
                            "LOCALTIMESTAMP(0) AS hora_servidor")
                fila = cur.fetchone()
                cur.execute("SELECT table_name AS name FROM information_schema.tables "
                            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE' ORDER BY table_name")
                tablas = [r["name"] for r in cur.fetchall()]
                return {"ok": True, "version": _version_corta(fila["version"]),
                        "base": fila["base"], "usuario": fila["usuario"],
                        "hora_servidor": str(fila["hora_servidor"]), "tablas": tablas}
            finally:
                conn.close()
        try:
            return await asyncio.to_thread(_probar)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # ------------------------------------------------------------------ #
    # Pool (hilo)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _abrir(cfg: ConfigDb):
        import psycopg2
        conn = psycopg2.connect(
            host=cfg.host, port=cfg.port, user=cfg.usuario, password=cfg.password, dbname=cfg.database,
            connect_timeout=cfg.login_timeout, application_name="psi_top_backend",
            options=f"-c statement_timeout={int(cfg.query_timeout) * 1000}")
        conn.autocommit = True
        conn.set_client_encoding("UTF8")
        with conn.cursor() as cur:
            cur.execute(_zona_de_sesion())
        return conn

    @staticmethod
    def _cursor(conn):
        """Cursor que devuelve cada fila como diccionario {columna: valor}."""
        from psycopg2.extras import RealDictCursor
        return conn.cursor(cursor_factory=RealDictCursor)

    def _aplicar_esquema(self, conn) -> None:
        """Crea las tablas e índices que falten (esquema.sql es idempotente)."""
        try:
            sql = ESQUEMA.read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning("No se pudo leer %s: %s", ESQUEMA, exc)
            return
        conn.autocommit = False
        try:
            with conn.cursor() as cur:
                # Dos backends arrancando a la vez no deben pisarse creando lo mismo.
                cur.execute("SELECT pg_advisory_xact_lock(770160)")
                cur.execute(sql)
            conn.commit()
        except Exception as exc:  # noqa: BLE001  (usuario sin permiso de CREATE: se sigue con lo que haya)
            conn.rollback()
            logger.warning("No se pudo aplicar el esquema (%s). Se continúa con las tablas existentes.",
                           str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__)
        finally:
            conn.autocommit = True

    def _conectar_pool(self) -> None:
        if self.config is None:
            raise BdNoConfigurada("No hay ninguna conexión configurada.")
        conn = self._abrir(self.config)
        cur = conn.cursor()
        cur.execute("SELECT version()")
        self.version_servidor = _version_corta(cur.fetchone()[0])
        if self.estado != "conectada":
            self._aplicar_esquema(conn)
        with self._pool_lock:
            self._pool.append(conn)
        if self.estado != "conectada":
            self.estado = "conectada"
            self.conectada_desde = _ahora_iso()
            self.ultimo_error = ""
            logger.info("Base de datos conectada: %s:%s/%s (%s)", self.config.host,
                        self.config.port, self.config.database, self.version_servidor)

    def _cerrar_pool(self) -> None:
        with self._pool_lock:
            conns, self._pool = self._pool, []
        for c in conns:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass

    def _tomar(self):
        """Una conexión del pool, o una nueva si está vacío (hasta pool_size en uso)."""
        with self._pool_lock:
            if self._pool:
                self._en_uso += 1
                return self._pool.pop()
            if self.config is None:
                raise BdNoConfigurada("No hay ninguna conexión configurada (POST /db/conexion).")
            if self._en_uso >= self.config.pool_size:
                raise ErrorBd(f"Pool de conexiones agotado ({self.config.pool_size} en uso).")
            self._en_uso += 1
        try:
            return self._abrir(self.config)
        except Exception:
            with self._pool_lock:
                self._en_uso -= 1
            raise

    def _devolver(self, conn, rota: bool) -> None:
        with self._pool_lock:
            self._en_uso -= 1
            if rota:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
            elif len(self._pool) < (self.config.pool_size if self.config else 1):
                self._pool.append(conn)
            else:
                conn.close()

    @staticmethod
    def _es_desconexion(exc: Exception, conn=None) -> bool:
        import psycopg2
        from psycopg2 import errors
        if conn is not None and getattr(conn, "closed", 0):
            return True
        # Una consulta cancelada por tiempo (statement_timeout) no es una caída: la sesión sigue viva.
        if isinstance(exc, errors.QueryCanceled):
            return False
        return isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))

    def _con_conexion(self, fn):
        if self.config is None:
            raise BdNoConfigurada("No hay ninguna conexión configurada (POST /db/conexion).")
        if self.estado != "conectada":
            raise ErrorBd(f"La base de datos no está conectada ({self.estado}). {self.ultimo_error}".strip())
        conn = self._tomar()
        rota = False
        try:
            return fn(conn)
        except Exception as exc:
            if self._es_desconexion(exc, conn):
                rota = True
                self.estado = "reconectando"
                self.ultimo_error = f"{type(exc).__name__}: {exc}"[:400]
                if self._despertar is not None:
                    self._despertar.set()
                raise ErrorBd(f"Se perdió la conexión con la base de datos: {exc}") from exc
            raise
        finally:
            self._devolver(conn, rota)

    # ------------------------------------------------------------------ #
    # API de acceso (async)
    # ------------------------------------------------------------------ #
    async def consultar(self, sql: str, params: Sequence[Any] | Dict[str, Any] = ()) -> List[dict]:
        def _q(conn):
            cur = self._cursor(conn)
            cur.execute(sql, _params(params))
            return [dict(f) for f in cur.fetchall()]
        return await asyncio.to_thread(self._con_conexion, _q)

    async def consultar_uno(self, sql: str, params: Sequence[Any] | Dict[str, Any] = ()) -> Optional[dict]:
        filas = await self.consultar(sql, params)
        return filas[0] if filas else None

    async def ejecutar(self, sql: str, params: Sequence[Any] | Dict[str, Any] = ()) -> int:
        """Ejecuta una sentencia y devuelve las filas afectadas."""
        def _e(conn):
            cur = conn.cursor()
            cur.execute(sql, _params(params))
            return cur.rowcount
        return await asyncio.to_thread(self._con_conexion, _e)

    async def insertar(self, sql: str, params: Sequence[Any] | Dict[str, Any] = ()) -> int:
        """INSERT que devuelve el id generado (se le añade `RETURNING id`)."""
        def _i(conn):
            cur = conn.cursor()
            cur.execute(sql.rstrip().rstrip(";") + " RETURNING id", _params(params))
            fila = cur.fetchone()
            return int(fila[0]) if fila and fila[0] is not None else 0
        return await asyncio.to_thread(self._con_conexion, _i)

    async def ejecutar_muchos(self, sql: str, filas: Iterable[Sequence[Any]]) -> int:
        """executemany en UNA transacción. Lo usa el historizador para los lotes."""
        filas = list(filas)
        if not filas:
            return 0

        def _m(conn):
            conn.autocommit = False
            try:
                cur = conn.cursor()
                cur.executemany(sql, filas)
                conn.commit()
            except Exception:
                _deshacer(conn)
                raise
            finally:
                _autocommit(conn)
            return len(filas)
        return await asyncio.to_thread(self._con_conexion, _m)

    async def transaccion(self, fn) -> Any:
        """Ejecuta `fn(cursor)` dentro de una transacción (commit/rollback)."""
        def _t(conn):
            conn.autocommit = False
            try:
                cur = self._cursor(conn)
                salida = fn(cur)
                conn.commit()
                return salida
            except Exception:
                _deshacer(conn)
                raise
            finally:
                _autocommit(conn)
        return await asyncio.to_thread(self._con_conexion, _t)

    # ------------------------------------------------------------------ #
    # Supervisor
    # ------------------------------------------------------------------ #
    async def _bucle_supervisor(self) -> None:
        delay = 2.0
        while self._running:
            if self.config is None:
                await self._esperar(self._healthcheck_interval)
                continue
            if self.estado != "conectada":
                try:
                    await asyncio.to_thread(self._conectar_pool)
                    delay = 2.0
                except Exception as exc:  # noqa: BLE001
                    self.estado = "error" if self.estado in ("desconectada", "error") else "reconectando"
                    self.ultimo_error = f"{type(exc).__name__}: {exc}"[:400]
                    logger.warning("BD no disponible (%s). Reintento en %.0f s.", self.ultimo_error, delay)
                    await self._esperar(delay)
                    delay = min(delay * 2, self._reconnect_max_delay)
                    self.reconexiones += 1
                    continue
            # Conectada: vigilar.
            await self._esperar(self._healthcheck_interval)
            if not self._running or self.estado != "conectada":
                continue
            try:
                await asyncio.to_thread(self._ping)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Watchdog BD: la conexión no responde (%s). Reconectando.", exc)
                self.estado = "reconectando"
                self.ultimo_error = f"{type(exc).__name__}: {exc}"[:400]
                await asyncio.to_thread(self._cerrar_pool)

    def _ping(self) -> None:
        conn = self._tomar()
        rota = False
        try:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
        except Exception:
            rota = True
            raise
        finally:
            self._devolver(conn, rota)

    async def _esperar(self, segundos: float) -> None:
        if self._despertar is None:
            await asyncio.sleep(segundos)
            return
        try:
            await asyncio.wait_for(self._despertar.wait(), timeout=segundos)
        except asyncio.TimeoutError:
            pass
        self._despertar.clear()

    # ------------------------------------------------------------------ #
    def publico(self) -> dict:
        with self._pool_lock:
            libres, en_uso = len(self._pool), self._en_uso
        return {
            "configurada": self.config is not None,
            "estado": self.estado,
            "conexion": self.config.publico() if self.config else None,
            "version_servidor": self.version_servidor,
            "conectada_desde": self.conectada_desde,
            "ultimo_error": self.ultimo_error,
            "reconexiones": self.reconexiones,
            "pool": {"libres": libres, "en_uso": en_uso},
            "fichero": str(self._ruta),
        }
