# -*- coding: utf-8 -*-
"""
repositorios.py
===============
Acceso a las tablas de `psi_top`. Un repositorio por entidad, todos sobre
la misma `ConexionDb`. SQL parametrizado SIEMPRE (`%s`): ningún valor del
cliente se concatena en la sentencia. Los nombres de columna que se
actualizan salen de listas blancas, no del cliente.

    UsuariosRepo   Usuarios   (la contraseña se guarda como hash PBKDF2)
    TurnosRepo     Turnos     (abrir / cerrar / listar)
    PlcVrRepo      Plc_VR + VR_maquina (lecturas de PLC y su tag asociado)
    HistoricoRepo  consultas de análisis sobre Plc_VR (series reducidas,
                   cambios de estado, producción) y mantenimiento (tamaño, purga)

Convención de paginación: `limite` (1..5000) y `pagina` (desde 1). Las
consultas con OFFSET/FETCH exigen ORDER BY en SQL Server.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from app.db.conexion import ConexionDb

LIMITE_MAX = 5000


def _paginar(limite: int, pagina: int) -> Tuple[int, int]:
    limite = max(1, min(int(limite or 100), LIMITE_MAX))
    pagina = max(1, int(pagina or 1))
    return limite, (pagina - 1) * limite


def _fecha(v: Any) -> Any:
    """Las fechas se devuelven en ISO 8601 para que JSON no se queje."""
    return v.isoformat(sep=" ", timespec="seconds") if isinstance(v, datetime) else v


def _limpiar(fila: dict, ocultar: Iterable[str] = ()) -> dict:
    return {k: _fecha(v) for k, v in fila.items() if k not in set(ocultar)}


# ====================================================================== #
# Contraseñas: PBKDF2-SHA256 de la stdlib (sin dependencias). No hay login
# en este backend todavía, pero una contraseña NUNCA se guarda en claro.
# ====================================================================== #
def hash_contrasena(texto: str, iteraciones: int = 310_000) -> str:
    sal = os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", texto.encode("utf-8"), sal, iteraciones)
    return f"pbkdf2_sha256${iteraciones}${base64.b64encode(sal).decode()}${base64.b64encode(h).decode()}"


def verificar_contrasena(texto: str, almacenada: str) -> bool:
    try:
        algo, it, sal, h = almacenada.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        calc = hashlib.pbkdf2_hmac("sha256", texto.encode("utf-8"), base64.b64decode(sal), int(it))
        return hmac.compare_digest(calc, base64.b64decode(h))
    except Exception:  # noqa: BLE001
        return False


# ====================================================================== #
# Usuarios
# ====================================================================== #
class UsuariosRepo:
    COLUMNAS = ("id", "nombre", "correo", "rol", "fecha_creacion", "ultimo_acceso", "estado")
    EDITABLES = ("nombre", "correo", "rol", "estado")

    def __init__(self, db: ConexionDb) -> None:
        self.db = db

    async def listar(self, rol: str = "", estado: Optional[bool] = None, buscar: str = "",
                     limite: int = 100, pagina: int = 1) -> dict:
        cond, params = ["1=1"], []
        if rol:
            cond.append("rol = %s"); params.append(rol)
        if estado is not None:
            cond.append("estado = %s"); params.append(1 if estado else 0)
        if buscar:
            cond.append("(nombre LIKE %s OR correo LIKE %s)"); params += [f"%{buscar}%", f"%{buscar}%"]
        where = " AND ".join(cond)
        total = (await self.db.consultar_uno(f"SELECT COUNT(*) AS n FROM dbo.Usuarios WHERE {where}", params))["n"]
        lim, off = _paginar(limite, pagina)
        filas = await self.db.consultar(
            f"SELECT {', '.join(self.COLUMNAS)} FROM dbo.Usuarios WHERE {where} "
            f"ORDER BY id OFFSET %s ROWS FETCH NEXT %s ROWS ONLY", params + [off, lim])
        return {"total": total, "pagina": pagina, "limite": lim, "items": [_limpiar(f) for f in filas]}

    async def obtener(self, id_: int) -> Optional[dict]:
        f = await self.db.consultar_uno(
            f"SELECT {', '.join(self.COLUMNAS)} FROM dbo.Usuarios WHERE id = %s", [id_])
        return _limpiar(f) if f else None

    async def crear(self, nombre: Optional[str] = None, correo: Optional[str] = None,
                    contrasena: Optional[str] = None, rol: Optional[str] = "operador",
                    estado: Optional[bool] = True) -> dict:
        """Todas las columnas admiten NULL; la contraseña se guarda como hash solo si se indica."""
        nuevo = await self.db.insertar(
            "INSERT INTO dbo.Usuarios (nombre, correo, contrasena, rol, estado) VALUES (%s, %s, %s, %s, %s)",
            [nombre or None, correo or None, hash_contrasena(contrasena) if contrasena else None,
             rol or None, None if estado is None else (1 if estado else 0)])
        return await self.obtener(nuevo)

    async def actualizar(self, id_: int, cambios: Dict[str, Any]) -> Optional[dict]:
        sets, params = [], []
        for k, v in cambios.items():
            if k in self.EDITABLES and v is not None:
                sets.append(f"{k} = %s"); params.append((1 if v else 0) if k == "estado" else v)
        if "contrasena" in cambios and cambios["contrasena"]:
            sets.append("contrasena = %s"); params.append(hash_contrasena(cambios["contrasena"]))
        if not sets:
            return await self.obtener(id_)
        params.append(id_)
        await self.db.ejecutar(f"UPDATE dbo.Usuarios SET {', '.join(sets)} WHERE id = %s", params)
        return await self.obtener(id_)

    async def eliminar(self, id_: int) -> int:
        return await self.db.ejecutar("DELETE FROM dbo.Usuarios WHERE id = %s", [id_])

    async def marcar_acceso(self, id_: int) -> None:
        await self.db.ejecutar("UPDATE dbo.Usuarios SET ultimo_acceso = SYSDATETIME() WHERE id = %s", [id_])

    async def verificar(self, correo: str, contrasena: str) -> Optional[dict]:
        f = await self.db.consultar_uno(
            f"SELECT {', '.join(self.COLUMNAS)}, contrasena FROM dbo.Usuarios WHERE correo = %s", [correo])
        if f and f["estado"] and f.get("contrasena") and verificar_contrasena(contrasena, f["contrasena"]):
            await self.marcar_acceso(f["id"])
            return _limpiar(f, ocultar=("contrasena",))
        return None


# ====================================================================== #
# Turnos
# ====================================================================== #
class TurnosRepo:
    COLUMNAS = ("id", "id_usuario", "turno", "inicio", "fin", "estado")
    EDITABLES = ("id_usuario", "turno", "inicio", "fin", "estado")

    def __init__(self, db: ConexionDb) -> None:
        self.db = db

    async def listar(self, id_usuario: Optional[int] = None, estado: str = "",
                     desde: Optional[str] = None, hasta: Optional[str] = None,
                     limite: int = 100, pagina: int = 1) -> dict:
        cond, params = ["1=1"], []
        if id_usuario is not None:
            cond.append("t.id_usuario = %s"); params.append(id_usuario)
        if estado:
            cond.append("t.estado = %s"); params.append(estado)
        if desde:
            cond.append("t.inicio >= %s"); params.append(desde)
        if hasta:
            cond.append("t.inicio <= %s"); params.append(hasta)
        where = " AND ".join(cond)
        total = (await self.db.consultar_uno(f"SELECT COUNT(*) AS n FROM dbo.Turnos t WHERE {where}", params))["n"]
        lim, off = _paginar(limite, pagina)
        filas = await self.db.consultar(
            "SELECT t.id, t.id_usuario, u.nombre AS usuario, t.turno, t.inicio, t.fin, t.estado, "
            "(SELECT COUNT(*) FROM dbo.Plc_VR p WHERE p.id_turnos = t.id) AS lecturas "
            f"FROM dbo.Turnos t LEFT JOIN dbo.Usuarios u ON u.id = t.id_usuario WHERE {where} "
            "ORDER BY t.inicio DESC, t.id DESC OFFSET %s ROWS FETCH NEXT %s ROWS ONLY", params + [off, lim])
        return {"total": total, "pagina": pagina, "limite": lim, "items": [_limpiar(f) for f in filas]}

    async def obtener(self, id_: int) -> Optional[dict]:
        f = await self.db.consultar_uno(
            "SELECT t.id, t.id_usuario, u.nombre AS usuario, t.turno, t.inicio, t.fin, t.estado "
            "FROM dbo.Turnos t LEFT JOIN dbo.Usuarios u ON u.id = t.id_usuario WHERE t.id = %s", [id_])
        return _limpiar(f) if f else None

    async def abierto_de(self, id_usuario: Optional[int]) -> Optional[dict]:
        """Turno abierto más reciente del usuario; con None, el abierto sin usuario."""
        cond = "id_usuario = %s" if id_usuario is not None else "id_usuario IS NULL AND %s = 0"
        f = await self.db.consultar_uno(
            "SELECT TOP 1 id, id_usuario, turno, inicio, fin, estado FROM dbo.Turnos "
            f"WHERE {cond} AND estado = N'abierto' ORDER BY inicio DESC", [id_usuario if id_usuario is not None else 0])
        return _limpiar(f) if f else None

    async def crear(self, id_usuario: Optional[int] = None, turno: Optional[str] = None,
                    inicio: Optional[str] = None, fin: Optional[str] = None,
                    estado: Optional[str] = "abierto") -> dict:
        """`id_usuario` puede ser None (turno sin usuario); `inicio` vacío = ahora."""
        nuevo = await self.db.insertar(
            "INSERT INTO dbo.Turnos (id_usuario, turno, inicio, fin, estado) "
            "VALUES (%s, %s, COALESCE(%s, SYSDATETIME()), %s, %s)",
            [id_usuario, turno or None, inicio, fin, estado or None])
        return await self.obtener(nuevo)

    async def actualizar(self, id_: int, cambios: Dict[str, Any]) -> Optional[dict]:
        sets, params = [], []
        for k, v in cambios.items():
            if k in self.EDITABLES and v is not None:
                sets.append(f"{k} = %s"); params.append(v)
        if not sets:
            return await self.obtener(id_)
        params.append(id_)
        await self.db.ejecutar(f"UPDATE dbo.Turnos SET {', '.join(sets)} WHERE id = %s", params)
        return await self.obtener(id_)

    async def cerrar(self, id_: int) -> Optional[dict]:
        await self.db.ejecutar(
            "UPDATE dbo.Turnos SET fin = COALESCE(fin, SYSDATETIME()), estado = N'cerrado' "
            "WHERE id = %s AND estado = N'abierto'", [id_])
        return await self.obtener(id_)

    async def eliminar(self, id_: int) -> int:
        return await self.db.ejecutar("DELETE FROM dbo.Turnos WHERE id = %s", [id_])


# ====================================================================== #
# Plc_VR + VR_maquina
# ====================================================================== #
class PlcVrRepo:
    COLUMNAS = ("id", "id_usuario", "id_turnos", "maquina", "variable", "valor", "unidad",
                "fecha_hora", "estado")
    EDITABLES = ("id_usuario", "id_turnos", "maquina", "variable", "valor", "unidad", "fecha_hora", "estado")
    VR_EDITABLES = ("tag_plc", "tipo", "registro")

    def __init__(self, db: ConexionDb) -> None:
        self.db = db

    # ---- filtros comunes --------------------------------------------- #
    @staticmethod
    def _where(maquina: str = "", variable: str = "", id_turnos: Optional[int] = None,
               id_usuario: Optional[int] = None, desde: Optional[str] = None,
               hasta: Optional[str] = None, estado: str = "") -> Tuple[str, list]:
        cond, params = ["1=1"], []
        if maquina:
            cond.append("p.maquina = %s"); params.append(maquina)
        if variable:
            cond.append("p.variable = %s"); params.append(variable)
        if id_turnos is not None:
            cond.append("p.id_turnos = %s"); params.append(id_turnos)
        if id_usuario is not None:
            cond.append("p.id_usuario = %s"); params.append(id_usuario)
        if desde:
            cond.append("p.fecha_hora >= %s"); params.append(desde)
        if hasta:
            cond.append("p.fecha_hora <= %s"); params.append(hasta)
        if estado:
            cond.append("p.estado = %s"); params.append(estado)
        return " AND ".join(cond), params

    async def listar(self, limite: int = 200, pagina: int = 1, orden: str = "desc", **filtros) -> dict:
        where, params = self._where(**filtros)
        total = (await self.db.consultar_uno(f"SELECT COUNT(*) AS n FROM dbo.Plc_VR p WHERE {where}", params))["n"]
        lim, off = _paginar(limite, pagina)
        direccion = "ASC" if str(orden).lower() == "asc" else "DESC"
        filas = await self.db.consultar(
            "SELECT p.id, p.id_usuario, p.id_turnos, p.maquina, p.variable, p.valor, p.unidad, "
            "p.fecha_hora, p.estado, v.id AS id_vr_maquina, v.tag_plc, v.tipo, v.registro "
            "FROM dbo.Plc_VR p LEFT JOIN dbo.VR_maquina v ON v.id_plc_VR = p.id "
            f"WHERE {where} ORDER BY p.fecha_hora {direccion}, p.id {direccion} "
            "OFFSET %s ROWS FETCH NEXT %s ROWS ONLY", params + [off, lim])
        return {"total": total, "pagina": pagina, "limite": lim, "items": [_limpiar(f) for f in filas]}

    async def serie(self, **filtros) -> List[dict]:
        """Todas las filas de un rango, en orden cronológico (para exportar). Sin paginar."""
        where, params = self._where(**filtros)
        filas = await self.db.consultar(
            "SELECT p.id, p.maquina, p.variable, p.valor, p.unidad, p.fecha_hora, p.estado, "
            "p.id_usuario, p.id_turnos, v.tag_plc, v.tipo, v.registro "
            "FROM dbo.Plc_VR p LEFT JOIN dbo.VR_maquina v ON v.id_plc_VR = p.id "
            f"WHERE {where} ORDER BY p.fecha_hora ASC, p.id ASC", params)
        return [_limpiar(f) for f in filas]

    async def ultimos(self, maquina: str = "") -> List[dict]:
        """Último valor de cada (maquina, variable)."""
        cond, params = ("WHERE p.maquina = %s", [maquina]) if maquina else ("", [])
        filas = await self.db.consultar(
            "SELECT p.maquina, p.variable, p.valor, p.unidad, p.fecha_hora, p.estado, v.tag_plc, v.tipo "
            "FROM dbo.Plc_VR p LEFT JOIN dbo.VR_maquina v ON v.id_plc_VR = p.id "
            "JOIN (SELECT maquina, variable, MAX(fecha_hora) AS fh FROM dbo.Plc_VR GROUP BY maquina, variable) m "
            "ON m.maquina = p.maquina AND m.variable = p.variable AND m.fh = p.fecha_hora "
            f"{cond} ORDER BY p.maquina, p.variable", params)
        return [_limpiar(f) for f in filas]

    async def maquinas(self) -> List[dict]:
        filas = await self.db.consultar(
            "SELECT maquina, COUNT(DISTINCT variable) AS variables, COUNT(*) AS lecturas, "
            "MIN(fecha_hora) AS primera, MAX(fecha_hora) AS ultima "
            "FROM dbo.Plc_VR GROUP BY maquina ORDER BY maquina")
        return [_limpiar(f) for f in filas]

    async def variables(self, maquina: str = "") -> List[dict]:
        cond, params = ("WHERE maquina = %s", [maquina]) if maquina else ("", [])
        filas = await self.db.consultar(
            "SELECT maquina, variable, MAX(unidad) AS unidad, COUNT(*) AS lecturas, "
            "MIN(fecha_hora) AS primera, MAX(fecha_hora) AS ultima "
            f"FROM dbo.Plc_VR {cond} GROUP BY maquina, variable ORDER BY maquina, variable", params)
        return [_limpiar(f) for f in filas]

    async def obtener(self, id_: int) -> Optional[dict]:
        f = await self.db.consultar_uno(
            "SELECT p.id, p.id_usuario, p.id_turnos, p.maquina, p.variable, p.valor, p.unidad, "
            "p.fecha_hora, p.estado FROM dbo.Plc_VR p WHERE p.id = %s", [id_])
        if not f:
            return None
        salida = _limpiar(f)
        salida["vr_maquina"] = await self.vr_listar(id_)
        return salida

    async def crear(self, id_usuario: Optional[int] = None, id_turnos: Optional[int] = None,
                    maquina: Optional[str] = None, variable: Optional[str] = None,
                    valor: Optional[float] = None, unidad: Optional[str] = "",
                    fecha_hora: Optional[str] = None, estado: Optional[str] = "ok",
                    vr_maquina: Optional[dict] = None) -> dict:
        """Cualquier columna puede ir a NULL; `fecha_hora` vacía = ahora."""
        nuevo = await self.db.insertar(
            "INSERT INTO dbo.Plc_VR (id_usuario, id_turnos, maquina, variable, valor, unidad, fecha_hora, estado) "
            "VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, SYSDATETIME()), %s)",
            [id_usuario, id_turnos, maquina or None, variable or None, valor, unidad or None, fecha_hora,
             estado or None])
        if vr_maquina:
            await self.vr_crear(nuevo, **{k: vr_maquina.get(k) for k in self.VR_EDITABLES})
        return await self.obtener(nuevo)

    async def insertar_lote(self, filas: Sequence[dict]) -> int:
        """
        Inserta muchas lecturas con su VR_maquina en UNA transacción. Es el
        camino del historizador: cada fila trae
        {id_usuario, id_turnos, maquina, variable, valor, unidad, fecha_hora,
         estado, tag_plc, tipo, registro}; id_usuario / id_turnos pueden ser None.
        Devuelve cuántas lecturas se insertaron.
        """
        if not filas:
            return 0

        def _lote(cur):
            n = 0
            for f in filas:
                cur.execute(
                    "INSERT INTO dbo.Plc_VR (id_usuario, id_turnos, maquina, variable, valor, unidad, "
                    "fecha_hora, estado) VALUES (%s, %s, %s, %s, %s, %s, %s, %s); "
                    "SELECT CAST(SCOPE_IDENTITY() AS BIGINT) AS id",
                    (f.get("id_usuario"), f.get("id_turnos"), f.get("maquina"), f.get("variable"), f.get("valor"),
                     f.get("unidad") or None, f.get("fecha_hora"), f.get("estado") or "ok"))
                nuevo = cur.fetchone()["id"]
                if f.get("tag_plc"):
                    cur.execute(
                        "INSERT INTO dbo.VR_maquina (id_plc_VR, tag_plc, tipo, registro) VALUES (%s, %s, %s, %s)",
                        (nuevo, f["tag_plc"], f.get("tipo"), f.get("registro")))
                n += 1
            return n
        return await self.db.transaccion(_lote)

    async def actualizar(self, id_: int, cambios: Dict[str, Any]) -> Optional[dict]:
        sets, params = [], []
        for k, v in cambios.items():
            if k in self.EDITABLES and v is not None:
                sets.append(f"{k} = %s"); params.append(v)
        if sets:
            params.append(id_)
            await self.db.ejecutar(f"UPDATE dbo.Plc_VR SET {', '.join(sets)} WHERE id = %s", params)
        return await self.obtener(id_)

    async def eliminar(self, id_: int) -> int:
        return await self.db.ejecutar("DELETE FROM dbo.Plc_VR WHERE id = %s", [id_])   # VR_maquina en cascada

    async def purgar(self, hasta: str, maquina: str = "") -> int:
        """Borra lecturas anteriores a `hasta` (mantenimiento del límite de Express)."""
        cond, params = "fecha_hora < %s", [hasta]
        if maquina:
            cond += " AND maquina = %s"; params.append(maquina)
        return await self.db.ejecutar(f"DELETE FROM dbo.Plc_VR WHERE {cond}", params)

    # ---- mantenimiento (lo usa el historizador) -------------------------- #
    async def almacenamiento(self) -> dict:
        """
        Cuántas filas hay y cuánto ocupan, sin recorrer la tabla: se lee de
        las vistas de sistema (necesita VIEW DATABASE STATE; `sa` lo tiene).
        {filas, filas_vr_maquina, mb, bd_mb, edicion, limite_mb, primera,
        ultima}; lo que no se pueda saber va a None. `mb` es lo que ocupan
        Plc_VR y VR_maquina con sus índices; `bd_mb`, los ficheros de datos
        de la base entera (lo que cuenta para el tope de 10 GB de Express).
        """
        salida: Dict[str, Any] = {"filas": None, "filas_vr_maquina": None, "mb": None, "bd_mb": None,
                                  "edicion": None, "limite_mb": None, "primera": None, "ultima": None}
        try:
            f = await self.db.consultar_uno(
                "SELECT CAST(SERVERPROPERTY('EngineEdition') AS INT) AS motor, "
                "CAST(SERVERPROPERTY('Edition') AS NVARCHAR(128)) AS edicion")
            if f:
                salida["edicion"] = f.get("edicion")
                salida["limite_mb"] = 10240 if f.get("motor") == 4 else None      # 4 = Express
        except Exception:  # noqa: BLE001
            pass
        try:
            filas = await self.db.consultar(
                "SELECT t.name AS tabla, SUM(CASE WHEN s.index_id IN (0, 1) THEN s.row_count ELSE 0 END) AS filas, "
                "SUM(s.reserved_page_count) * 8 AS kb "
                "FROM sys.dm_db_partition_stats s JOIN sys.tables t ON t.object_id = s.object_id "
                "WHERE t.name IN (N'Plc_VR', N'VR_maquina') GROUP BY t.name")
            por = {str(f["tabla"]).lower(): f for f in filas}
            if "plc_vr" in por:
                salida["filas"] = int(por["plc_vr"]["filas"] or 0)
                salida["filas_vr_maquina"] = int((por.get("vr_maquina") or {}).get("filas") or 0)
                salida["mb"] = round(sum(float(f["kb"] or 0) for f in por.values()) / 1024.0, 1)
            f = await self.db.consultar_uno("SELECT SUM(CAST(size AS BIGINT)) * 8 AS kb FROM sys.database_files WHERE type = 0")
            if f and f.get("kb") is not None:
                salida["bd_mb"] = round(float(f["kb"]) / 1024.0, 1)
        except Exception:  # noqa: BLE001  (sin permiso sobre las vistas de sistema: se cuenta a mano)
            pass
        if salida["filas"] is None:
            f = await self.db.consultar_uno("SELECT COUNT_BIG(*) AS n FROM dbo.Plc_VR")
            salida["filas"] = int((f or {}).get("n") or 0)
        # Primera y última por id (la tabla se llena en orden de fecha): dos búsquedas por la clave.
        f = await self.db.consultar_uno("SELECT TOP 1 fecha_hora FROM dbo.Plc_VR ORDER BY id ASC")
        salida["primera"] = _fecha(f["fecha_hora"]) if f else None
        f = await self.db.consultar_uno("SELECT TOP 1 fecha_hora FROM dbo.Plc_VR ORDER BY id DESC")
        salida["ultima"] = _fecha(f["fecha_hora"]) if f else None
        return salida

    async def mas_antigua(self) -> Optional[Any]:
        """Fecha de la lectura más antigua (la de menor id), o None si la tabla está vacía."""
        f = await self.db.consultar_uno("SELECT TOP 1 fecha_hora FROM dbo.Plc_VR ORDER BY id ASC")
        return f["fecha_hora"] if f else None

    async def purgar_lote(self, hasta: str, lote: int = 5000) -> int:
        """
        Borra, entre las `lote` lecturas más antiguas, las anteriores a `hasta`
        (VR_maquina cae en cascada). Se llama en bucle hasta que devuelve menos
        de `lote`: transacciones cortas y sin recorrer la tabla, porque las
        antiguas son las de menor id.
        """
        return await self.db.ejecutar(
            "DELETE FROM dbo.Plc_VR WHERE id IN (SELECT TOP (%s) id FROM dbo.Plc_VR ORDER BY id ASC) "
            "AND (fecha_hora < %s OR fecha_hora IS NULL)", [int(lote), hasta])

    async def resumen(self) -> dict:
        f = await self.db.consultar_uno(
            "SELECT COUNT(*) AS lecturas, COUNT(DISTINCT maquina) AS maquinas, "
            "COUNT(DISTINCT CONCAT(maquina, '|', variable)) AS variables, "
            "MIN(fecha_hora) AS primera, MAX(fecha_hora) AS ultima FROM dbo.Plc_VR")
        return _limpiar(f or {})

    # ---- VR_maquina ----------------------------------------------------- #
    async def vr_listar(self, id_plc_vr: int) -> List[dict]:
        filas = await self.db.consultar(
            "SELECT id, id_plc_VR, tag_plc, tipo, registro FROM dbo.VR_maquina WHERE id_plc_VR = %s ORDER BY id",
            [id_plc_vr])
        return [_limpiar(f) for f in filas]

    async def vr_obtener(self, id_: int) -> Optional[dict]:
        f = await self.db.consultar_uno(
            "SELECT id, id_plc_VR, tag_plc, tipo, registro FROM dbo.VR_maquina WHERE id = %s", [id_])
        return _limpiar(f) if f else None

    async def vr_crear(self, id_plc_vr: int, tag_plc: Optional[str] = None, tipo: Optional[str] = None,
                       registro: Optional[str] = None) -> dict:
        nuevo = await self.db.insertar(
            "INSERT INTO dbo.VR_maquina (id_plc_VR, tag_plc, tipo, registro) VALUES (%s, %s, %s, %s)",
            [id_plc_vr, tag_plc or None, tipo or None, registro or None])
        return await self.vr_obtener(nuevo)

    async def vr_actualizar(self, id_: int, cambios: Dict[str, Any]) -> Optional[dict]:
        sets, params = [], []
        for k, v in cambios.items():
            if k in self.VR_EDITABLES and v is not None:
                sets.append(f"{k} = %s"); params.append(v)
        if sets:
            params.append(id_)
            await self.db.ejecutar(f"UPDATE dbo.VR_maquina SET {', '.join(sets)} WHERE id = %s", params)
        return await self.vr_obtener(id_)

    async def vr_eliminar(self, id_: int) -> int:
        return await self.db.ejecutar("DELETE FROM dbo.VR_maquina WHERE id = %s", [id_])

    async def vr_buscar(self, tag_plc: str = "", limite: int = 200, pagina: int = 1) -> dict:
        cond, params = ("WHERE v.tag_plc LIKE %s", [f"%{tag_plc}%"]) if tag_plc else ("", [])
        total = (await self.db.consultar_uno(f"SELECT COUNT(*) AS n FROM dbo.VR_maquina v {cond}", params))["n"]
        lim, off = _paginar(limite, pagina)
        filas = await self.db.consultar(
            "SELECT v.id, v.id_plc_VR, v.tag_plc, v.tipo, v.registro, p.maquina, p.variable, p.valor, p.fecha_hora "
            f"FROM dbo.VR_maquina v JOIN dbo.Plc_VR p ON p.id = v.id_plc_VR {cond} "
            "ORDER BY v.id DESC OFFSET %s ROWS FETCH NEXT %s ROWS ONLY", params + [off, lim])
        return {"total": total, "pagina": pagina, "limite": lim, "items": [_limpiar(f) for f in filas]}


# ====================================================================== #
# Análisis del histórico (series reducidas, estados, producción)
# ====================================================================== #
class HistoricoRepo:
    """
    Lo que el servidor de base de datos hace mejor que Python: agrupar por
    intervalos, quedarse con los cambios, sumar incrementos. Todas las
    consultas van por (maquina, variable, fecha_hora), que es el índice
    IX_PlcVR_maquina_variable_fecha. Las cuentas que no son SQL (tramos de
    estado, turnos) están en `app/core/historico_calculo.py`.

    Las fechas entran como texto `YYYY-MM-DD HH:MM:SS.mmm` (hora local).
    """
    # Número de cubo de una fecha: segundos desde el 1-1-2000 entre el
    # intervalo, redondeado hacia abajo. Con ese origen los cubos caen en
    # horas «redondas» (los de 60 s empiezan en el segundo 0 de cada minuto).
    CUBO = ("CAST(FLOOR(DATEDIFF(SECOND, '2000-01-01T00:00:00', p.fecha_hora) / "
            "CAST(%s AS DOUBLE PRECISION)) AS BIGINT)")
    ORIGEN = datetime(2000, 1, 1)
    FILTRO = ("p.maquina = %s AND p.variable = %s AND p.fecha_hora >= %s AND p.fecha_hora <= %s "
              "AND p.valor IS NOT NULL")

    def __init__(self, db: ConexionDb) -> None:
        self.db = db

    async def promedios(self, maquina: str, variable: str, desde: str, hasta: str, intervalo_s: int) -> List[dict]:
        """Un punto por cubo: {cubo, valor (promedio), minimo, maximo, n}."""
        return await self.db.consultar(
            f"SELECT {self.CUBO} AS cubo, AVG(p.valor) AS valor, MIN(p.valor) AS minimo, MAX(p.valor) AS maximo, "
            f"COUNT(*) AS n FROM dbo.Plc_VR p WHERE {self.FILTRO} GROUP BY {self.CUBO} ORDER BY cubo",
            [intervalo_s, maquina, variable, desde, hasta, intervalo_s])

    async def ultimos(self, maquina: str, variable: str, desde: str, hasta: str, intervalo_s: int) -> List[dict]:
        """Un punto por cubo con el ÚLTIMO valor del cubo: {cubo, valor, minimo, maximo, n}."""
        return await self.db.consultar(
            "SELECT x.cubo, x.valor, x.minimo, x.maximo, x.n FROM ("
            f"SELECT {self.CUBO} AS cubo, p.valor, "
            f"ROW_NUMBER() OVER (PARTITION BY {self.CUBO} ORDER BY p.fecha_hora DESC, p.id DESC) AS orden, "
            f"MIN(p.valor) OVER (PARTITION BY {self.CUBO}) AS minimo, "
            f"MAX(p.valor) OVER (PARTITION BY {self.CUBO}) AS maximo, "
            f"COUNT(*) OVER (PARTITION BY {self.CUBO}) AS n "
            f"FROM dbo.Plc_VR p WHERE {self.FILTRO}) x WHERE x.orden = 1 ORDER BY x.cubo",
            [intervalo_s, intervalo_s, intervalo_s, intervalo_s, intervalo_s, maquina, variable, desde, hasta])

    async def eventos(self, maquina: str, variable: str, desde: str, hasta: str, hueco_s: int = 0,
                      limite: int = 20000) -> List[dict]:
        """
        Las filas del rango que cuentan para reconstruir una variable que se
        guarda por cambios: la primera, cada cambio de valor, la que llega
        tras más de `hueco_s` segundos sin filas y la última. Cada una trae
        el valor y la fecha de la fila anterior (`previo`, `previa`).
        """
        hueco = "OR DATEDIFF(SECOND, x.previa, x.fecha_hora) > %s " if hueco_s else ""
        params: List[Any] = [int(limite), maquina, variable, desde, hasta]
        if hueco_s:
            params.append(int(hueco_s))
        return await self.db.consultar(
            "SELECT TOP (%s) x.fecha_hora, x.valor, x.previo, x.previa FROM ("
            "SELECT p.fecha_hora, p.valor, "
            "LAG(p.valor) OVER (ORDER BY p.fecha_hora, p.id) AS previo, "
            "LAG(p.fecha_hora) OVER (ORDER BY p.fecha_hora, p.id) AS previa, "
            "LEAD(p.id) OVER (ORDER BY p.fecha_hora, p.id) AS siguiente "
            f"FROM dbo.Plc_VR p WHERE {self.FILTRO}) x "
            f"WHERE x.previo IS NULL OR x.previo <> x.valor OR x.siguiente IS NULL {hueco}"
            "ORDER BY x.fecha_hora", params)

    async def anterior(self, maquina: str, variable: str, desde: str) -> Optional[dict]:
        """La última lectura ANTES de `desde`: el valor vigente al empezar el rango."""
        return await self.db.consultar_uno(
            "SELECT TOP 1 p.fecha_hora, p.valor FROM dbo.Plc_VR p WHERE p.maquina = %s AND p.variable = %s "
            "AND p.fecha_hora < %s AND p.valor IS NOT NULL ORDER BY p.fecha_hora DESC, p.id DESC",
            [maquina, variable, desde])

    async def estadistica(self, maquina: str, variable: str, desde: str, hasta: str) -> dict:
        """{n, promedio, minimo, maximo} de una variable en el rango (None si no hay filas)."""
        f = await self.db.consultar_uno(
            "SELECT COUNT_BIG(*) AS n, AVG(p.valor) AS promedio, MIN(p.valor) AS minimo, MAX(p.valor) AS maximo "
            f"FROM dbo.Plc_VR p WHERE {self.FILTRO}", [maquina, variable, desde, hasta])
        return f or {"n": 0, "promedio": None, "minimo": None, "maximo": None}

    async def estadistica_en_tramos(self, maquina: str, variable: str,
                                    tramos: Sequence[Tuple[str, str]], por_consulta: int = 400) -> dict:
        """
        {n, promedio, minimo, maximo} de la variable SOLO dentro de los
        tramos [a, b) indicados (p. ej. los ratos EN MARCHA). Los tramos se
        pasan como una tabla de valores y se unen por fecha.
        """
        n, suma, minimo, maximo = 0, 0.0, None, None
        for i in range(0, len(tramos), por_consulta):
            trozo = tramos[i:i + por_consulta]
            valores = ", ".join(["(CAST(%s AS DATETIME2(3)), CAST(%s AS DATETIME2(3)))"] * len(trozo))
            params: List[Any] = [x for par in trozo for x in par] + [maquina, variable]
            f = await self.db.consultar_uno(
                "SELECT COUNT_BIG(*) AS n, SUM(p.valor) AS suma, MIN(p.valor) AS minimo, MAX(p.valor) AS maximo "
                f"FROM dbo.Plc_VR p JOIN (VALUES {valores}) AS r(a, b) "
                "ON p.fecha_hora >= r.a AND p.fecha_hora < r.b "
                "WHERE p.maquina = %s AND p.variable = %s AND p.valor IS NOT NULL", params)
            if not f or not f.get("n"):
                continue
            n += int(f["n"])
            suma += float(f["suma"] or 0.0)
            minimo = f["minimo"] if minimo is None else min(minimo, f["minimo"])
            maximo = f["maximo"] if maximo is None else max(maximo, f["maximo"])
        return {"n": n, "promedio": (suma / n) if n else None, "minimo": minimo, "maximo": maximo}

    async def lecturas(self, maquina: str, desde: str, hasta: str, variables: Sequence[str] = ()) -> int:
        """
        Cuántas lecturas tiene la máquina en el rango. Con `variables` (las
        del modelo) la cuenta va por el índice, variable a variable; sin
        ellas hay que recorrer todo lo guardado de esa máquina.
        """
        cond, params = "", [maquina]
        if variables:
            cond = f"AND p.variable IN ({', '.join(['%s'] * len(variables))}) "
            params += list(variables)
        f = await self.db.consultar_uno(
            f"SELECT COUNT_BIG(*) AS n FROM dbo.Plc_VR p WHERE p.maquina = %s {cond}AND p.fecha_hora >= %s "
            "AND p.fecha_hora <= %s", params + [desde, hasta])
        return int((f or {}).get("n") or 0)

    async def incrementos_por_dia(self, maquina: str, variables: Sequence[str], desde: str, hasta: str,
                                  desde_con_margen: str) -> List[dict]:
        """
        Producción de unos CONTADORES que se reinician (los de turno): por día
        y variable, la suma de lo que sube cada contador entre una lectura y
        la siguiente. Si baja a menos de la mitad es un reinicio y lo que
        marca tras él es lo producido desde entonces; una bajada menor (un
        ajuste) no suma nada. `desde_con_margen` es un poco anterior a `desde`
        para que la primera lectura del rango tenga con qué compararse.

        Un incremento pertenece al instante en que TERMINA: cuentan los que
        acaban en (desde, hasta]. Así dos rangos seguidos (dos turnos, dos
        días) no se pisan ni se dejan nada, y lo que sube entre las 23:59 y
        las 00:00 es del día que acaba. La primera lectura de todas no tiene
        con qué compararse y no cuenta (de ella no se sabe cuánto subió).
        [{dia, variable, incremento, n}]
        """
        if not variables:
            return []
        marcas = ", ".join(["%s"] * len(variables))
        return await self.db.consultar(
            "SELECT CAST(DATEADD(SECOND, -1, x.fecha_hora) AS DATE) AS dia, x.variable, "
            "SUM(CASE WHEN x.previo IS NULL THEN 0 WHEN x.valor >= x.previo THEN x.valor - x.previo "
            "WHEN x.valor <= x.previo * 0.5 THEN x.valor ELSE 0 END) AS incremento, COUNT(*) AS n FROM ("
            "SELECT p.fecha_hora, p.variable, p.valor, "
            "LAG(p.valor) OVER (PARTITION BY p.variable ORDER BY p.fecha_hora, p.id) AS previo "
            f"FROM dbo.Plc_VR p WHERE p.maquina = %s AND p.variable IN ({marcas}) AND p.fecha_hora >= %s "
            "AND p.fecha_hora <= %s AND p.valor IS NOT NULL) x "
            "WHERE x.fecha_hora > %s AND x.previo IS NOT NULL "
            "GROUP BY CAST(DATEADD(SECOND, -1, x.fecha_hora) AS DATE), x.variable "
            "ORDER BY dia, x.variable",
            [maquina, *variables, desde_con_margen, hasta, desde])


# ====================================================================== #
# Catálogo de planta: Maquinas y Variables_maquina
# ====================================================================== #
class MaquinasRepo:
    """
    Catálogo de máquinas (con su orden de planta) y de variables por máquina.
    Lo alimenta el modelo de planta (POST /planta/sincronizar-bd) y lo
    consumen las consultas/Excel para ordenar y rotular `Plc_VR.maquina` /
    `Plc_VR.variable`. También tiene CRUD propio (/maquinas).
    """
    COLUMNAS = ("id", "codigo", "nombre", "familia", "linea", "orden", "plc_origen", "plc_host",
                "maquina_fuente", "estado", "observacion", "actualizado")
    EDITABLES = ("codigo", "nombre", "familia", "linea", "orden", "plc_origen", "plc_host", "maquina_fuente",
                 "estado", "observacion")
    VAR_COLUMNAS = ("id", "codigo_maquina", "variable", "nombre", "grupo", "orden", "unidad", "tag_plc", "plc",
                    "tipo", "factor", "activo")
    VAR_EDITABLES = ("variable", "nombre", "grupo", "orden", "unidad", "tag_plc", "plc", "tipo", "factor", "activo")

    def __init__(self, db: ConexionDb) -> None:
        self.db = db

    # ---- máquinas ----------------------------------------------------- #
    async def listar(self, linea: str = "", familia: str = "", estado: str = "") -> List[dict]:
        cond, params = ["1=1"], []
        if linea:
            cond.append("m.linea = %s"); params.append(linea)
        if familia:
            cond.append("m.familia = %s"); params.append(familia)
        if estado:
            cond.append("m.estado = %s"); params.append(estado)
        filas = await self.db.consultar(
            f"SELECT {', '.join('m.' + c for c in self.COLUMNAS)}, "
            "(SELECT COUNT(*) FROM dbo.Variables_maquina v WHERE v.codigo_maquina = m.codigo) AS variables, "
            "(SELECT COUNT(*) FROM dbo.Plc_VR p WHERE p.maquina = m.codigo) AS lecturas "
            f"FROM dbo.Maquinas m WHERE {' AND '.join(cond)} ORDER BY m.linea, m.orden, m.codigo", params)
        return [_limpiar(f) for f in filas]

    async def obtener(self, codigo: str) -> Optional[dict]:
        f = await self.db.consultar_uno(
            f"SELECT {', '.join(self.COLUMNAS)} FROM dbo.Maquinas WHERE codigo = %s", [codigo])
        if not f:
            return None
        salida = _limpiar(f)
        salida["variables"] = await self.variables(codigo)
        return salida

    async def crear(self, **campos) -> dict:
        datos = {k: campos.get(k) for k in self.EDITABLES}
        if not datos.get("codigo"):
            raise ValueError("Falta el código de la máquina.")
        cols = [k for k, v in datos.items() if v is not None]
        await self.db.ejecutar(
            f"INSERT INTO dbo.Maquinas ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
            [datos[k] for k in cols])
        return await self.obtener(datos["codigo"])

    async def actualizar(self, codigo: str, cambios: Dict[str, Any]) -> Optional[dict]:
        sets, params = [], []
        for k, v in cambios.items():
            if k in self.EDITABLES and k != "codigo" and v is not None:
                sets.append(f"{k} = %s"); params.append(v)
        if sets:
            sets.append("actualizado = SYSDATETIME()")
            params.append(codigo)
            await self.db.ejecutar(f"UPDATE dbo.Maquinas SET {', '.join(sets)} WHERE codigo = %s", params)
        return await self.obtener(codigo)

    async def eliminar(self, codigo: str) -> int:
        await self.db.ejecutar("DELETE FROM dbo.Variables_maquina WHERE codigo_maquina = %s", [codigo])
        return await self.db.ejecutar("DELETE FROM dbo.Maquinas WHERE codigo = %s", [codigo])

    # ---- variables ----------------------------------------------------- #
    async def variables(self, codigo: str = "") -> List[dict]:
        cond, params = ("WHERE codigo_maquina = %s", [codigo]) if codigo else ("", [])
        filas = await self.db.consultar(
            f"SELECT {', '.join(self.VAR_COLUMNAS)} FROM dbo.Variables_maquina {cond} "
            "ORDER BY codigo_maquina, orden, variable", params)
        return [_limpiar(f) for f in filas]

    async def variable_crear(self, codigo_maquina: str, **campos) -> dict:
        datos = {k: campos.get(k) for k in self.VAR_EDITABLES}
        if not datos.get("variable"):
            raise ValueError("Falta el nombre de la variable.")
        cols = ["codigo_maquina"] + [k for k, v in datos.items() if v is not None]
        vals = [codigo_maquina] + [datos[k] for k in cols[1:]]
        nuevo = await self.db.insertar(
            f"INSERT INTO dbo.Variables_maquina ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})", vals)
        return await self.variable_obtener(nuevo)

    async def variable_obtener(self, id_: int) -> Optional[dict]:
        f = await self.db.consultar_uno(
            f"SELECT {', '.join(self.VAR_COLUMNAS)} FROM dbo.Variables_maquina WHERE id = %s", [id_])
        return _limpiar(f) if f else None

    async def variable_actualizar(self, id_: int, cambios: Dict[str, Any]) -> Optional[dict]:
        sets, params = [], []
        for k, v in cambios.items():
            if k in self.VAR_EDITABLES and v is not None:
                sets.append(f"{k} = %s"); params.append(v)
        if sets:
            params.append(id_)
            await self.db.ejecutar(f"UPDATE dbo.Variables_maquina SET {', '.join(sets)} WHERE id = %s", params)
        return await self.variable_obtener(id_)

    async def variable_eliminar(self, id_: int) -> int:
        return await self.db.ejecutar("DELETE FROM dbo.Variables_maquina WHERE id = %s", [id_])

    # ---- sincronización desde el modelo de planta ---------------------- #
    async def sincronizar(self, maquinas: Sequence[dict], variables: Sequence[dict]) -> dict:
        """
        Upsert por `codigo` (máquinas) y por (`codigo_maquina`, `variable`)
        (variables), en UNA transacción. No borra máquinas que ya no estén en
        el modelo (podrían tener histórico): las marca `estado = 'retirada'`.
        Las variables que desaparezcan del modelo se desactivan (`activo = 0`).
        """
        def _lote(cur):
            n_m = n_v = 0
            codigos = [m["codigo"] for m in maquinas]
            for m in maquinas:
                cur.execute(
                    "UPDATE dbo.Maquinas SET nombre=%s, familia=%s, linea=%s, orden=%s, plc_origen=%s, plc_host=%s, "
                    "maquina_fuente=%s, estado=%s, observacion=%s, actualizado=SYSDATETIME() WHERE codigo=%s; "
                    "IF @@ROWCOUNT = 0 INSERT INTO dbo.Maquinas (codigo, nombre, familia, linea, orden, plc_origen, plc_host, "
                    "maquina_fuente, estado, observacion) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (m["nombre"], m["familia"], m["linea"], m["orden"], m["plc_origen"], m["plc_host"],
                     m["maquina_fuente"], m["estado"], m["observacion"], m["codigo"],
                     m["codigo"], m["nombre"], m["familia"], m["linea"], m["orden"], m["plc_origen"], m["plc_host"],
                     m["maquina_fuente"], m["estado"], m["observacion"]))
                n_m += 1
            if codigos:
                marcas = ", ".join(["%s"] * len(codigos))
                cur.execute(f"UPDATE dbo.Maquinas SET estado = N'retirada' WHERE codigo NOT IN ({marcas}) "
                            "AND estado <> N'retirada'", tuple(codigos))
            vistas = set()
            for v in variables:
                vistas.add((v["codigo_maquina"], v["variable"]))
                cur.execute(
                    "UPDATE dbo.Variables_maquina SET nombre=%s, grupo=%s, orden=%s, unidad=%s, tag_plc=%s, plc=%s, "
                    "tipo=%s, factor=%s, activo=1 WHERE codigo_maquina=%s AND variable=%s; "
                    "IF @@ROWCOUNT = 0 INSERT INTO dbo.Variables_maquina (codigo_maquina, variable, nombre, grupo, orden, "
                    "unidad, tag_plc, plc, tipo, factor, activo) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1)",
                    (v["nombre"], v["grupo"], v["orden"], v["unidad"], v["tag_plc"], v["plc"], v["tipo"], v["factor"],
                     v["codigo_maquina"], v["variable"],
                     v["codigo_maquina"], v["variable"], v["nombre"], v["grupo"], v["orden"], v["unidad"], v["tag_plc"],
                     v["plc"], v["tipo"], v["factor"]))
                n_v += 1
            # Desactivar las que ya no están en el modelo (por máquina presente en el modelo)
            for codigo in codigos:
                nombres = [var for (cm, var) in vistas if cm == codigo]
                if nombres:
                    marcas = ", ".join(["%s"] * len(nombres))
                    cur.execute(f"UPDATE dbo.Variables_maquina SET activo = 0 WHERE codigo_maquina = %s "
                                f"AND variable NOT IN ({marcas}) AND activo = 1", (codigo, *nombres))
                else:
                    cur.execute("UPDATE dbo.Variables_maquina SET activo = 0 WHERE codigo_maquina = %s AND activo = 1",
                                (codigo,))
            return {"maquinas": n_m, "variables": n_v}
        return await self.db.transaccion(_lote)
