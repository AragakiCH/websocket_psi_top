# -*- coding: utf-8 -*-
"""
v1.7.0 · la base de datos es PostgreSQL.

Todo aquí se EJECUTA en un PostgreSQL de verdad (tests/bd_pg.py; sin él, se
salta): la conexión (esquema automático, zona horaria, caídas), los
endpoints CRUD que usa la app y el migrador que trae los datos de SQL Server.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from app.db import migrar_sqlserver as mig
from app.db.conexion import ConexionDb, ConfigDb, ErrorBd, _params, _version_corta, _zona_de_sesion
from app.db.repositorios import PlcVrRepo, hash_contrasena
from tests.bd_pg import BdPg, exigir


# ====================================================================== #
# Conexión
# ====================================================================== #
def test_ayudas_de_la_conexion(monkeypatch):
    assert _params(()) is None and _params([]) is None and _params([1, "a"]) == (1, "a") and _params({"a": 1}) == {"a": 1}
    assert _version_corta("PostgreSQL 16.4 (Debian 16.4-1) on x86_64-pc-linux-gnu, compiled by gcc") == "PostgreSQL 16.4 (Debian 16.4-1)"
    monkeypatch.setenv("TZ", "America/Lima")
    assert _zona_de_sesion() == "SET TIME ZONE 'America/Lima'"
    # Sin un nombre de zona fiable se usa el desfase del reloj local (nunca texto sin validar dentro del SQL).
    for raro in ("", "Lima'; DROP TABLE usuarios; --", "<-05>5"):
        monkeypatch.setenv("TZ", raro)
        assert _zona_de_sesion().startswith("SET TIME ZONE INTERVAL '") and "DROP" not in _zona_de_sesion()
    assert ConfigDb(host="x").port == 5432 and ConfigDb(host="x").usuario == "psi_top"
    assert ConfigDb(host="x", password="secreta").publico()["password"] == "********"


@pytest.mark.asyncio
async def test_conexion_crea_el_esquema_y_usa_hora_local():
    bd = BdPg()
    # Base recién creada: al conectar, el backend deja hechas las seis tablas y sus índices.
    tablas = {t for (t,) in bd.filas("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
    assert tablas == {"usuarios", "turnos", "plc_vr", "vr_maquina", "maquinas", "variables_maquina"}
    indices = {i for (i,) in bd.filas("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")}
    assert {"ix_plcvr_maquina_variable_fecha", "ix_vrmaquina_plcvr", "ux_usuarios_correo", "ux_maquinas_codigo"} <= indices
    # Volver a conectar no rompe ni duplica nada (el esquema es idempotente), y los datos siguen ahí.
    bd.cargar([("M", "v", 1.0, datetime(2026, 12, 1))])
    bd.estado = "desconectada"
    bd._conectar_pool()
    assert bd.estado == "conectada" and bd.contar() == 1 and bd.version_servidor.startswith("PostgreSQL ")
    # LOCALTIMESTAMP (los valores por defecto de las fechas) es la hora LOCAL del backend, sin zona.
    f = await bd.consultar_uno("SELECT LOCALTIMESTAMP AS ahora")
    assert f["ahora"].tzinfo is None and abs((f["ahora"] - datetime.now()).total_seconds()) < 5
    r = await bd.probar(bd.config)
    assert r["ok"] and r["base"] == bd.nombre and "plc_vr" in r["tablas"] and r["version"].startswith("PostgreSQL")
    mala = await bd.probar(ConfigDb(host=bd.config.host, port=bd.config.port, database="no_existe", usuario="postgres",
                                    login_timeout=3))
    assert mala["ok"] is False and "no_existe" in mala["error"]
    p = bd.publico()
    assert p["estado"] == "conectada" and p["conexion"]["port"] == bd.config.port and set(p["pool"]) == {"libres", "en_uso"}
    # Un % literal en una sentencia sin parámetros no se toma por marcador.
    assert (await bd.consultar_uno("SELECT 10 % 3 AS resto, 'a%sb' AS texto", [])) == {"resto": 1, "texto": "a%sb"}
    # Y con parámetros, el % literal se dobla (igual que con el driver anterior).
    assert (await bd.consultar_uno("SELECT 10 %% %s AS resto", [4]))["resto"] == 2


@pytest.mark.asyncio
async def test_consulta_lenta_no_es_una_caida_y_una_caida_se_detecta():
    bd = BdPg()
    bd._cerrar_pool()
    bd.config.query_timeout = 1
    bd._conectar_pool()
    import psycopg2
    with pytest.raises(psycopg2.Error):                       # statement_timeout: se cancela la consulta…
        await bd.consultar("SELECT pg_sleep(3)")
    assert bd.estado == "conectada"                           # …pero la conexión sigue viva
    assert (await bd.consultar_uno("SELECT 1 AS uno"))["uno"] == 1
    # El servidor corta las sesiones (reinicio del contenedor de PostgreSQL): la siguiente consulta lo nota.
    bd.filas("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() "
             "AND pid <> pg_backend_pid()")
    with pytest.raises(ErrorBd):
        await bd.consultar("SELECT 1")
    assert bd.estado == "reconectando" and bd.ultimo_error
    with pytest.raises(ErrorBd):                              # mientras tanto se contesta «no conectada», sin colgarse
        await bd.consultar("SELECT 1")
    bd._cerrar_pool()
    bd._conectar_pool()                                       # lo que hace el supervisor
    assert bd.estado == "conectada" and (await bd.consultar_uno("SELECT 2 AS dos"))["dos"] == 2


# ====================================================================== #
# Los endpoints CRUD que usa la app, sobre PostgreSQL
# ====================================================================== #
def _con_pg(cliente) -> BdPg:
    bd = BdPg()
    estado = cliente.app.state
    estado.db = bd
    for repo in vars(estado.repos).values():
        repo.db = bd
    return bd


def test_api_crud_sobre_postgresql(cliente):
    bd = _con_pg(cliente)
    c = cliente
    assert c.get("/db/conexion").json()["version_servidor"].startswith("PostgreSQL")

    # ---- usuarios ----
    ana = c.post("/usuarios", json={"nombre": "Ana Torres", "correo": "Ana.Torres@psi.pe", "contrasena": "secreta",
                                    "rol": "supervisor"})
    assert ana.status_code == 201, ana.text
    ana = ana.json()
    assert ana["id"] == 1 and ana["estado"] is True and ana["rol"] == "supervisor" and "contrasena" not in ana
    assert ana["fecha_creacion"][:10] == datetime.now().strftime("%Y-%m-%d")
    # El correo es único sin distinguir mayúsculas (como con la intercalación de SQL Server): 409, no un 500.
    r = c.post("/usuarios", json={"nombre": "Otra", "correo": "ana.torres@PSI.pe"})
    assert r.status_code == 409 and "PostgreSQL (23505)" in r.json()["detail"]
    assert c.post("/usuarios", json={"rol": "jefe"}).status_code in (400, 409, 422)        # rol fuera de la lista
    assert c.post("/usuarios", json={}).status_code == 201                                  # todo opcional, como antes
    # Entrar: el correo no distingue mayúsculas; la contraseña, sí.
    r = c.post("/usuarios/verificar", json={"correo": "ANA.TORRES@psi.pe", "contrasena": "secreta"})
    assert r.status_code == 200 and r.json()["id"] == 1 and r.json()["token"]
    assert c.get("/usuarios/1").json()["ultimo_acceso"][:10] == datetime.now().strftime("%Y-%m-%d")
    assert c.post("/usuarios/verificar", json={"correo": "ana.torres@psi.pe", "contrasena": "Secreta"}).status_code == 401
    lista = c.get("/usuarios", params={"buscar": "ANA", "estado": "true", "rol": "supervisor"}).json()
    assert lista["total"] == 1 and lista["items"][0]["correo"] == "Ana.Torres@psi.pe"
    assert c.put("/usuarios/1", json={"estado": False}).json()["estado"] is False
    assert c.post("/usuarios/verificar", json={"correo": "ana.torres@psi.pe", "contrasena": "secreta"}).status_code == 401
    c.put("/usuarios/1", json={"estado": True})

    # ---- turnos ----
    t = c.post("/turnos", json={"id_usuario": 1, "turno": "Mañana"}).json()
    assert t["id"] == 1 and t["estado"] == "abierto" and t["usuario"] == "Ana Torres" and t["fin"] is None
    assert c.get("/turnos/abierto/1").json()["id"] == 1
    assert c.post("/turnos", json={"id_usuario": 99}).status_code == 409                    # usuario que no existe (FK)

    # ---- lecturas ----
    r = c.post("/plc-vr", json={"id_usuario": 1, "id_turnos": 1, "maquina": "I1A", "variable": "vel_salida",
                                "valor": 12.5, "unidad": "m/min", "fecha_hora": "2026-12-02T06:00:00.250",
                                "vr_maquina": {"tag_plc": "DB1.PV_VEL_HSC2", "tipo": "REAL", "registro": "172.16.50.12"}})
    assert r.status_code == 201, r.text
    lectura = r.json()
    # `id_plc_VR` conserva su nombre de siempre aunque en PostgreSQL la columna sea id_plc_vr.
    assert lectura["vr_maquina"] == [{"id": 1, "id_plc_VR": lectura["id"], "tag_plc": "DB1.PV_VEL_HSC2",
                                      "tipo": "REAL", "registro": "172.16.50.12"}]
    r = c.post("/plc-vr/lote", json={"lecturas": [
        {"maquina": "I1A", "variable": "vel_salida", "valor": 12.0 + i, "unidad": "m/min",
         "fecha_hora": f"2026-12-02T06:00:{10 + i:02d}"} for i in range(5)]})
    assert r.status_code in (200, 201), r.text
    lista = c.get("/plc-vr", params={"maquina": "I1A", "variable": "vel_salida", "desde": "2026-12-02T06:00:00",
                                     "hasta": "2026-12-02T06:00:12", "limite": 5000, "orden": "asc"}).json()
    assert lista["total"] == 4 and [x["valor"] for x in lista["items"]] == [12.5, 12.0, 13.0, 14.0]
    assert lista["items"][0]["tag_plc"] == "DB1.PV_VEL_HSC2" and lista["items"][1]["tag_plc"] is None
    assert lista["items"][0]["fecha_hora"] == "2026-12-02 06:00:00"                          # mismo formato que antes
    pagina = c.get("/plc-vr", params={"limite": 2, "pagina": 2, "orden": "asc"}).json()
    assert pagina["total"] == 6 and [x["valor"] for x in pagina["items"]] == [13.0, 14.0]
    assert c.get("/plc-vr/resumen").json()["lecturas"] == 6
    assert c.get("/plc-vr/ultimos", params={"maquina": "I1A"}).json()["items"][0]["valor"] == 16.0
    assert c.get("/vr-maquina", params={"tag_plc": "pv_vel"}).json()["items"][0]["id_plc_VR"] == lectura["id"]
    assert c.get("/turnos").json()["items"][0]["lecturas"] == 1
    # Un usuario con turnos o lecturas no se puede borrar (clave foránea): 409, como siempre.
    assert c.delete("/usuarios/1").status_code == 409
    # Borrar la lectura se lleva su VR_maquina (ON DELETE CASCADE).
    assert c.delete(f"/plc-vr/{lectura['id']}").status_code == 200 and bd.contar("vr_maquina") == 0
    assert c.post("/turnos/1/cerrar").json()["estado"] == "cerrado"

    # ---- catálogo de planta ----
    r = c.post("/planta/sincronizar-bd")
    assert r.status_code == 200, r.text
    maquinas = c.get("/maquinas").json()
    assert len(maquinas["items"] if isinstance(maquinas, dict) else maquinas) == 25
    assert bd.contar("variables_maquina", "activo") > 200 and bd.contar("maquinas", "codigo = 'I1A'") == 1
    assert c.post("/planta/sincronizar-bd").status_code == 200 and bd.contar("maquinas") == 25    # upsert: no duplica

    tablas = {t["tabla"]: t for t in c.get("/db/tablas").json()["tablas"]}
    assert set(tablas) == {"Usuarios", "Turnos", "Plc_VR", "VR_maquina", "Maquinas", "Variables_maquina"}
    # Purga manual por fecha (DELETE /plc-vr?hasta=).
    assert c.delete("/plc-vr", params={"hasta": "2026-12-02T06:00:12"}).status_code == 200 and bd.contar() == 3


# ====================================================================== #
# Migrador SQL Server → PostgreSQL
# ====================================================================== #
class OrigenFalso:
    """Hace de SQL Server: las mismas cuatro operaciones que `OrigenSqlServer`, sobre listas en memoria."""

    def __init__(self, tablas):
        self.tablas = tablas

    def descripcion(self):
        return "Microsoft SQL Server 2022 (de mentira)"

    def existe(self, tabla):
        return tabla in self.tablas

    def resumen(self, tabla):
        ids = [f[0] for f in self.tablas[tabla]]
        return len(ids), (min(ids) if ids else None), (max(ids) if ids else None)

    def leer(self, tabla, columnas, desde_id, n):
        return [f for f in sorted(self.tablas[tabla]) if f[0] > desde_id][:n]

    def cerrar(self):
        pass


def _base_antigua(lecturas=12_000):
    d0 = datetime(2026, 12, 2, 13, 58)
    return {
        "Usuarios": [(1, "Ana", "ana@psi.pe", hash_contrasena("clave"), "admin", d0, None, 1),       # BIT llega como 1/0
                     (4, "Luis", None, None, "operador", d0, d0, 0)],
        "Turnos": [(2, 1, "Mañana", d0, d0 + timedelta(hours=8), "cerrado"), (3, None, None, d0, None, "abierto")],
        "Maquinas": [(1, "I1A", "Integrado 1A", "Integrados", "1", 1, "I1A-PLC", "172.16.50.12", "", "activa", "", d0)],
        "Variables_maquina": [(7, "I1A", "vel_salida", "Velocidad", "D07", 1, "m/min", "t", "I1A-PLC", "REAL", 1.0, True)],
        # ids con huecos (lo purgado) y sin orden; una lectura con usuario y turno, el resto automáticas.
        "Plc_VR": [(1000 + 3 * i, 1 if i == 0 else None, 2 if i == 0 else None, "I1A", "vel_salida", 12.0 + i % 7,
                    "m/min", d0 + timedelta(seconds=10 * i, milliseconds=250), "ok") for i in range(lecturas)][::-1],
        "VR_maquina": [(5, 1000, "DB1.PV_VEL_HSC2", "REAL", "172.16.50.12")],
    }


def test_migrador_copia_todo_y_conserva_los_id():
    bd = BdPg()
    origen = OrigenFalso(_base_antigua())
    destino = mig.abrir_destino(bd.config)
    dicho = []
    informe = mig.migrar(origen, destino, lote=5000, decir=dicho.append)
    assert all(r["ok"] for r in informe.values()) and set(informe) == {t[0] for t in mig.TABLAS}
    assert informe["Plc_VR"] == {"copiadas": 12_000, "origen": (12_000, 1000, 36_997), "destino": (12_000, 1000, 36_997),
                                 "ok": True}
    assert any("Plc_VR: 10 000 / 12 000" in d for d in dicho)                    # avisa del avance por lotes
    # Mismos id, mismos datos, tipos de PostgreSQL (BIT → boolean, DATETIME2(3) → timestamp con milisegundos).
    assert bd.filas("SELECT id, nombre, correo, rol, estado FROM usuarios ORDER BY id") == [
        (1, "Ana", "ana@psi.pe", "admin", True), (4, "Luis", None, "operador", False)]
    assert bd.filas("SELECT id, id_usuario, turno, estado FROM turnos ORDER BY id") == [
        (2, 1, "Mañana", "cerrado"), (3, None, None, "abierto")]
    assert bd.filas("SELECT id, id_usuario, id_turnos, valor, fecha_hora FROM plc_vr ORDER BY id LIMIT 2") == [
        (1000, 1, 2, 12.0, datetime(2026, 12, 2, 13, 58, 0, 250000)), (1003, None, None, 13.0, datetime(2026, 12, 2, 13, 58, 10, 250000))]
    assert bd.filas("SELECT id, id_plc_vr, tag_plc FROM vr_maquina") == [(5, 1000, "DB1.PV_VEL_HSC2")]
    assert bd.filas("SELECT activo, factor FROM variables_maquina") == [(True, 1.0)]
    # Los contadores siguen donde lo dejó SQL Server: lo nuevo no pisa lo migrado.
    bd.ejecutar_ya("INSERT INTO plc_vr (maquina, variable, valor) VALUES ('I1A', 'vel_salida', 1)")
    bd.ejecutar_ya("INSERT INTO usuarios (nombre) VALUES ('Nuevo')")
    assert bd.filas("SELECT MAX(id) FROM plc_vr")[0][0] == 36_998 and bd.filas("SELECT MAX(id) FROM usuarios")[0][0] == 5

    # Repetir sin más se niega (no duplica); --continuar copia solo lo que falta; --vaciar-destino empieza de cero.
    with pytest.raises(RuntimeError, match="ya tiene datos"):
        mig.migrar(origen, destino, decir=dicho.append)
    bd.ejecutar_ya("DELETE FROM plc_vr WHERE id = 36998")
    bd.ejecutar_ya("DELETE FROM usuarios WHERE id = 5")
    origen.tablas["Plc_VR"].append((40_000, None, None, "I1A", "vel_salida", 9.0, "m/min", datetime(2026, 12, 7), "ok"))
    informe = mig.migrar(origen, destino, continuar=True, decir=dicho.append)
    assert informe["Plc_VR"]["copiadas"] == 1 and informe["Usuarios"]["copiadas"] == 0 and informe["Plc_VR"]["ok"]
    informe = mig.migrar(OrigenFalso({k: v for k, v in _base_antigua(10).items() if k != "Maquinas"}), destino,
                         vaciar=True, decir=dicho.append)
    assert bd.contar() == 10 and bd.contar("maquinas") == 0 and "Maquinas" not in informe      # tabla que no estaba: se salta
    assert any("no están en el origen" in d for d in dicho)
    destino.close()


def test_migrador_de_punta_a_punta_y_activacion(tmp_path, monkeypatch, capsys):
    servidor = exigir()
    bd = BdPg()
    # Lo que hay hoy en el servidor: db_conexion.json apuntando a SQL Server, con la contraseña cifrada.
    vieja = ConexionDb(tmp_path)
    vieja._guardar(ConfigDb(host="psi_top_db", port=1433, database="psi_top", usuario="sa", password="Clave_SA_1!"))
    cfg = mig.origen_guardado(tmp_path)
    assert (cfg.host, cfg.port, cfg.usuario, cfg.password) == ("psi_top_db", 1433, "sa", "Clave_SA_1!")
    assert (tmp_path / mig.COPIA_ORIGEN).exists()                         # copia de seguridad de la conexión antigua

    vistos = {}

    def origen_de_mentira(c):
        vistos["cfg"] = c
        return OrigenFalso(_base_antigua(300))
    monkeypatch.setattr(mig, "OrigenSqlServer", origen_de_mentira)
    monkeypatch.setenv("PLC_API_PORT", "1")                               # no hay backend escuchando: se guarda el fichero
    args = ["--datos", str(tmp_path), "--pg-host", servidor["host"], "--pg-port", str(servidor["port"]),
            "--pg-db", bd.nombre, "--pg-user", servidor["user"], "--pg-password", servidor["password"] or "x"]
    assert mig.main(args) == 0
    salida = capsys.readouterr().out
    assert vistos["cfg"].password == "Clave_SA_1!" and "Copia correcta" in salida and "NO COINCIDE" not in salida
    assert "Plc_VR" in salida and "docker restart psi_top_backend" in salida and "Clave_SA_1!" not in salida
    assert bd.contar() == 300 and bd.contar("usuarios") == 2
    # El backend, al arrancar, ya lee la conexión nueva; la antigua queda en su copia por si hay que volver.
    nueva = ConexionDb(tmp_path).config
    assert (nueva.host, nueva.port, nueva.database, nueva.usuario) == (servidor["host"], servidor["port"], bd.nombre, servidor["user"])
    assert json.loads((tmp_path / mig.COPIA_ORIGEN).read_text())["port"] == 1433
    assert mig.origen_guardado(tmp_path).port == 1433                     # y el migrador la sigue encontrando

    # Segunda vez: el destino ya tiene datos → se niega y NO toca nada (código 3).
    assert mig.main(args) == 3 and "ya tiene datos" in capsys.readouterr().out and bd.contar() == 300
    # Sin conexión antigua guardada ni --origen-host: lo dice (código 2).
    vacia = tmp_path / "vacia"
    vacia.mkdir()
    assert mig.main(["--datos", str(vacia), "--pg-password", "x"]) == 2

    # Con el backend en marcha, la activación va por su API y no hace falta reiniciar.
    class Respuesta:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"estado": "conectada"}'
    pedido = {}

    def urlopen(peticion, timeout=0):
        pedido.update(url=peticion.full_url, clave=peticion.get_header("X-api-key"), cuerpo=json.loads(peticion.data))
        return Respuesta()
    monkeypatch.setattr(mig.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("PLC_API_PORT", "8000")
    monkeypatch.setenv("PLC_API_KEY", "clave-api")
    dicho = []
    assert mig.activar(ConfigDb(host="psi_top_pg", password="pg"), tmp_path, decir=dicho.append) is True
    assert pedido["url"] == "http://127.0.0.1:8000/db/conexion" and pedido["clave"] == "clave-api"
    assert pedido["cuerpo"] == {"host": "psi_top_pg", "port": 5432, "database": "psi_top", "usuario": "psi_top", "password": "pg"}
    assert "No hace falta reiniciar" in dicho[0]


@pytest.mark.asyncio
async def test_tras_migrar_el_backend_sigue_guardando_y_consultando():
    """Los datos traídos de SQL Server y los nuevos conviven: mismo id creciente, mismas consultas."""
    from app.db.repositorios import HistoricoRepo
    bd = BdPg()
    destino = mig.abrir_destino(bd.config)
    mig.migrar(OrigenFalso(_base_antigua(500)), destino, decir=lambda _t: None)
    destino.close()
    repo = PlcVrRepo(bd)
    assert await repo.insertar_lote([{"maquina": "I1A", "variable": "vel_salida", "valor": 99.0, "unidad": "m/min",
                                      "fecha_hora": "2026-12-02 15:30:00.000", "tag_plc": "T", "tipo": "REAL",
                                      "registro": "plc"}]) == 1
    assert bd.filas("SELECT id, id_plc_vr FROM vr_maquina ORDER BY id") == [(5, 1000), (6, 2498)]   # 2497 era el último id migrado
    est = await HistoricoRepo(bd).estadistica("I1A", "vel_salida", "2026-12-02 13:58:00.000", "2026-12-02 15:30:00.000")
    assert est["n"] == 501 and est["maximo"] == 99.0
    alm = await repo.almacenamiento()
    assert alm["filas"] == 501 and alm["filas_vr_maquina"] == 2 and alm["primera"].startswith("2026-12-02 13:58")
