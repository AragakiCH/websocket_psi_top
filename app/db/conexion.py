# -*- coding: utf-8 -*-
"""
conexion.py
===========
La conexión con SQL Server (`psi_top`) que VIVE en el backend.

  * La configuración (host, puerto, base, usuario, contraseña) se guarda en
    `datos/db_conexion.json` con la contraseña cifrada (misma clave Fernet
    que `plcs.json`). Se da de alta o se cambia con `POST /db/conexion`;
    sobrevive a reinicios del servicio.
  * Un SUPERVISOR abre un pequeño pool de conexiones `pymssql`, lo vigila
    con `SELECT 1` cada pocos segundos y, si el servidor se cae o se
    reinicia (el NAS, por ejemplo), reconecta solo con backoff exponencial.
    Nadie tiene que volver a introducir credenciales.
  * Todo el acceso pasa por `consultar` / `ejecutar` / `ejecutar_muchos`,
    que corren el trabajo bloqueante de pymssql en un hilo para no parar
    el bucle asyncio donde viven los PLCs y el WebSocket.

pymssql trae FreeTDS dentro del wheel: no hay que instalar el driver ODBC
de Microsoft en el contenedor. Placeholders: `%s` (posicionales) o
`%(nombre)s`. NUNCA se interpola un valor en el SQL con f-strings.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from app.stores.base import Cifrador, escribir_json_atomico, leer_json_tolerante

logger = logging.getLogger("db.conexion")

FICHERO = "db_conexion.json"


def _ahora_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ErrorBd(RuntimeError):
    """La base de datos no está disponible o la operación falló."""


class BdNoConfigurada(ErrorBd):
    """Todavía no se ha dado de alta ninguna conexión."""


@dataclass
class ConfigDb:
    host: str
    port: int = 1433
    database: str = "psi_top"
    usuario: str = "sa"
    password: str = ""
    login_timeout: int = 10     # s para abrir sesión
    query_timeout: int = 30     # s por consulta
    pool_size: int = 4

    def publico(self) -> dict:
        d = asdict(self)
        d["password"] = "********" if self.password else ""
        return d


class ConexionDb:
    """Pool de conexiones pymssql con supervisor de reconexión."""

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
                host=str(d["host"]), port=int(d.get("port") or 1433),
                database=str(d.get("database") or "psi_top"),
                usuario=str(d.get("usuario") or "sa"),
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
                cur = conn.cursor(as_dict=True)
                cur.execute("SELECT @@VERSION AS version, DB_NAME() AS base, SUSER_SNAME() AS usuario, "
                            "SYSDATETIME() AS hora_servidor")
                fila = cur.fetchone()
                cur.execute("SELECT name FROM sys.tables ORDER BY name")
                tablas = [r["name"] for r in cur.fetchall()]
                return {"ok": True, "version": str(fila["version"]).splitlines()[0],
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
        import pymssql
        return pymssql.connect(
            server=cfg.host, port=cfg.port, user=cfg.usuario, password=cfg.password,
            database=cfg.database, login_timeout=cfg.login_timeout, timeout=cfg.query_timeout,
            charset="UTF-8", autocommit=True, tds_version="7.4")

    def _conectar_pool(self) -> None:
        if self.config is None:
            raise BdNoConfigurada("No hay ninguna conexión configurada.")
        conn = self._abrir(self.config)
        cur = conn.cursor()
        cur.execute("SELECT @@VERSION")
        self.version_servidor = str(cur.fetchone()[0]).splitlines()[0]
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

    def _es_desconexion(self, exc: Exception) -> bool:
        import pymssql
        if isinstance(exc, (pymssql.OperationalError, pymssql.InterfaceError)):
            return True
        return "connection" in str(exc).lower() or "DB-Lib" in str(exc)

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
            if self._es_desconexion(exc):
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
            cur = conn.cursor(as_dict=True)
            cur.execute(sql, tuple(params) if isinstance(params, (list, tuple)) else params)
            return cur.fetchall()
        return await asyncio.to_thread(self._con_conexion, _q)

    async def consultar_uno(self, sql: str, params: Sequence[Any] | Dict[str, Any] = ()) -> Optional[dict]:
        filas = await self.consultar(sql, params)
        return filas[0] if filas else None

    async def ejecutar(self, sql: str, params: Sequence[Any] | Dict[str, Any] = ()) -> int:
        """Ejecuta una sentencia y devuelve las filas afectadas."""
        def _e(conn):
            cur = conn.cursor()
            cur.execute(sql, tuple(params) if isinstance(params, (list, tuple)) else params)
            return cur.rowcount
        return await asyncio.to_thread(self._con_conexion, _e)

    async def insertar(self, sql: str, params: Sequence[Any] | Dict[str, Any] = ()) -> int:
        """INSERT que devuelve el id generado (SCOPE_IDENTITY)."""
        def _i(conn):
            cur = conn.cursor()
            cur.execute(sql + "; SELECT CAST(SCOPE_IDENTITY() AS BIGINT)",
                        tuple(params) if isinstance(params, (list, tuple)) else params)
            fila = cur.fetchone()
            return int(fila[0]) if fila and fila[0] is not None else 0
        return await asyncio.to_thread(self._con_conexion, _i)

    async def ejecutar_muchos(self, sql: str, filas: Iterable[Sequence[Any]]) -> int:
        """executemany en UNA transacción. Lo usa el historizador para los lotes."""
        filas = list(filas)
        if not filas:
            return 0

        def _m(conn):
            conn.autocommit(False)
            try:
                cur = conn.cursor()
                cur.executemany(sql, filas)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.autocommit(True)
            return len(filas)
        return await asyncio.to_thread(self._con_conexion, _m)

    async def transaccion(self, fn) -> Any:
        """Ejecuta `fn(cursor)` dentro de una transacción (commit/rollback)."""
        def _t(conn):
            conn.autocommit(False)
            try:
                cur = conn.cursor(as_dict=True)
                salida = fn(cur)
                conn.commit()
                return salida
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.autocommit(True)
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
