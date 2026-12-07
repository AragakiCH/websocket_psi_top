# -*- coding: utf-8 -*-
"""
bd_pg.py
========
Una base PostgreSQL DE VERDAD para las pruebas: el SQL de los repositorios se
ejecuta tal cual, con la misma `ConexionDb` (psycopg2) que usa el backend. No
hay traducción ni motor sustituto: lo que pasa aquí es lo que pasa en planta.

De dónde sale el servidor (lo primero que haya):

  1. La variable PSI_TEST_PG, con un usuario que pueda crear bases:
         PSI_TEST_PG=postgresql://postgres:clave@127.0.0.1:5433/postgres
     (por ejemplo `docker run -d -p 5433:5432 -e POSTGRES_PASSWORD=clave postgres:16`).
  2. Los binarios de PostgreSQL de la máquina (initdb / pg_ctl en el PATH o en
     las carpetas habituales): se levanta un servidor temporal en un puerto
     libre y se borra al acabar.

Si no hay ni lo uno ni lo otro, las pruebas que necesitan base se SALTAN
(`pytest.importorskip`-style: `bd_pg.exigir()`), no fallan.

Cada `BdPg()` es una base nueva y vacía (con el esquema que crea el propio
backend al conectar), así que las pruebas no se pisan.
"""
from __future__ import annotations

import atexit
import glob
import os
import pwd
import shutil
import socket
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence
from urllib.parse import unquote, urlparse

import psycopg2

from app.db.conexion import ConexionDb, ConfigDb

_servidor: Optional[dict] = None
_intentado = False
_bases: List[str] = []


def _binarios() -> Optional[Path]:
    donde = shutil.which("initdb")
    if donde:
        return Path(donde).parent
    patrones = ("/usr/lib/postgresql/*/bin", "/usr/pgsql-*/bin", "/opt/homebrew/opt/postgresql*/bin",
                "/usr/local/opt/postgresql*/bin", r"C:\Program Files\PostgreSQL\*\bin")
    for patron in patrones:
        for carpeta in sorted(glob.glob(patron), reverse=True):
            if any((Path(carpeta) / n).exists() for n in ("initdb", "initdb.exe")):
                return Path(carpeta)
    return None


def _levantar() -> Optional[dict]:
    """Servidor temporal con los binarios locales. None si no los hay o no arranca."""
    binarios = _binarios()
    if binarios is None:
        return None
    carpeta = Path(tempfile.mkdtemp(prefix="psi_pg_"))
    prefijo: List[str] = []
    if hasattr(os, "geteuid") and os.geteuid() == 0:       # PostgreSQL se niega a correr como root
        try:
            usuario = pwd.getpwnam("postgres")
        except KeyError:
            return None
        if not shutil.which("runuser"):
            return None
        os.chown(carpeta, usuario.pw_uid, usuario.pw_gid)
        prefijo = ["runuser", "-u", "postgres", "--"]
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        puerto = s.getsockname()[1]
    datos = carpeta / "datos"
    try:
        subprocess.run(prefijo + [str(binarios / "initdb"), "-D", str(datos), "-U", "postgres", "--auth=trust",
                                  "-E", "UTF8"], check=True, capture_output=True, timeout=120)
        opciones = (f"-p {puerto} -c listen_addresses=127.0.0.1 -c unix_socket_directories='' "
                    "-c fsync=off -c synchronous_commit=off -c full_page_writes=off")
        subprocess.run(prefijo + [str(binarios / "pg_ctl"), "-D", str(datos), "-o", opciones,
                                  "-l", str(carpeta / "log"), "-w", "start"],
                       check=True, capture_output=True, timeout=120)
    except (subprocess.SubprocessError, OSError):
        shutil.rmtree(carpeta, ignore_errors=True)
        return None

    def _parar() -> None:
        subprocess.run(prefijo + [str(binarios / "pg_ctl"), "-D", str(datos), "-m", "immediate", "stop"],
                       capture_output=True, timeout=60)
        shutil.rmtree(carpeta, ignore_errors=True)
    atexit.register(_parar)
    return {"host": "127.0.0.1", "port": puerto, "user": "postgres", "password": "", "dbname": "postgres",
            "temporal": True}


