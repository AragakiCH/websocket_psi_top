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
