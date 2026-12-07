# -*- coding: utf-8 -*-
"""
Capa de base de datos, historizador, grabador y Excel, SIN servidor de base:

  * Los repositorios se ejecutan contra una BD "grabadora" que captura el SQL
    y lo parsea como PostgreSQL (sqlglot): detecta sintaxis rota aunque no
    haya servidor. La ejecución de verdad está en tests/test_postgres.py.
  * El historizador se alimenta con mensajes del flujo WS y se comprueba qué
    filas intenta insertar y cómo se comporta con la BD caída.
  * El grabador y el constructor de Excel generan un .xlsx real y se abre
    con openpyxl para verificar hojas y contenido.
"""
from __future__ import annotations

import asyncio
import re
from io import BytesIO
from pathlib import Path

import pytest
from openpyxl import load_workbook

from app.core.historizador import Historizador
from app.db.conexion import ErrorBd
from app.db.repositorios import (
    MaquinasRepo,
    PlcVrRepo,
    TurnosRepo,
    UsuariosRepo,
    hash_contrasena,
    verificar_contrasena,
)
from app.drivers.plc_driver import TagInfo, agrupar_por_intervalo
from app.export.excel import construir_excel


# ====================================================================== #
# BD grabadora
# ====================================================================== #
class DbGrabadora:
    """Captura cada sentencia y devuelve filas de mentira con las columnas pedidas."""

    def __init__(self) -> None:
        self.sql: list = []
        self.estado = "conectada"
        self.config = object()

    def _anota(self, sql, params):
        self.sql.append((sql, params))
        n = sql.count("%s") + len(re.findall(r"%\(\w+\)s", sql))
        assert n == len(params), f"placeholders={n} params={len(params)} en: {sql[:80]}"

    async def consultar(self, sql, params=()):
        self._anota(sql, params)
        if "COUNT(*) AS n" in sql:
            return [{"n": 3}]
        return [{"id": 1, "nombre": "x", "correo": "x@x", "rol": "admin", "fecha_creacion": None,
                 "ultimo_acceso": None, "estado": 1, "id_usuario": 1, "turno": "M", "inicio": None, "fin": None,
                 "maquina": "m", "variable": "v", "valor": 1.0, "unidad": "u", "fecha_hora": None,
                 "id_turnos": 1, "tag_plc": "t", "tipo": "REAL", "registro": "r", "id_plc_VR": 1,
                 "contrasena": hash_contrasena("clave"), "usuario": "x", "lecturas": 0}]

    async def consultar_uno(self, sql, params=()):
        filas = await self.consultar(sql, params)
        return filas[0] if filas else None

    async def ejecutar(self, sql, params=()):
        self._anota(sql, params)
        return 1

    async def insertar(self, sql, params=()):
        self._anota(sql + " RETURNING id", params)
        return 7

    async def transaccion(self, fn):
        class Cur:
            rowcount = 0          # «el UPDATE no encontró la fila»: así el upsert pasa también por su INSERT

            def __init__(s):
                s.ejecutadas = []

            def execute(s, sql, params=()):
                s.ejecutadas.append((sql, params))
                assert sql.count("%s") == len(params)

            def fetchone(s):
                return {"id": 99}
        cur = Cur()
        salida = fn(cur)
        self.sql += cur.ejecutadas
        return salida

    def publico(self):
        return {"estado": self.estado}


def _parsea_sql(sql: str) -> None:
    sqlglot = pytest.importorskip("sqlglot")
    sql = re.sub(r"%\(\w+\)s|%s", "0", sql)
    assert not re.search(r"\bdbo\.|\bTOP\b|SCOPE_IDENTITY|SYSDATETIME|@@|\bN'", sql), f"queda T-SQL en: {sql[:90]}"
    sqlglot.parse_one(sql, read="postgres")   # lanza si no entiende