def servidor() -> Optional[dict]:
    """Datos del servidor de pruebas, o None si no hay PostgreSQL disponible."""
    global _servidor, _intentado
    if _intentado:
        return _servidor
    _intentado = True
    dsn = os.environ.get("PSI_TEST_PG", "").strip()
    if dsn:
        u = urlparse(dsn)
        _servidor = {"host": u.hostname or "127.0.0.1", "port": u.port or 5432, "user": unquote(u.username or "postgres"),
                     "password": unquote(u.password or ""), "dbname": (u.path or "/postgres").lstrip("/") or "postgres",
                     "temporal": False}
        atexit.register(_borrar_bases)
    else:
        _servidor = _levantar()
    return _servidor


def exigir() -> dict:
    """El servidor de pruebas, o salta la prueba si no hay PostgreSQL."""
    import pytest
    s = servidor()
    if s is None:
        pytest.skip("sin PostgreSQL para las pruebas (define PSI_TEST_PG o instala los binarios; ver tests/bd_pg.py)")
    return s


def _admin():
    s = servidor()
    conn = psycopg2.connect(host=s["host"], port=s["port"], user=s["user"], password=s["password"], dbname=s["dbname"])
    conn.autocommit = True
    return conn


def _borrar_bases() -> None:
    try:
        conn = _admin()
    except Exception:  # noqa: BLE001
        return
    with conn.cursor() as cur:
        for nombre in _bases:
            try:
                cur.execute(f'DROP DATABASE IF EXISTS "{nombre}" WITH (FORCE)')
            except Exception:  # noqa: BLE001
                pass
    conn.close()


class BdPg(ConexionDb):
    """`ConexionDb` real sobre una base recién creada, con ayudas para cargar y mirar datos."""

    def __init__(self) -> None:
        s = exigir()
        self.nombre = f"psi_t_{uuid.uuid4().hex[:12]}"
        conn = _admin()
        with conn.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{self.nombre}"')
        conn.close()
        _bases.append(self.nombre)
        super().__init__(Path(tempfile.mkdtemp(prefix="psi_bd_")))
        self.config = ConfigDb(host=s["host"], port=s["port"], database=self.nombre, usuario=s["user"],
                               password=s["password"], pool_size=6)
        self._conectar_pool()                      # síncrono: conecta y aplica esquema.sql
        self.sql: List[str] = []                   # las sentencias que han pasado por aquí
        self._directa = self._abrir(self.config)   # conexión aparte para las ayudas de las pruebas
        self._cerrojo = threading.Lock()

    # ---- se apunta lo que se ejecuta -------------------------------------- #
    async def consultar(self, sql: str, params: Any = ()) -> List[dict]:
        self.sql.append(sql)
        return await super().consultar(sql, params)

    async def ejecutar(self, sql: str, params: Any = ()) -> int:
        self.sql.append(sql)
        return await super().ejecutar(sql, params)

    async def insertar(self, sql: str, params: Any = ()) -> int:
        self.sql.append(sql)
        return await super().insertar(sql, params)

    # ---- ayudas ------------------------------------------------------------ #
    def cargar(self, filas: Iterable[Sequence[Any]]) -> int:
        """Carga rápida: filas (maquina, variable, valor, fecha_hora[, unidad])."""
        from psycopg2.extras import execute_values
        datos = [(f[0], f[1], f[2], f[3], f[4] if len(f) > 4 else None) for f in filas]
        with self._cerrojo, self._directa.cursor() as cur:
            execute_values(cur, "INSERT INTO plc_vr (maquina, variable, valor, fecha_hora, unidad, estado) VALUES %s",
                           datos, template="(%s, %s, %s, %s, %s, 'ok')", page_size=5000)
        return len(datos)

    def contar(self, tabla: str = "plc_vr", donde: str = "TRUE") -> int:
        return int(self.filas(f"SELECT COUNT(*) FROM {tabla} WHERE {donde}")[0][0])

    def filas(self, sql: str, params: Any = None) -> List[tuple]:
        with self._cerrojo, self._directa.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else []

    def ejecutar_ya(self, sql: str, params: Any = None) -> None:
        self.filas(sql, params)
