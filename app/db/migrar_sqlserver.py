# -*- coding: utf-8 -*-
"""
migrar_sqlserver.py
===================
Copia TODO lo que hay en la base antigua de SQL Server (`psi_top`) a la nueva
de PostgreSQL, conservando los `id`, y deja el backend apuntando a PostgreSQL.

Se lanza UNA vez, dentro del contenedor del backend (que ya trae los dos
drivers), con el PostgreSQL nuevo levantado y el SQL Server todavía vivo:

    docker exec -it psi_top_backend python -m app.db.migrar_sqlserver

Qué hace, en orden:
  1. ORIGEN: la conexión de SQL Server que el backend tenía guardada
     (`db_conexion.json`; hace una copia en `db_conexion.sqlserver.json` y a
     partir de ahí usa esa copia). Se puede dar a mano con --origen-*.
  2. DESTINO: PostgreSQL (--pg-host psi_top_pg, base y usuario psi_top; la
     contraseña la pregunta, o va en --pg-password / PSI_TOP_PG_PASSWORD).
     Crea las tablas si no están (esquema.sql).
  3. Copia Usuarios, Turnos, Maquinas, Variables_maquina, Plc_VR y VR_maquina
     por lotes, en ese orden (por las claves foráneas), y pone los contadores
     de `id` a continuación del último copiado.
  4. COMPRUEBA que origen y destino tienen las mismas filas y los mismos id
     mínimo y máximo en cada tabla. Si algo no cuadra, lo dice y NO activa.
  5. ACTIVA: le dice al backend que use PostgreSQL (POST /db/conexion; no hay
     que reiniciar y lo que tenía en cola se guarda). Con --no-activar, no.

No borra ni modifica nada en SQL Server. Si el destino ya tiene datos se
niega a seguir salvo --continuar (copia solo lo que falta, por id) o
--vaciar-destino (lo vacía y empieza de cero).
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from app.db.conexion import ESQUEMA, FICHERO, ConexionDb, ConfigDb

COPIA_ORIGEN = "db_conexion.sqlserver.json"
LOTE = 5000

# (tabla en SQL Server, tabla en PostgreSQL, columnas en SQL Server, columnas en PostgreSQL)
TABLAS: List[Tuple[str, str, Tuple[str, ...], Tuple[str, ...]]] = [
    ("Usuarios", "usuarios",
     ("id", "nombre", "correo", "contrasena", "rol", "fecha_creacion", "ultimo_acceso", "estado"), ()),
    ("Turnos", "turnos", ("id", "id_usuario", "turno", "inicio", "fin", "estado"), ()),
    ("Maquinas", "maquinas",
     ("id", "codigo", "nombre", "familia", "linea", "orden", "plc_origen", "plc_host", "maquina_fuente", "estado",
      "observacion", "actualizado"), ()),
    ("Variables_maquina", "variables_maquina",
     ("id", "codigo_maquina", "variable", "nombre", "grupo", "orden", "unidad", "tag_plc", "plc", "tipo", "factor",
      "activo"), ()),
    ("Plc_VR", "plc_vr",
     ("id", "id_usuario", "id_turnos", "maquina", "variable", "valor", "unidad", "fecha_hora", "estado"), ()),
    ("VR_maquina", "vr_maquina", ("id", "id_plc_VR", "tag_plc", "tipo", "registro"),
     ("id", "id_plc_vr", "tag_plc", "tipo", "registro")),
]
BOOLEANAS = {"usuarios": ("estado",), "variables_maquina": ("activo",)}


def _decir(texto: str = "") -> None:
    print(texto, flush=True)


# ====================================================================== #
# Origen: SQL Server
# ====================================================================== #
class OrigenSqlServer:
    """Lo poco que hay que saber leer de la base antigua. (Las pruebas lo sustituyen por uno en memoria.)"""

    def __init__(self, cfg: ConfigDb) -> None:
        import pymssql
        self.cfg = cfg
        self._conn = pymssql.connect(
            server=cfg.host, port=cfg.port, user=cfg.usuario, password=cfg.password, database=cfg.database,
            login_timeout=cfg.login_timeout, timeout=max(120, cfg.query_timeout), charset="UTF-8",
            autocommit=True, tds_version="7.4")

    def descripcion(self) -> str:
        cur = self._conn.cursor()
        cur.execute("SELECT @@VERSION")
        return str(cur.fetchone()[0]).splitlines()[0]

    def existe(self, tabla: str) -> bool:
        cur = self._conn.cursor()
        cur.execute("SELECT OBJECT_ID(%s, 'U')", (f"dbo.{tabla}",))
        return cur.fetchone()[0] is not None

    def resumen(self, tabla: str) -> Tuple[int, Optional[int], Optional[int]]:
        """(filas, id mínimo, id máximo)."""
        cur = self._conn.cursor()
        cur.execute(f"SELECT COUNT_BIG(*), MIN(id), MAX(id) FROM dbo.{tabla}")
        n, a, b = cur.fetchone()
        return int(n or 0), a, b

    def leer(self, tabla: str, columnas: Sequence[str], desde_id: int, n: int) -> List[tuple]:
        """Las `n` filas siguientes a `desde_id`, por orden de id."""
        cur = self._conn.cursor()
        cur.execute(f"SELECT TOP ({int(n)}) {', '.join(columnas)} FROM dbo.{tabla} WHERE id > %s ORDER BY id",
                    (desde_id,))
        return cur.fetchall()

    def cerrar(self) -> None:
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001
            pass


# ====================================================================== #
# Destino: PostgreSQL
# ====================================================================== #
def abrir_destino(cfg: ConfigDb):
    conn = ConexionDb._abrir(ConfigDb(**{**cfg.__dict__, "query_timeout": 0}))      # sin límite por sentencia
    conn.autocommit = False
    with conn.cursor() as cur:
        cur.execute(ESQUEMA.read_text(encoding="utf-8"))
    conn.commit()
    return conn


def _resumen_destino(conn, tabla: str) -> Tuple[int, Optional[int], Optional[int]]:
    with conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*), MIN(id), MAX(id) FROM {tabla}")
        n, a, b = cur.fetchone()
    conn.commit()
    return int(n or 0), a, b


def _convertir(tabla: str, columnas: Sequence[str], filas: Sequence[tuple]) -> List[tuple]:
    """BIT de SQL Server → BOOLEAN (pymssql ya suele darlo como bool; por si llega 0/1)."""
    indices = [columnas.index(c) for c in BOOLEANAS.get(tabla, ()) if c in columnas]
    if not indices:
        return list(filas)
    salida = []
    for f in filas:
        f = list(f)
        for i in indices:
            if f[i] is not None:
                f[i] = bool(f[i])
        salida.append(tuple(f))
    return salida


def migrar(origen, destino, continuar: bool = False, vaciar: bool = False, lote: int = LOTE,
           decir=_decir) -> Dict[str, dict]:
    """
    Copia todas las tablas de `origen` a `destino` (una conexión psycopg2).
    Devuelve {tabla: {origen: (n, min, max), destino: (n, min, max), copiadas, ok}}.
    Lanza RuntimeError si el destino tiene datos y no se pidió continuar ni vaciar.
    """
    from psycopg2.extras import execute_values

    presentes = [t for t in TABLAS if origen.existe(t[0])]
    ausentes = [t[0] for t in TABLAS if t not in presentes]
    if ausentes:
        decir(f"  (no están en el origen y se saltan: {', '.join(ausentes)})")
    con_datos = {t[1]: _resumen_destino(destino, t[1])[0] for t in TABLAS}
    if any(con_datos.values()):
        if vaciar:
            with destino.cursor() as cur:
                cur.execute("TRUNCATE " + ", ".join(t[1] for t in TABLAS) + " RESTART IDENTITY CASCADE")
            destino.commit()
            decir("  Destino vaciado.")
        elif not continuar:
            lleno = ", ".join(f"{k} ({v})" for k, v in con_datos.items() if v)
            raise RuntimeError(f"El destino ya tiene datos: {lleno}. Usa --continuar para copiar solo lo que "
                               "falta o --vaciar-destino para empezar de cero.")

    informe: Dict[str, dict] = {}
    for tabla_o, tabla_d, cols_o, cols_d in presentes:
        cols_d = cols_d or cols_o
        n_origen, _a, _b = origen.resumen(tabla_o)
        ultimo = _resumen_destino(destino, tabla_d)[2] or 0
        copiadas, t0 = 0, time.monotonic()
        sql = f"INSERT INTO {tabla_d} ({', '.join(cols_d)}) VALUES %s"
        while True:
            filas = origen.leer(tabla_o, cols_o, ultimo, lote)
            if not filas:
                break
            with destino.cursor() as cur:
                execute_values(cur, sql, _convertir(tabla_d, cols_d, filas), page_size=1000)
            destino.commit()
            copiadas += len(filas)
            ultimo = filas[-1][0]
            if n_origen > lote:
                ritmo = copiadas / max(0.001, time.monotonic() - t0)
                decir(f"    {tabla_o}: {copiadas:,} / {n_origen:,} ({ritmo:,.0f} filas/s)".replace(",", " "))
        informe[tabla_o] = {"copiadas": copiadas}

    # Los contadores de id siguen donde lo dejó SQL Server.
    with destino.cursor() as cur:
        for _o, tabla_d, _c, _d in TABLAS:
            cur.execute(f"SELECT MAX(id) FROM {tabla_d}")
            maximo = cur.fetchone()[0]
            if maximo is not None:
                cur.execute("SELECT setval(pg_get_serial_sequence(%s, 'id'), %s, true)", (tabla_d, maximo))
    destino.commit()
    destino.autocommit = True
    with destino.cursor() as cur:
        cur.execute("ANALYZE")
    destino.autocommit = False

    for tabla_o, tabla_d, _c, _d in presentes:
        o, d = origen.resumen(tabla_o), _resumen_destino(destino, tabla_d)
        informe[tabla_o].update({"origen": o, "destino": d, "ok": tuple(o) == tuple(d)})
    return informe


# ====================================================================== #
# Configuración y activación
# ====================================================================== #
def carpeta_de_datos(explicita: str = "") -> Path:
    from app.config.rutas import resolver_carpeta_datos
    from app.config.settings import get_settings
    return resolver_carpeta_datos(explicita or get_settings().datos_dir)


def origen_guardado(carpeta: Path) -> Optional[ConfigDb]:
    """La conexión de SQL Server que tenía el backend: de la copia si existe; si no, de db_conexion.json."""
    from app.stores.base import Cifrador
    cifrador = Cifrador(carpeta)
    for nombre in (COPIA_ORIGEN, FICHERO):
        ruta = carpeta / nombre
        try:
            d = json.loads(ruta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not d.get("host") or int(d.get("port") or 0) == 5432:
            continue
        if nombre == FICHERO:                         # primera vez: se guarda la copia antes de tocar nada
            (carpeta / COPIA_ORIGEN).write_text(ruta.read_text(encoding="utf-8"), encoding="utf-8")
        return ConfigDb(host=str(d["host"]), port=int(d.get("port") or 1433), database=str(d.get("database") or "psi_top"),
                        usuario=str(d.get("usuario") or "sa"), password=cifrador.descifrar(d.get("password", "") or ""),
                        login_timeout=int(d.get("login_timeout") or 10), query_timeout=int(d.get("query_timeout") or 30))
    return None


def activar(cfg: ConfigDb, carpeta: Path, decir=_decir) -> bool:
    """Le dice al backend en marcha que use PostgreSQL. Si no contesta, deja el fichero listo para el reinicio."""
    puerto = os.environ.get("PLC_API_PORT", "8000")
    cuerpo = json.dumps({"host": cfg.host, "port": cfg.port, "database": cfg.database, "usuario": cfg.usuario,
                         "password": cfg.password}).encode()
    peticion = urllib.request.Request(f"http://127.0.0.1:{puerto}/db/conexion", data=cuerpo, method="POST",
                                      headers={"Content-Type": "application/json",
                                               "X-API-Key": os.environ.get("PLC_API_KEY", ""),
                                               "X-Usuario": "migrar_sqlserver"})
    try:
        with urllib.request.urlopen(peticion, timeout=30) as r:
            estado = json.loads(r.read().decode()).get("estado")
        decir(f"  El backend ya usa PostgreSQL (estado: {estado}). No hace falta reiniciar.")
        return True
    except (urllib.error.URLError, OSError, ValueError) as exc:
        detalle = exc.read().decode(errors="replace")[:300] if isinstance(exc, urllib.error.HTTPError) else str(exc)
        decir(f"  No se pudo avisar al backend por su API ({detalle}).")
    try:
        ConexionDb(carpeta)._guardar(cfg)
        decir(f"  Conexión nueva guardada en {carpeta / FICHERO}. Reinicia el backend: docker restart psi_top_backend")
        return True
    except Exception as exc:  # noqa: BLE001
        decir(f"  Tampoco se pudo guardar el fichero ({exc}). Configúrala a mano con POST /db/conexion.")
        return False


def _argumentos(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m app.db.migrar_sqlserver",
                                description="Copia la base psi_top de SQL Server a PostgreSQL y activa PostgreSQL.")
    p.add_argument("--datos", default="", help="Carpeta de datos del backend (por defecto, la suya: /data).")
    o = p.add_argument_group("origen (SQL Server); por defecto, la conexión que tenía guardada el backend")
    o.add_argument("--origen-host", default="")
    o.add_argument("--origen-port", type=int, default=1433)
    o.add_argument("--origen-db", default="psi_top")
    o.add_argument("--origen-user", default="sa")
    o.add_argument("--origen-password", default=os.environ.get("PSI_TOP_MSSQL_PASSWORD", ""))
    d = p.add_argument_group("destino (PostgreSQL)")
    d.add_argument("--pg-host", default=os.environ.get("PSI_TOP_PG_HOST", "psi_top_pg"))
    d.add_argument("--pg-port", type=int, default=int(os.environ.get("PSI_TOP_PG_PORT", "5432")))
    d.add_argument("--pg-db", default=os.environ.get("PSI_TOP_PG_DB", "psi_top"))
    d.add_argument("--pg-user", default=os.environ.get("PSI_TOP_PG_USER", "psi_top"))
    d.add_argument("--pg-password", default=os.environ.get("PSI_TOP_PG_PASSWORD", ""),
                   help="Si no se da (ni en PSI_TOP_PG_PASSWORD), se pregunta.")
    p.add_argument("--continuar", action="store_true", help="El destino ya tiene datos: copiar solo lo que falta.")
    p.add_argument("--vaciar-destino", action="store_true", help="Vaciar las tablas del destino antes de copiar.")
    p.add_argument("--no-activar", action="store_true", help="Copiar y comprobar, sin cambiar la conexión del backend.")
    p.add_argument("--lote", type=int, default=LOTE)
    return p.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    a = _argumentos(argv)
    carpeta = carpeta_de_datos(a.datos)
    if a.origen_host:
        cfg_o: Optional[ConfigDb] = ConfigDb(host=a.origen_host, port=a.origen_port, database=a.origen_db,
                                              usuario=a.origen_user, password=a.origen_password)
    else:
        cfg_o = origen_guardado(carpeta)
    if cfg_o is None:
        _decir(f"No encuentro la conexión de SQL Server en {carpeta} (¿ya está migrado?). "
               "Dala con --origen-host, --origen-port, --origen-user y --origen-password.")
        return 2
    clave = a.pg_password or getpass.getpass(f"Contraseña de PostgreSQL ({a.pg_user}@{a.pg_host}): ")
    cfg_d = ConfigDb(host=a.pg_host, port=a.pg_port, database=a.pg_db, usuario=a.pg_user, password=clave)

    _decir(f"ORIGEN   SQL Server  {cfg_o.usuario}@{cfg_o.host}:{cfg_o.port}/{cfg_o.database}")
    try:
        origen = OrigenSqlServer(cfg_o)
        _decir(f"         {origen.descripcion()}")
    except Exception as exc:  # noqa: BLE001
        _decir(f"No se pudo conectar con SQL Server: {exc}")
        return 2
    _decir(f"DESTINO  PostgreSQL  {cfg_d.usuario}@{cfg_d.host}:{cfg_d.port}/{cfg_d.database}")
    try:
        destino = abrir_destino(cfg_d)
    except Exception as exc:  # noqa: BLE001
        _decir(f"No se pudo conectar con PostgreSQL: {str(exc).strip()}")
        return 2

    _decir("\nCopiando…")
    t0 = time.monotonic()
    try:
        informe = migrar(origen, destino, continuar=a.continuar, vaciar=a.vaciar_destino, lote=a.lote)
    except RuntimeError as exc:
        _decir(f"\n{exc}")
        return 3
    finally:
        origen.cerrar()

    _decir(f"\n{'Tabla':<20}{'SQL Server':>14}{'PostgreSQL':>14}   id (mín–máx)")
    todo_bien = True
    for tabla, r in informe.items():
        marca = "ok" if r["ok"] else "NO COINCIDE"
        todo_bien &= r["ok"]
        _decir(f"{tabla:<20}{r['origen'][0]:>14}{r['destino'][0]:>14}   {r['destino'][1]}–{r['destino'][2]}   {marca}")
    _decir(f"\nTiempo: {time.monotonic() - t0:.0f} s")
    destino.close()
    if not todo_bien:
        _decir("\nHay tablas que no coinciden: NO se ha cambiado la conexión del backend. "
               "Repite con --continuar (o --vaciar-destino para empezar de cero).")
        return 1
    if a.no_activar:
        _decir("\nCopia correcta. (--no-activar: el backend sigue con la conexión que tenía.)")
        return 0
    _decir("\nCopia correcta. Activando PostgreSQL en el backend…")
    activar(cfg_d, carpeta)
    _decir("\nSQL Server no se ha tocado: cuando compruebes que todo está en PostgreSQL, puedes quitar su contenedor.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