@pytest.mark.asyncio
async def test_sql_de_los_repositorios_es_postgresql_valido():
    db = DbGrabadora()
    u, t, p = UsuariosRepo(db), TurnosRepo(db), PlcVrRepo(db)
    await u.listar(rol="admin", estado=True, buscar="an", limite=10, pagina=2)
    await u.obtener(1); await u.crear("Ana", "a@a", "clave"); await u.actualizar(1, {"nombre": "B", "contrasena": "x"})
    await u.eliminar(1); await u.verificar("a@a", "clave")
    await t.listar(id_usuario=1, estado="abierto", desde="2026-01-01", hasta="2026-12-31")
    await t.obtener(1); await t.abierto_de(1); await t.abierto_de(None); await t.crear(1, "Mañana"); await t.crear()
    await t.actualizar(1, {"fin": "2026-01-01"})
    await t.cerrar(1); await t.eliminar(1)
    await p.listar(maquina="m", variable="v", id_turnos=1, id_usuario=1, desde="2026-01-01", hasta="2026-12-31",
                   estado="ok", orden="asc")
    await p.serie(maquina="m"); await p.ultimos("m"); await p.ultimos(); await p.maquinas(); await p.variables("m")
    await p.obtener(1); await p.crear(1, 1, "m", "v", 1.0, "u", vr_maquina={"tag_plc": "t", "tipo": "REAL", "registro": "r"})
    await p.crear(maquina="m", variable="v", valor=2.0); await u.crear(); await u.crear("Sin clave")
    await p.actualizar(1, {"valor": 2.0}); await p.eliminar(1); await p.purgar("2026-01-01", "m"); await p.resumen()
    await p.vr_listar(1); await p.vr_obtener(1); await p.vr_crear(1, "t"); await p.vr_actualizar(1, {"tipo": "BOOL"})
    await p.vr_eliminar(1); await p.vr_buscar("t")
    await p.insertar_lote([{"id_usuario": 1, "id_turnos": 1, "maquina": "m", "variable": "v", "valor": 1.0,
                            "unidad": "u", "fecha_hora": "2026-01-01 00:00:00.000", "estado": "ok",
                            "tag_plc": "t", "tipo": "REAL", "registro": "r"}])
    # Catálogo de planta
    mq = MaquinasRepo(db)
    await mq.listar("1", "Rompedoras", "activa"); await mq.obtener("R1A")
    await mq.crear(codigo="R1A", nombre="Rompedora 1A", familia="Rompedoras", linea="1", orden=1)
    await mq.actualizar("R1A", {"nombre": "R1A bis", "orden": 2}); await mq.variables("R1A"); await mq.variables()
    await mq.variable_crear("R1A", variable="vel_maquina", nombre="Vel. máquina", unidad="m/min", tag_plc="DB100.STATIC_17")
    await mq.variable_obtener(1); await mq.variable_actualizar(1, {"unidad": "m/min", "activo": True})
    await mq.variable_eliminar(1); await mq.eliminar("R1A")
    await mq.sincronizar(
        [{"codigo": "R1A", "nombre": "Rompedora 1A", "familia": "Rompedoras", "linea": "1", "orden": 1,
          "plc_origen": "R1A-PLC", "plc_host": "172.16.50.10", "maquina_fuente": "", "estado": "activa", "observacion": ""}],
        [{"codigo_maquina": "R1A", "variable": "vel_maquina", "nombre": "Vel.", "grupo": "D07", "orden": 1,
          "unidad": "m/min", "tag_plc": "x", "plc": "R1A-PLC", "tipo": "REAL", "factor": 1.0, "activo": 1}])
    assert len(db.sql) > 50
    for sql, _ in db.sql:
        _parsea_sql(sql)


def test_hash_contrasena():
    h = hash_contrasena("secreto")
    assert h.startswith("pbkdf2_sha256$") and "secreto" not in h
    assert verificar_contrasena("secreto", h) and not verificar_contrasena("otra", h)


# ====================================================================== #
# Intervalos
# ====================================================================== #
def test_agrupar_por_intervalo():
    tags = [TagInfo("a", "DB1.a", "n1", "REAL"), TagInfo("b", "DB1.b", "n2", "REAL"), TagInfo("c", "DB1.c", "n3", "BOOL")]
    g = agrupar_por_intervalo(tags, {"n1": 4000, "DB1.b": 250, "*": 1000}, por_defecto=500, minimo=50)
    assert {ms: [t.name for t in l] for ms, l in g.items()} == {4000: ["a"], 250: ["b"], 1000: ["c"]}
    g = agrupar_por_intervalo(tags, {"n1": 10, "n2": "x"}, por_defecto=500)
    assert sorted(g) == [50, 500] and len(g[500]) == 2


# ====================================================================== #
# Historizador
# ====================================================================== #
class RepoFalso:
    def __init__(self):
        self.lotes = []
        self.fallar = False

    async def insertar_lote(self, filas):
        if self.fallar:
            raise ErrorBd("BD caída")
        self.lotes.append(list(filas))
        return len(filas)


