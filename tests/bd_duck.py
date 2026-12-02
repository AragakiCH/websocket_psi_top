# -*- coding: utf-8 -*-
"""
bd_duck.py
==========
Una base de datos DE VERDAD para las pruebas, sin SQL Server: el T-SQL de
los repositorios se traduce a DuckDB (sqlglot) y se EJECUTA sobre tablas con
la misma forma que `dbo.Plc_VR` y `dbo.VR_maquina`. Así no solo se comprueba
que el SQL está bien escrito: se comprueba que DEVUELVE lo que debe (cubos,
cambios de valor, reinicios de contadores, purga).

Tiene la misma interfaz que `ConexionDb` (consultar, consultar_uno,
ejecutar, insertar, transaccion), de modo que se le puede dar a cualquier
repositorio o inyectar en `app.state.repos`.

LÍMITES. DuckDB no es SQL Server: lo que se valida es la lógica de las
consultas, no el plan de ejecución ni los tipos exactos. Las vistas de
sistema (`sys.dm_db_partition_stats`, `sys.database_files`, SERVERPROPERTY)
no existen en DuckDB: se contestan con cifras calculadas sobre las tablas.
"""
from __future__ import annotations

import re
import threading
from datetime import date, datetime
from typing import Any, Iterable, List, Optional, Sequence

import duckdb
import sqlglot

_ESQUEMA = """
CREATE SCHEMA IF NOT EXISTS dbo;
CREATE SEQUENCE dbo.seq_plcvr START 1;
CREATE SEQUENCE dbo.seq_vr START 1;
CREATE TABLE dbo.Plc_VR (
    id BIGINT PRIMARY KEY DEFAULT nextval('dbo.seq_plcvr'),
    id_usuario INTEGER, id_turnos INTEGER, maquina VARCHAR, variable VARCHAR, valor DOUBLE,
    unidad VARCHAR, fecha_hora TIMESTAMP, estado VARCHAR);
CREATE TABLE dbo.VR_maquina (
    id INTEGER PRIMARY KEY DEFAULT nextval('dbo.seq_vr'),
    id_plc_VR BIGINT, tag_plc VARCHAR, tipo VARCHAR, registro VARCHAR);
"""

# Bytes por fila que se «inventan» para las vistas de sistema.
BYTES_FILA_PLCVR, BYTES_FILA_VR = 170, 150


def _literal(p: Any) -> str:
    if p is None:
        return "NULL"
    if isinstance(p, bool):
        return "1" if p else "0"
    if isinstance(p, (int, float)):
        return repr(p)
    if isinstance(p, datetime):
        return "'" + p.strftime("%Y-%m-%d %H:%M:%S.") + f"{p.microsecond // 1000:03d}'"
    if isinstance(p, date):
        return f"'{p.isoformat()}'"
    return "'" + str(p).replace("'", "''") + "'"


def interpolar(sql: str, params: Sequence[Any]) -> str:
    """Lo que hace pymssql en el cliente: cada %s por su literal, y %% por %."""
    it = iter(params)

    def _uno(m: re.Match) -> str:
        return "%" if m.group(0) == "%%" else _literal(next(it))

    salida = re.sub(r"%%|%s", _uno, sql)
    resto = list(it)
    assert not resto, f"sobran parámetros ({len(resto)}) en: {sql[:80]}"
    return salida