class ManagerFalso:
    def __init__(self):
        self.obs = []

    def registrar_observador(self, cb):
        self.obs.append(cb)

    def quitar_observador(self, cb):
        self.obs.remove(cb)

    def emitir(self, msg):
        for cb in self.obs:
            cb(msg)


class TurnosFalso:
    async def obtener(self, id_):
        return {"id": id_} if id_ == 5 else None

    async def abierto_de(self, id_usuario):
        return None

    async def crear(self, id_usuario, turno):
        self.creado = (id_usuario, turno)
        return {"id": 42, "turno": turno}

    async def cerrar(self, id_):
        self.cerrado = id_


class UsuariosFalso:
    async def obtener(self, id_):
        return {"id": id_} if id_ == 1 else None


@pytest.mark.asyncio
async def test_historizador_cambios_y_lotes(tmp_path: Path):
    manager, repo = ManagerFalso(), RepoFalso()
    h = Historizador(tmp_path, manager, repo, TurnosFalso(), UsuariosFalso())
    h.lote_s = 0.3
    await h.start()
    h.fijar_tags([{"plc_id": "192.168.0.1", "tag": "DB1.temperatura", "unidad": "°C"},
                  {"plc_id": "192.168.0.1", "tag": "DB1.marcha", "maquina": "Linea 1"}])
    with pytest.raises(KeyError):
        await h.iniciar(id_usuario=9)
    estado = await h.iniciar(id_usuario=1, turno="Mañana")
    assert estado["activo"] and estado["id_turnos"] == 42      # turno abierto automáticamente

    def msg(tag, value, tipo="Float"):
        return {"timestamp": "2026-11-02T17:00:00+00:00", "plc": "192.168.0.1", "tag": tag, "value": value,
                "type": tipo, "source_ts": "2026-11-02T17:00:00.250+00:00"}
    manager.emitir(msg("DB1.temperatura", 21.5))
    manager.emitir(msg("DB1.marcha", True, "Boolean"))
    manager.emitir(msg("DB1.otro", 1))                 # no configurado: se ignora
    manager.emitir(msg("DB1.marcha", True, "Boolean"))  # mismo valor: no se repite
    manager.emitir(msg("DB1.temperatura", "texto"))     # no numérico: se cuenta
    manager.emitir({"type": "status", "plc": "192.168.0.1"})
    await asyncio.sleep(0.6)
    assert len(repo.lotes) == 1 and len(repo.lotes[0]) == 2
    fila = repo.lotes[0][0]
    assert fila["maquina"] == "192.168.0.1" and fila["variable"] == "temperatura" and fila["unidad"] == "°C"
    assert fila["valor"] == 21.5 and fila["tag_plc"] == "DB1.temperatura" and fila["tipo"] == "Float"
    assert fila["registro"] == "192.168.0.1" and fila["id_usuario"] == 1 and fila["id_turnos"] == 42
    assert re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}$", fila["fecha_hora"])
    assert repo.lotes[0][1]["valor"] == 1.0 and repo.lotes[0][1]["maquina"] == "Linea 1"
    e = h.estado()
    assert e["insertadas"] == 2 and e["no_numericas"] == 1 and e["repetidas"] == 1 and e["cola"] == 0

    # BD caída: se acumula y no se pierde; al volver, se vuelca.
    repo.fallar = True
    manager.emitir(msg("DB1.temperatura", 22.0))
    await asyncio.sleep(0.6)
    assert h.estado()["cola"] == 1 and "BD caída" in h.estado()["ultimo_error"]
    repo.fallar = False
    await asyncio.sleep(2.6)
    assert h.estado()["cola"] == 0 and h.estado()["insertadas"] == 3

    # Persistencia de la configuración.
    h2 = Historizador(tmp_path, ManagerFalso(), RepoFalso(), TurnosFalso(), UsuariosFalso())
    assert h2.activo and h2.id_turnos == 42 and len(h2.tags) == 2

    await h.detener(cerrar_turno=True)
    assert not h.activo
    await h.stop()


@pytest.mark.asyncio
async def test_historizador_muestreo(tmp_path: Path):
    manager, repo = ManagerFalso(), RepoFalso()
    h = Historizador(tmp_path, manager, repo, TurnosFalso(), UsuariosFalso())
    h.lote_s = 0.3
    await h.start()
    h.fijar_tags([{"plc_id": "p", "tag": "DB1.x"}])
    await h.iniciar(id_usuario=1, id_turnos=5, modo="muestreo", intervalo_ms=100)
    manager.emitir({"plc": "p", "tag": "DB1.x", "value": 3, "type": "Int16", "timestamp": "2026-11-02T17:00:00+00:00"})
    await asyncio.sleep(0.75)
    await h.stop()
    total = sum(len(l) for l in repo.lotes)
    assert 4 <= total <= 9, total      # ~7 muestras en 0.75 s a 100 ms, aunque el valor no cambie


# ====================================================================== #
# Excel
# ====================================================================== #
def _registros():
    out = []
    for i in range(10):
        ts = f"2026-11-02 08:00:{i:02d}.000"
        out.append({"fecha_hora": ts, "maquina": "Linea 1", "variable": "temperatura", "valor": 20 + i,
                    "unidad": "°C", "tag_plc": "DB1.temperatura", "tipo": "REAL", "registro": "192.168.0.1",
                    "estado": "ok", "id_turnos": 1, "id_usuario": 1, "id": i})
        out.append({"fecha_hora": ts, "maquina": "Linea 1", "variable": "presion", "valor": 1 + i / 10,
                    "unidad": "bar", "tag_plc": "DB1.presion", "tipo": "REAL", "registro": "192.168.0.1",
                    "estado": "ok", "id_turnos": 1, "id_usuario": 1, "id": 100 + i})
    return out


def test_excel_presentable():
    datos = construir_excel(_registros(), titulo="Prueba", meta={"Máquina": "Linea 1", "Vacío": None})
    wb = load_workbook(BytesIO(datos))
    assert wb.sheetnames == ["Información", "Datos", "Registros", "Estadísticas", "Tendencia"]
    ws = wb["Datos"]
    assert ws["A1"].value == "Fecha y hora" and ws["B1"].value == "Linea 1 · temperatura (°C)"
    assert ws["C1"].value == "Linea 1 · presion (bar)"
    assert ws.max_row == 11 and ws["B11"].value == 29 and ws.freeze_panes == "B2"
    assert ws["B1"].fill.fgColor.rgb.endswith("1F3864") and ws["B1"].font.bold
    est = wb["Estadísticas"]
    assert est["A2"].value == "Linea 1 · temperatura (°C)" and est["B2"].value == 10
    assert est["C2"].value == 20 and est["D2"].value == 29 and abs(est["E2"].value - 24.5) < 1e-9
    assert wb["Registros"].max_row == 21 and wb["Registros"].auto_filter.ref.startswith("A1:L")
    info = wb["Información"]
    assert info["A1"].value == "Prueba" and any(c.value == "Máquina" for c in info["A"])
    assert len(wb["Tendencia"]._charts) == 1


def test_excel_vacio_no_rompe():
    wb = load_workbook(BytesIO(construir_excel([], titulo="Nada")))
    assert "Tendencia" not in wb.sheetnames and wb["Datos"].max_row >= 1


@pytest.mark.asyncio
async def test_historizador_sin_usuario_ni_turno(tmp_path: Path):
    """Las columnas admiten NULL: se puede grabar sin usuario ni turno."""
    manager, repo, turnos = ManagerFalso(), RepoFalso(), TurnosFalso()
    h = Historizador(tmp_path, manager, repo, turnos, UsuariosFalso())
    h.lote_s = 0.2
    await h.start()
    h.fijar_tags([{"plc_id": "192.168.0.1", "tag": "DB1.temperatura"}])
    estado = await h.iniciar()                        # sin nada
    assert estado["id_usuario"] is None and estado["id_turnos"] is None
    assert not hasattr(turnos, "creado")              # no se abre turno si no se pide
    manager.emitir({"plc": "192.168.0.1", "tag": "DB1.temperatura", "value": 21.5, "type": "Float"})
    await asyncio.sleep(0.5)
    assert repo.lotes and repo.lotes[0][0]["id_usuario"] is None and repo.lotes[0][0]["id_turnos"] is None
    await h.detener()
    # Con nombre de turno pero sin usuario: se abre un turno con id_usuario NULL.
    estado = await h.iniciar(turno="Noche")
    assert estado["id_turnos"] == 42 and turnos.creado == (None, "Noche")
    await h.stop()