class BdDuck:
    def __init__(self) -> None:
        self.con = duckdb.connect(":memory:")
        self.con.execute(_ESQUEMA)
        # Una conexión de DuckDB no admite dos llamadas a la vez, y en las pruebas de punta a
        # punta escribe el hilo del backend mientras el de la prueba consulta: de una en una.
        self._cerrojo = threading.RLock()
        self.estado = "conectada"
        self.config = object()
        self.sql: List[str] = []           # T-SQL ya interpolado, tal como llegaría a SQL Server
        self.edicion_express = True

    # ------------------------------------------------------------------ #
    def publico(self) -> dict:
        return {"estado": self.estado}

    def _traducir(self, tsql: str) -> List[str]:
        sqlglot.parse(tsql, read="tsql")                      # tiene que ser T-SQL válido
        return [s for s in sqlglot.transpile(tsql, read="tsql", write="duckdb") if s.strip()]

    def _sistema(self, tsql: str) -> Optional[List[dict]]:
        """Respuestas a las consultas de vistas de sistema, que DuckDB no tiene."""
        if "sys.dm_db_partition_stats" in tsql:
            n = self.con.execute("SELECT COUNT(*) FROM dbo.Plc_VR").fetchone()[0]
            m = self.con.execute("SELECT COUNT(*) FROM dbo.VR_maquina").fetchone()[0]
            return [{"tabla": "Plc_VR", "filas": n, "kb": n * BYTES_FILA_PLCVR // 1024},
                    {"tabla": "VR_maquina", "filas": m, "kb": m * BYTES_FILA_VR // 1024}]
        if "sys.database_files" in tsql:
            n = self.con.execute("SELECT COUNT(*) FROM dbo.Plc_VR").fetchone()[0]
            m = self.con.execute("SELECT COUNT(*) FROM dbo.VR_maquina").fetchone()[0]
            return [{"kb": 8192 + (n * BYTES_FILA_PLCVR + m * BYTES_FILA_VR) // 1024}]
        if "SERVERPROPERTY" in tsql:
            return [{"motor": 4 if self.edicion_express else 2,
                     "edicion": "Express Edition (64-bit)" if self.edicion_express else "Developer Edition (64-bit)"}]
        return None

    def _correr(self, sql: str, params: Sequence[Any] = ()) -> List[dict]:
        with self._cerrojo:
            return self._correr_sin_cerrojo(sql, params)

    def _correr_sin_cerrojo(self, sql: str, params: Sequence[Any] = ()) -> List[dict]:
        tsql = interpolar(sql, list(params))
        self.sql.append(tsql)
        canned = self._sistema(tsql)
        if canned is not None:
            sqlglot.parse(tsql, read="tsql")
            return canned
        filas: List[dict] = []
        for sentencia in self._traducir(tsql):
            if "SCOPE_IDENTITY" in sentencia.upper():
                filas = [{"id": self.con.execute("SELECT MAX(id) FROM dbo.Plc_VR").fetchone()[0]}]
                continue
            cur = self.con.execute(sentencia)
            if cur.description:
                cols = [d[0] for d in cur.description]
                filas = [dict(zip(cols, f)) for f in cur.fetchall()]
            else:
                filas = []
        return filas

    # ---- interfaz de ConexionDb -------------------------------------- #
    async def consultar(self, sql: str, params: Sequence[Any] = ()) -> List[dict]:
        return self._correr(sql, params)

    async def consultar_uno(self, sql: str, params: Sequence[Any] = ()) -> Optional[dict]:
        filas = self._correr(sql, params)
        return filas[0] if filas else None

    async def ejecutar(self, sql: str, params: Sequence[Any] = ()) -> int:
        filas = self._correr(sql, params)
        # DuckDB devuelve una fila {"Count": n} en INSERT / UPDATE / DELETE.
        if filas and len(filas[0]) == 1:
            v = next(iter(filas[0].values()))
            return int(v) if isinstance(v, int) else 0
        return 0

    async def insertar(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._cerrojo:
            self._correr(sql, params)
            return int(self.con.execute("SELECT MAX(id) FROM dbo.Plc_VR").fetchone()[0] or 0)

    async def transaccion(self, fn) -> Any:
        bd = self

        class Cursor:
            def __init__(self) -> None:
                self._filas: List[dict] = []

            def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
                self._filas = bd._correr(sql, params)

            def fetchone(self) -> Optional[dict]:
                return self._filas[0] if self._filas else None

            def fetchall(self) -> List[dict]:
                return self._filas

        with self._cerrojo:
            self.con.execute("BEGIN")
            try:
                salida = fn(Cursor())
            except Exception:
                self.con.execute("ROLLBACK")
                raise
            self.con.execute("COMMIT")
            return salida

    # ---- ayudas para las pruebas -------------------------------------- #
    def cargar(self, filas: Iterable[Sequence[Any]]) -> int:
        """Carga rápida: filas (maquina, variable, valor, fecha_hora[, unidad])."""
        datos = [(f[0], f[1], f[2], f[3], f[4] if len(f) > 4 else None) for f in filas]
        with self._cerrojo:
            for i in range(0, len(datos), 2000):          # por tandas de literales: mucho más rápido que executemany
                valores = ", ".join("(" + ", ".join(_literal(x) for x in fila) + ", 'ok')" for fila in datos[i:i + 2000])
                self.con.execute("INSERT INTO dbo.Plc_VR (maquina, variable, valor, fecha_hora, unidad, estado) "
                                 f"VALUES {valores}")
        return len(datos)

    def contar(self, tabla: str = "Plc_VR", donde: str = "1=1") -> int:
        with self._cerrojo:
            return int(self.con.execute(f"SELECT COUNT(*) FROM dbo.{tabla} WHERE {donde}").fetchone()[0])

    def filas(self, sql: str) -> List[tuple]:
        with self._cerrojo:
            return self.con.execute(sql).fetchall()
