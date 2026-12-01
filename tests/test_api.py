# -*- coding: utf-8 -*-
"""Pruebas de punta a punta de la API REST y el WebSocket con un driver falso."""
import json
import time

import pytest

from tests.conftest import API_KEY, esperar, plc_conectado
from tests.fake_driver import TAGS, FakeDriver

NODO_TEMP = TAGS[0].node_id


def _alta(cliente, host="192.168.0.10", **extra) -> str:
    r = cliente.post("/plcs", json={"host": host, **extra})
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["ok"], cuerpo
    plc_id = cuerpo["plc_id"]
    assert esperar(lambda: plc_conectado(cliente, plc_id)), cliente.get("/health").json()
    return plc_id


def test_raiz_y_sistema(cliente):
    assert cliente.get("/").json()["docs"] == "/docs"
    s = cliente.get("/sistema").json()
    assert s["api_key_activa"] is True and s["datos"]["escribible"] is True
    assert cliente.get("/health").json()["num_plcs"] == 0


def test_api_key_obligatoria_para_modificar(cliente):
    r = cliente.post("/plcs", json={"host": "192.168.0.10"}, headers={"X-API-Key": "mala"})
    assert r.status_code == 401
    assert cliente.get("/plcs").status_code == 200   # lectura libre


def test_alta_tags_y_baja(cliente):
    plc_id = _alta(cliente, nombre="SIMATIC.S7-1500.OPC-UAServer:PLC_1", plc_id="Linea 1")
    assert plc_id == "Linea_1"          # plc_id explícito, saneado

    plcs = cliente.get("/plcs").json()
    assert plcs["ids"] == ["Linea_1"]
    assert plcs["plcs"][0]["nombre"].startswith("SIMATIC")   # informativo, no es el id
    assert plcs["plcs"][0]["modelo"].startswith("CPU 1516")
    assert plcs["plcs"][0]["transporte"] == "opcua"
    assert "password" not in plcs["plcs"][0]

    tags = cliente.get("/tags", params={"plc": plc_id}).json()["tags"]
    por_nombre = {t["tag"]: t for t in tags}
    assert por_nombre["DB_Datos.temperatura"]["value"] == 20.0
    assert por_nombre["DB_Datos.marcha"]["value"] is False

    arbol = cliente.get("/browse").json()["plcs"][0]["data_blocks"]
    assert "DB_Datos" in arbol and len(arbol["DB_Datos"]) == 3

    # Duplicado: mismo endpoint.
    r = cliente.post("/plcs", json={"host": "192.168.0.10"}).json()
    assert r["ok"] is False and "ya está gestionado" in r["mensaje"]

    r = cliente.delete(f"/plcs/{plc_id}").json()
    assert r["ok"]
    assert cliente.get("/health").json()["num_plcs"] == 0
    assert cliente.delete(f"/plcs/{plc_id}").status_code == 404

    acciones = [e["accion"] for e in cliente.get("/auditoria").json()["eventos"]]
    assert "plc.alta" in acciones and "plc.baja" in acciones


def test_plc_id_por_defecto_es_la_ip(cliente):
    plc_id = _alta(cliente, host="192.168.0.44", nombre="SIMATIC.S7-1500.OPC-UAServer:PLC_1")
    assert plc_id == "192.168.0.44"


def test_intervalos_por_variable(cliente):
    plc_id = _alta(cliente)
    r = cliente.get(f"/plcs/{plc_id}/intervalos").json()
    assert r["intervalos"] == {} and r["por_defecto_ms"] == 1000
    r = cliente.put(f"/plcs/{plc_id}/intervalos",
                    json={"intervalos": {"DB_Datos.temperatura": 4000, "*": 2000}})
    assert r.status_code == 200, r.text
    assert r.json()["aplicado_en_caliente"] is True
    assert r.json()["aplicados"]["DB_Datos.temperatura"] == 4000
    assert r.json()["aplicados"]["DB_Datos.marcha"] == 2000
    # Un tag que no existe se acepta pero se avisa.
    r = cliente.put(f"/plcs/{plc_id}/intervalos", json={"intervalos": {"no.existe": 500}}).json()
    assert r["tags_desconocidos"] == ["no.existe"]
    # Fuera de rango -> 400.
    assert cliente.put(f"/plcs/{plc_id}/intervalos", json={"intervalos": {"DB_Datos.marcha": 10}}).status_code == 400
    # null devuelve el tag al valor por defecto; se persiste en intervalos.json.
    r = cliente.put(f"/plcs/{plc_id}/intervalos", json={"intervalos": {"DB_Datos.temperatura": None}}).json()
    assert "DB_Datos.temperatura" not in r["intervalos"] and r["intervalos"]["*"] == 2000
    h = next(p for p in cliente.get("/health").json()["plcs"] if p["plc"] == plc_id)
    assert h["sampling_interval_ms"] == 2000
    assert cliente.delete(f"/plcs/{plc_id}/intervalos").json()["intervalos"] == {}


def test_persistencia_en_disco(cliente, tmp_path):
    _alta(cliente)
    plcs_json = json.loads((tmp_path / "datos" / "plcs.json").read_text("utf-8"))
    assert plcs_json[0]["endpoint"] == "opc.tcp://192.168.0.10:4840"
    tags_json = json.loads((tmp_path / "datos" / "tags_plc.json").read_text("utf-8"))
    assert len(tags_json["192.168.0.10"]) == 3


def test_s7comm_valida_lista_de_tags(cliente):
    r = cliente.post("/plcs", json={"host": "192.168.0.20", "transporte": "s7comm"})
    assert r.status_code == 400 and "lista de tags" in r.json()["detail"]
    r = cliente.post("/plcs", json={"host": "192.168.0.20", "transporte": "s7comm",
                                    "s7_tags": "x;DB1;0;FLOAT"})
    assert r.status_code == 400 and "Línea 1" in r.json()["detail"]
    r = cliente.post("/siemens/validar-tags", json={"s7_tags": "t;DB1;0;REAL\nm;DB1;4.0;BOOL"}).json()
    assert r["ok"] and r["num_tags"] == 2 and r["tags"][1]["direccion"] == "DB1.DBX4.0"


def test_importar_fuentes_sin_plc(cliente):
    fuente = ('DATA_BLOCK "Data_block_3"\n{ S7_Optimized_Access := \'FALSE\' }\n'
              'STRUCT\n a : Bool;\n b : Real;\nEND_STRUCT;\nBEGIN\nEND_DATA_BLOCK\n')
    r = cliente.post("/siemens/importar", json={"fuentes": [{"nombre": "x.db", "contenido": fuente}]})
    assert r.status_code == 200, r.text
    b = r.json()["bloques"][0]
    assert b["db"] == 3 and b["db_como"].startswith("nombre")
    assert r.json()["s7_tags"] == "a;DB3;0.0;BOOL\nb;DB3;2;REAL"


def test_importar_tabla_pegada_con_numero_de_db(cliente):
    from tests.test_s7_fuentes import TABLA_OPTIMIZADA
    # El número de DB va en el nombre, tal cual se ve en el árbol de TIA…
    r = cliente.post("/siemens/importar", json={"fuentes": [
        {"nombre": "Bloque de datos_1 [DB1]", "contenido": TABLA_OPTIMIZADA}]})
    b = r.json()["bloques"][0]
    assert b["db"] == 1 and b["db_como"] == "indicado"
    assert b["s7_tags"].splitlines()[:3] == ["VELOCIDAD_POSIZ;DB1;0;INT", "BAJA_VELOCIDAD;DB1;2;INT",
                                             "PRIMERA_VELOCIDAD;DB1;4;INT"]
    assert r.json()["s7_tags"] == b["s7_tags"]
    # …o en el campo `db`. Sin ninguno de los dos se avisa en vez de callar.
    r = cliente.post("/siemens/importar", json={"fuentes": [
        {"nombre": "Bloque de datos_2", "db": 11, "contenido": TABLA_OPTIMIZADA}]})
    assert r.json()["bloques"][0]["s7_tags"].startswith("VELOCIDAD_POSIZ;DB11;0;INT")
    r = cliente.post("/siemens/importar", json={"fuentes": [
        {"nombre": "Bloque de datos_2", "contenido": TABLA_OPTIMIZADA}]})
    b = r.json()["bloques"][0]
    assert b["db"] is None and any("número de DB" in a for a in b["avisos"])
    assert r.json()["s7_tags"] == ""



def test_importar_archivo_impresion_de_tia(cliente):
    from tests.test_s7_fuentes import IMPRESION, PDF_I1A
    # Como texto (lo mismo que sale del PDF): todos los DB, con su número y el mapa simbólico.
    r = cliente.post("/siemens/importar-archivo", files={"fichero": ("dbs.txt", IMPRESION.encode(), "text/plain")})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["dbs"] == {"Bloque de datos_3": 23, "DB_DATA": 100} and d["variables"] == 26
    assert "ESTADO_MAQUINA;DB100;18;INT" in d["s7_tags"].splitlines()
    assert cliente.post("/siemens/validar-tags", json={"s7_tags": d["s7_tags"]}).status_code == 200
    # El PDF real del I1A-PLC, tal cual lo imprime TIA.
    if PDF_I1A.exists():
        with PDF_I1A.open("rb") as fh:
            r = cliente.post("/siemens/importar-archivo", files={"fichero": (PDF_I1A.name, fh, "application/pdf")})
        assert r.status_code == 200, r.text
        d = r.json()
        assert len(d["bloques"]) == 13 and d["variables"] == 412
        assert d["dbs"]["DB_TOT_TURNO2"] == 102 and d["dbs"]["Bloque de datos_2"] == 11
    assert cliente.post("/siemens/importar-archivo",
                        files={"fichero": ("vacio.pdf", b"", "application/pdf")}).status_code == 400



def test_escritura_con_lista_blanca_y_vuelta_atras(cliente):
    plc_id = _alta(cliente)

    # 1) Sin habilitar: 403 y auditado.
    r = cliente.post("/escritura", json={"escrituras": [
        {"plc_id": plc_id, "tag": "DB_Datos.temperatura", "valor": 30}]})
    assert r.status_code == 403

    # 2) Candidatos: el ExtensionObject queda fuera.
    cand = cliente.get("/escritura/candidatos", params={"plc_id": plc_id}).json()
    assert {c["tag"] for c in cand["candidatos"]} == {"DB_Datos.temperatura", "DB_Datos.marcha"}

    # 3) Habilitar con límites.
    r = cliente.put("/escritura/permitidos", json={"plc_id": plc_id, "tag": "DB_Datos.temperatura",
                                                   "minimo": 0, "maximo": 90})
    assert r.status_code == 200, r.text
    assert cliente.put("/escritura/permitidos",
                       json={"plc_id": plc_id, "tag": "DB_Datos.marcha"}).status_code == 200
    assert cliente.put("/escritura/permitidos",
                       json={"plc_id": plc_id, "tag": "DB_Datos.estado"}).status_code == 400
    assert cliente.put("/escritura/permitidos",
                       json={"plc_id": plc_id, "tag": "no.existe"}).status_code == 404

    # 4) Fuera de rango -> 400 sin tocar el PLC.
    r = cliente.post("/escritura", json={"escrituras": [
        {"plc_id": plc_id, "tag": "DB_Datos.temperatura", "valor": 95}]})
    assert r.status_code == 400 and FakeDriver.ultimo.escrituras == []

    # 5) Tipo incorrecto -> 400.
    r = cliente.post("/escritura", json={"escrituras": [
        {"plc_id": plc_id, "tag": "DB_Datos.marcha", "valor": "quizá"}]})
    assert r.status_code == 400

    # 6) Lote correcto: relee y confirma.
    r = cliente.post("/escritura", json={"escrituras": [
        {"plc_id": plc_id, "tag": "DB_Datos.temperatura", "valor": "65"},
        {"plc_id": plc_id, "tag": "DB_Datos.marcha", "valor": "true"}]})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["ok"] and res["escrituras"] == 2
    assert res["resultados"][0]["confirmado"] == 65.0 and res["resultados"][0]["coincide"]
    assert res["resultados"][0]["anterior"] == 20.0
    assert res["resultados"][1]["confirmado"] is True
    assert cliente.get("/tags", params={"plc": plc_id}).json()["tags"][0]["value"] == 65.0

    # 7) Vuelta atrás: el segundo tag pasa la validación pero el PLC lo rechaza
    #    al escribir; el primero, ya escrito, se restaura a su valor anterior.
    FakeDriver.ultimo.rechazar.add("DB_Datos.marcha")
    FakeDriver.ultimo.escrituras.clear()
    r = cliente.post("/escritura", json={"escrituras": [
        {"plc_id": plc_id, "tag": "DB_Datos.temperatura", "valor": 10},
        {"plc_id": plc_id, "tag": "DB_Datos.marcha", "valor": False}]})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["ok"] is False and res["fallo_en"] == "DB_Datos.marcha"
    assert res["revertidos"] == ["DB_Datos.temperatura"]
    assert FakeDriver.ultimo.valores[NODO_TEMP] == 65.0
    FakeDriver.ultimo.rechazar.clear()

    # 8) Deshabilitar.
    assert cliente.delete(f"/escritura/permitidos/{plc_id}/DB_Datos.temperatura").json()["ok"]
    assert cliente.post("/escritura", json={"escrituras": [
        {"plc_id": plc_id, "tag": "DB_Datos.temperatura", "valor": 30}]}).status_code == 403

    acciones = [e["accion"] for e in cliente.get("/auditoria").json()["eventos"]]
    assert "plc.escritura" in acciones and "plc.escritura.denegada" in acciones
    assert "plc.escritura.fuera_de_rango" in acciones and "plc.escritura.fallida" in acciones


def test_websocket_snapshot_cambios_y_write(cliente):
    plc_id = _alta(cliente)
    cliente.put("/escritura/permitidos", json={"plc_id": plc_id, "tag": "DB_Datos.temperatura"})

    with cliente.websocket_connect(f"/ws?api_key={API_KEY}&usuario=ana") as ws:
        snap = ws.receive_json()
        assert snap["type"] == "snapshot"
        assert snap["plcs"][plc_id]["conectado"] is True
        assert snap["tags"][f"{plc_id}|DB_Datos.temperatura"]["value"] == 20.0

        # Presencia tras conectar.
        msg = ws.receive_json()
        assert msg["type"] == "presence" and msg["usuarios"][0]["usuario"] == "ana"

        # ping / pong
        ws.send_json({"tipo": "ping", "id": 1})
        assert ws.receive_json() == {"tipo": "pong", "id": 1}

        # Un cambio desde el "PLC" llega como mensaje de valor.
        cliente.portal.call(FakeDriver.ultimo.simular, NODO_TEMP, 42.5)
        msg = ws.receive_json()
        assert msg["plc"] == plc_id and msg["tag"] == "DB_Datos.temperatura" and msg["value"] == 42.5

        # Escritura por WS.
        ws.send_json({"tipo": "write", "id": "w1", "plc_id": plc_id,
                      "tag": "DB_Datos.temperatura", "valor": 50})
        res = ws.receive_json()
        assert res["tipo"] == "write.result" and res["id"] == "w1" and res["ok"], res
        assert res["resultados"][0]["confirmado"] == 50.0

        # Tag no habilitado por WS -> denegado.
        ws.send_json({"tipo": "write", "id": "w2", "plc_id": plc_id,
                      "tag": "DB_Datos.marcha", "valor": True})
        res = ws.receive_json()
        assert res["ok"] is False and res["codigo"] == "denegado"

    # Sin clave: no puede escribir pero sí leer.
    with cliente.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "snapshot"
        ws.receive_json()  # presence
        ws.send_json({"tipo": "write", "plc_id": plc_id, "tag": "DB_Datos.temperatura", "valor": 1})
        assert ws.receive_json()["codigo"] == "no_autorizado"

    # Filtro por PLC: un id distinto no trae tags.
    with cliente.websocket_connect("/ws?plc=otro") as ws:
        assert ws.receive_json()["tags"] == {}


def test_reconexion_tras_fallo(cliente):
    FakeDriver.fallar_conexion = True
    r = cliente.post("/plcs", json={"host": "192.168.0.30"}).json()
    plc_id = r["plc_id"]
    assert esperar(lambda: any(p["plc"] == plc_id and p["estado_conexion"] == "reconectando"
                               for p in cliente.get("/health").json()["plcs"]))
    h = next(p for p in cliente.get("/health").json()["plcs"] if p["plc"] == plc_id)
    assert "conexión rechazada" in h["ultimo_error"]
    # Sin conexión, los tags conocidos van con valor None (no hay catálogo aún aquí).
    FakeDriver.fallar_conexion = False
    assert esperar(lambda: plc_conectado(cliente, plc_id), timeout=8)
    h = next(p for p in cliente.get("/health").json()["plcs"] if p["plc"] == plc_id)
    assert h["reconexiones"] >= 1 and h["ultimo_error"] == ""


# ====================================================================== #
# Base de datos, historizador, grabaciones y Excel (sin SQL Server)
# ====================================================================== #
def test_db_sin_configurar(cliente):
    r = cliente.get("/db/conexion").json()
    assert r["configurada"] is False and r["estado"] == "sin_configurar"
    assert cliente.get("/usuarios").status_code == 503          # la BD no está: 503, no 500
    assert cliente.get("/db/tablas").status_code == 503
    assert cliente.get("/export/excel").status_code == 503
    assert cliente.post("/historico/iniciar", json={"id_usuario": 1}).status_code == 503
    # Probar/guardar contra un host inexistente devuelve 502 con el motivo.
    r = cliente.post("/db/conexion/probar", json={"host": "127.0.0.1", "port": 1, "password": "x", "login_timeout": 1})
    assert r.status_code == 502
    assert cliente.post("/db/conexion", json={"host": "x"}, headers={"X-API-Key": "mala"}).status_code == 401


def test_historico_configuracion(cliente, tmp_path):
    plc_id = _alta(cliente)
    cand = cliente.get("/historico/candidatos", params={"plc": plc_id}).json()
    assert cand["num"] == 3 and cand["items"][0]["historizando"] is False
    assert cand["items"][0]["sugerencia"] == {"maquina": plc_id, "variable": "temperatura"}

    r = cliente.put("/historico/tags", json={"tags": [
        {"plc_id": plc_id, "tag": "DB_Datos.temperatura", "maquina": "Linea 1", "unidad": "°C"},
        {"plc_id": plc_id, "tag": "DB_Datos.temperatura"},          # duplicado: se ignora
        {"plc_id": plc_id, "tag": "DB_Datos.marcha", "activo": False}]})
    assert r.status_code == 200 and r.json()["num_tags"] == 2
    e = cliente.get("/historico").json()
    assert e["num_tags"] == 1 and e["activo"] is False                   # solo 1 activo
    assert e["tags"][0]["variable"] == "temperatura" and e["tags"][0]["maquina"] == "Linea 1"
    assert cliente.get("/historico/candidatos").json()["items"][0]["historizando"] is True

    r = cliente.post("/historico/tags", json={"tags": [{"plc_id": plc_id, "tag": "DB_Datos.marcha", "activo": True}]})
    assert r.json()["num_tags"] == 2 and cliente.get("/historico").json()["num_tags"] == 2
    assert cliente.delete(f"/historico/tags/{plc_id}/DB_Datos.marcha").json()["ok"]
    assert cliente.delete(f"/historico/tags/{plc_id}/DB_Datos.marcha").status_code == 404

    r = cliente.put("/historico/config", json={"modo": "muestreo", "intervalo_ms": 500})
    assert r.json()["modo"] == "muestreo" and r.json()["intervalo_ms"] == 500
    assert cliente.put("/historico/config", json={"modo": "raro"}).status_code == 400
    import json
    guardado = json.loads((tmp_path / "datos" / "historizador.json").read_text("utf-8"))
    assert guardado["modo"] == "muestreo" and len(guardado["tags"]) == 1


def test_grabacion_en_vivo_a_excel(cliente, tmp_path):
    from io import BytesIO

    from openpyxl import load_workbook

    plc_id = _alta(cliente)
    assert cliente.post("/export/grabaciones", json={"tags": []}).status_code == 422
    r = cliente.post("/export/grabaciones", json={
        "nombre": "ensayo 1", "intervalo_ms": 100, "modo": "muestreo",
        "tags": [{"plc_id": plc_id, "tag": "DB_Datos.temperatura", "maquina": "Linea 1", "unidad": "°C"},
                 {"plc_id": plc_id, "tag": "DB_Datos.marcha"}]})
    assert r.status_code == 201, r.text
    gid = r.json()["id"]
    # Cambios "del PLC" por el mismo camino que el WebSocket.
    for v in (21.0, 22.0, 23.0):
        cliente.portal.call(FakeDriver.ultimo.simular, NODO_TEMP, v)
        time.sleep(0.15)
    g = cliente.get(f"/export/grabaciones/{gid}").json()
    assert g["estado"] == "grabando" and g["muestras"] >= 4
    # Descarga en curso (instantánea).
    r = cliente.get(f"/export/grabaciones/{gid}/excel")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "attachment" in r.headers["content-disposition"]

    g = cliente.post(f"/export/grabaciones/{gid}/detener").json()
    assert g["estado"] == "detenida" and g["fichero"].startswith("grabacion_") and g["fichero"].endswith("ensayo_1.xlsx")
    assert (tmp_path / "datos" / "exportaciones" / g["fichero"]).is_file()

    r = cliente.get(f"/export/grabaciones/{gid}/excel", params={"guardar_en": str(tmp_path / "otra")})
    assert r.status_code == 200 and (tmp_path / "otra" / g["fichero"]).is_file()
    wb = load_workbook(BytesIO(r.content))
    assert wb["Datos"]["B1"].value == "Linea 1 · temperatura (°C)" and wb["Datos"]["C1"].value == f"{plc_id} · marcha"
    assert wb["Datos"].max_row >= 5 and wb["Datos"]["B2"].value in (20.0, 21.0, 22.0, 23.0)

    lista = cliente.get("/export/grabaciones").json()["items"]
    assert lista[0]["id"] == gid
    fich = cliente.get("/export/ficheros").json()
    assert fich["items"][0]["nombre"] == g["fichero"]
    assert cliente.get(f"/export/ficheros/{g['fichero']}").status_code == 200
    assert cliente.get("/export/ficheros/../plcs.json").status_code in (404, 400)
    assert cliente.delete(f"/export/grabaciones/{gid}").json()["ok"]
    assert not (tmp_path / "datos" / "exportaciones" / g["fichero"]).exists()


def test_openapi_se_genera_con_todos_los_endpoints(cliente):
    r = cliente.get("/openapi.json")
    assert r.status_code == 200
    rutas = set(r.json()["paths"])
    for esperada in ("/db/conexion", "/db/conexion/probar", "/usuarios", "/usuarios/{id_}", "/turnos",
                     "/turnos/{id_}/cerrar", "/plc-vr", "/plc-vr/lote", "/plc-vr/ultimos", "/vr-maquina/{id_}",
                     "/historico", "/historico/tags", "/historico/iniciar", "/export/excel",
                     "/export/grabaciones", "/plcs/{plc_id}/intervalos"):
        assert esperada in rutas, esperada
    assert cliente.get("/docs").status_code == 200


# ====================================================================== #
# Excel del histórico: elegir variables (sin SQL Server: repositorio falso)
# ====================================================================== #
class _PlcVrFalso:
    """Devuelve lecturas de dos máquinas y anota qué pares (maquina, variable) se le pidieron."""

    def __init__(self):
        self.pedidos = []
        self.datos = []
        for i in range(6):
            for m, v, u in (("Linea 1", "temperatura", "°C"), ("Linea 1", "presion", "bar"),
                            ("Linea 2", "temperatura", "°C")):
                self.datos.append({"id": len(self.datos) + 1, "maquina": m, "variable": v, "unidad": u,
                                   "valor": 20.0 + i, "fecha_hora": f"2026-11-09 08:0{i}:00", "estado": "ok",
                                   "tag_plc": f"DB1.{v}", "tipo": "REAL", "registro": "192.168.0.1",
                                   "id_turnos": None, "id_usuario": None})

    async def serie(self, maquina="", variable="", **_):
        self.pedidos.append((maquina, variable))
        return [d for d in self.datos if (not maquina or d["maquina"] == maquina)
                and (not variable or d["variable"] == variable)]

    async def variables(self, maquina=""):
        vistos = {}
        for d in self.datos:
            if maquina and d["maquina"] != maquina:
                continue
            k = (d["maquina"], d["variable"])
            vistos.setdefault(k, {"maquina": k[0], "variable": k[1], "unidad": d["unidad"], "lecturas": 0,
                                  "primera": d["fecha_hora"], "ultima": d["fecha_hora"]})
            vistos[k]["lecturas"] += 1
            vistos[k]["ultima"] = d["fecha_hora"]
        return list(vistos.values())


def _columnas_datos(xlsx: bytes):
    from io import BytesIO

    from openpyxl import load_workbook
    ws = load_workbook(BytesIO(xlsx), read_only=True)["Datos"]
    cab = next(ws.iter_rows(min_row=1, max_row=1, values_only=True))
    return [c for c in cab[1:] if c]


def test_export_excel_elegir_variables(cliente):
    from types import SimpleNamespace

    from app.main import app
    repo = _PlcVrFalso()
    app.state.repos = SimpleNamespace(plc_vr=repo)
    app.state.db.estado = "conectada"

    # Catálogo para el selector.
    cat = cliente.get("/export/variables").json()
    assert cat["total_variables"] == 3 and [m["maquina"] for m in cat["items"]] == ["Linea 1", "Linea 2"]

    # 1) Sin filtros: TODO en una sola llamada (3 series).
    r = cliente.get("/export/excel")
    assert r.status_code == 200 and repo.pedidos == [("", "")]
    assert len(_columnas_datos(r.content)) == 3

    # 2) Variables elegidas de una máquina (GET con `variable` repetida).
    repo.pedidos.clear()
    r = cliente.get("/export/excel", params=[("maquina", "Linea 1"), ("variable", "temperatura"), ("variable", "presion")])
    assert r.status_code == 200 and repo.pedidos == [("Linea 1", "temperatura"), ("Linea 1", "presion")]
    assert sorted(_columnas_datos(r.content)) == ["Linea 1 · presion (bar)", "Linea 1 · temperatura (°C)"]

    # 3) Una sola variable de las tres.
    repo.pedidos.clear()
    r = cliente.get("/export/excel", params={"variable": "presion"})
    assert r.status_code == 200 and _columnas_datos(r.content) == ["Linea 1 · presion (bar)"]

    # 4) Pares concretos mezclando máquinas (POST `series`), sin repetir filas.
    r = cliente.post("/export/excel", json={"series": [{"maquina": "Linea 1", "variable": "temperatura"},
                                                       {"maquina": "Linea 2", "variable": "temperatura"}],
                                            "nombre_fichero": "comparativa"})
    assert r.status_code == 200 and "comparativa.xlsx" in r.headers["content-disposition"]
    assert sorted(_columnas_datos(r.content)) == ["Linea 1 · temperatura (°C)", "Linea 2 · temperatura (°C)"]

    # 5) `serie=maquina|variable` en la URL; mal formado -> 400; sin datos -> 404.
    r = cliente.get("/export/excel", params=[("serie", "Linea 2|temperatura")])
    assert r.status_code == 200 and _columnas_datos(r.content) == ["Linea 2 · temperatura (°C)"]
    assert cliente.get("/export/excel", params={"serie": "sin_barra"}).status_code == 400
    assert cliente.get("/export/excel", params={"variable": "no_existe"}).status_code == 404


# ====================================================================== #
# S7comm de extremo a extremo contra un servidor snap7 en proceso:
# áreas DB y M, TIME_OF_DAY, puerto propio, escritura y TSAP explícito.
# ====================================================================== #
@pytest.fixture()
def servidor_s7():
    import socket
    import struct

    snap7 = pytest.importorskip("snap7")
    from snap7.type import SrvArea

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    puerto = sock.getsockname()[1]
    sock.close()
    db1 = bytearray(48)
    struct.pack_into(">f", db1, 0, 21.5)                   # temperatura
    struct.pack_into(">I", db1, 38, 6 * 3600 * 1000)       # turno1_ini 06:00:00
    marcas = bytearray(256)
    struct.pack_into(">f", marcas, 202, 35.5)              # vel_alim (MD202)
    marcas[10] = 0b10                                      # M10.1 = TRUE
    srv = snap7.server.Server()
    srv.register_area(SrvArea.DB, 1, db1)
    srv.register_area(SrvArea.MK, 0, marcas)
    srv.start(tcp_port=puerto)
    time.sleep(0.3)
    try:
        yield {"puerto": puerto, "db1": db1, "marcas": marcas}
    finally:
        srv.stop()
        srv.destroy()


def test_s7comm_areas_tod_puerto_y_tsap_e2e(cliente, servidor_s7):
    import struct
    puerto = servidor_s7["puerto"]
    tags = ("temperatura;DB1;0;REAL\nturno1_ini;DB1;38;TIME_OF_DAY\n"
            "vel_alim;%MD202;REAL\nmarcha_m;M10.1;BOOL")
    r = cliente.post("/plcs", json={"host": f"s7://127.0.0.1:{puerto}/0/1", "transporte": "s7comm",
                                    "plc_id": "SIM_S7", "s7_tags": tags})
    assert r.status_code == 200, r.text
    assert r.json()["endpoint"] == f"s7://127.0.0.1:{puerto}/0/1"
    assert esperar(lambda: plc_conectado(cliente, "SIM_S7"), 10), cliente.get("/health").json()

    def valores():
        return {t["tag"]: t.get("value") for t in cliente.get("/tags", params={"plc": "SIM_S7"}).json()["tags"]}
    assert esperar(lambda: valores().get("M.vel_alim") == 35.5, 5), valores()
    v = valores()
    assert v["DB1.temperatura"] == 21.5 and v["DB1.turno1_ini"] == "06:00:00" and v["M.marcha_m"] is True
    tipos = {t["tag"]: t["type"] for t in cliente.get("/tags", params={"plc": "SIM_S7"}).json()["tags"]}
    assert tipos["DB1.turno1_ini"] == "TIME_OF_DAY"

    # El polling ve los cambios del área M y del DB.
    struct.pack_into(">f", servidor_s7["marcas"], 202, 40.25)
    struct.pack_into(">I", servidor_s7["db1"], 38, 14 * 3600 * 1000 + 30 * 60 * 1000)
    assert esperar(lambda: valores().get("M.vel_alim") == 40.25 and valores().get("DB1.turno1_ini") == "14:30:00", 5)

    # Escritura en marcas y de una hora del día (lista blanca + relectura).
    assert cliente.put("/escritura/permitidos", json={"plc_id": "SIM_S7", "tag": "M.vel_alim"}).status_code == 200
    assert cliente.put("/escritura/permitidos", json={"plc_id": "SIM_S7", "tag": "DB1.turno1_ini"}).status_code == 200
    r = cliente.post("/escritura", json={"escrituras": [{"plc_id": "SIM_S7", "tag": "M.vel_alim", "valor": 12.25},
                                                         {"plc_id": "SIM_S7", "tag": "DB1.turno1_ini", "valor": "22:15"}]})
    assert r.status_code == 200, r.text
    assert struct.unpack_from(">f", servidor_s7["marcas"], 202)[0] == 12.25
    assert struct.unpack_from(">I", servidor_s7["db1"], 38)[0] == (22 * 3600 + 15 * 60) * 1000

    # Reconfigurar con TSAP explícito (lo que pide una pasarela PROFIBUS/MPI→Ethernet):
    # OP, rack 0, slot 1 = 0x0201. Se reconecta y sigue leyendo.
    r = cliente.put("/plcs/SIM_S7", json={"tsap_local": "0100", "tsap_remoto": "0201"})
    assert r.status_code == 200, r.text
    assert esperar(lambda: plc_conectado(cliente, "SIM_S7") and valores().get("M.vel_alim") == 12.25, 10)
    plc = next(p for p in cliente.get("/plcs").json()["plcs"] if p["plc_id"] == "SIM_S7")
    assert plc["tsap_remoto"] == "0201" and plc["port"] == puerto
    # TSAP mal formado -> 400 en el alta, no al conectar.
    assert cliente.post("/plcs", json={"host": "127.0.0.2", "transporte": "s7comm", "s7_tags": "a;DB1;0;INT",
                                       "tsap_remoto": "zz"}).status_code == 400
    cliente.delete("/plcs/SIM_S7")


# ====================================================================== #
# Modelo de planta por la API (modelo inicial de PSI TOPS + driver falso)
# ====================================================================== #
def test_planta_api(cliente, tmp_path):
    from pathlib import Path
    r = cliente.get("/planta/resumen").json()
    assert r["maquinas"] == 25 and r["con_origen"] == 16 and len(r["plcs"]) == 12
    assert all(p["dado_de_alta"] is False for p in r["plcs"])

    # Sin ningún PLC: 9 SIN ORIGEN y 16 SIN COMUNICACIÓN (PLC no dado de alta), en el orden de planta.
    s = cliente.get("/planta/estado").json()
    assert s["type"] == "planta" and s["contadores"] == {
        "maquinas": 25, "con_origen": 16, "en_marcha": 0, "detenidas": 0, "sin_comunicacion": 16, "sin_origen": 9}
    assert [m["codigo"] for m in s["lineas"][0]["maquinas"]] == ["R1A", "R1B", "R1C", "I1A", "I1B"]
    r1b = s["lineas"][0]["maquinas"][1]
    assert r1b["estado"] == "SIN COMUNICACIÓN" and "no dado de alta" in r1b["motivo"]
    assert cliente.get("/planta/estado/R1C").json()["maquina"]["estado"] == "SIN ORIGEN"
    assert cliente.get("/planta/estado/NOPE").status_code == 404
    lista = cliente.get("/planta/maquinas").json()
    assert len(lista["items"]) == 25 and lista["items"][0]["codigo"] == "R1A"

    # Dar de alta (driver falso OPC UA) el PLC de I1A con su IP: el modelo lo enlaza por plc_id = IP.
    plc_id = _alta(cliente, host="172.16.50.12")
    assert plc_id == "172.16.50.12"
    r = cliente.get("/planta/resumen").json()
    i1a_plc = next(p for p in r["plcs"] if p["nombre"] == "I1A-PLC")
    assert i1a_plc["dado_de_alta"] and i1a_plc["conectado"] and i1a_plc["maquinas"] == ["I1A", "I3A", "I3B", "I4A"]
    m = cliente.get("/planta/estado/I1A").json()["maquina"]
    # Conectado, pero el driver falso no publica los tags del Excel: los campos quedan `sin_tag`.
    assert m["comunicacion"]["conectado"] and m["comunicacion"]["valida"]
    assert m["estado"] == "SIN COMUNICACIÓN" and "no publica" in m["motivo"]
    campos = [c for g in m["grupos"] for c in g["campos"] if c["tipo"] == "tag"]
    assert campos and all(c["calidad"] == "sin_tag" for c in campos)
    # Con `tag_backend` explícito en el modelo sí se resuelve contra el tag real del driver.
    modelo = cliente.get("/planta").json()
    i1a = next(x for x in modelo["maquinas"] if x["codigo"] == "I1A")
    d07 = next(g for g in i1a["grupos"] if g["codigo"] == "D07")
    d07["campos"][0]["fuentes"][0]["tag_backend"] = "DB_Datos.temperatura"
    assert cliente.put("/planta", json=modelo).status_code == 200
    m = cliente.get("/planta/estado/I1A").json()["maquina"]
    vel = next(c for g in m["grupos"] if g["codigo"] == "D07" for c in g["campos"] if c["tipo"] == "tag")
    assert vel["calidad"] == "ok" and vel["valor"] == 20.0 and vel["texto"] == "20.0 m/min"
    assert vel["fuente"]["resuelto"] == "tag_backend"

    # PLC lógico: cambiar host / dbs; validaciones del modelo
    r = cliente.put("/planta/plcs/R3A-PLC", json={"host": "172.16.50.200", "slot": 10, "dbs": {"DB6": 6}})
    assert r.status_code == 200 and r.json()["host"] == "172.16.50.200"
    assert cliente.put("/planta/plcs/NOPE", json={"host": "1.1.1.1"}).status_code == 404
    malo = cliente.get("/planta").json()
    malo["maquinas"][0]["plc"] = "NO-EXISTE"
    assert cliente.put("/planta", json=malo).status_code == 400
    assert cliente.put("/planta", json=modelo, headers={"X-API-Key": "mala"}).status_code == 401

    # Alta desde el modelo: solo los PLC con lista de tags con offsets; el resto se informa.
    # (El modelo inicial ya trae la lista de cada PLC; a R1A-PLC se le deja solo lo pendiente.)
    assert cliente.put("/planta/plcs/R1A-PLC", json={"s7_tags": "# ESTADO_MAQUINA;DB_DATA.ESTADO_MAQUINA;<offset pendiente>;INT"}).status_code == 200
    r = cliente.post("/planta/plcs/alta", json={"solo": ["I1A-PLC", "R1A-PLC"]}).json()["items"]
    assert [x["plc"] for x in r] == ["I1A-PLC", "R1A-PLC"]
    assert any(x["plc"] == "I1A-PLC" and x["ok"] and "ya estaba" in x["mensaje"] for x in r)
    assert any(x["plc"] == "R1A-PLC" and not x["ok"] and "sin lista de tags" in x["mensaje"] for x in r)

    # Historizar desde el modelo: una entrada por variable con PLC propio (I3A/I3B/I4A no se duplican).
    r = cliente.post("/planta/historizar").json()
    assert r["configurados"] == r["generados"] > 0
    assert all(t["maquina"] != "I3A" for t in r["tags"])
    assert any(t["plc_id"] == "172.16.50.12" and t["maquina"] == "I1A" for t in r["tags"])
    assert cliente.get("/historico").json()["tags"]

    # Importar el Excel otra vez por la API, conservando lo configurado en los PLC lógicos.
    excel = Path(__file__).resolve().parents[1] / "docs" / "planta" / "Equivalencias_TIA_PSI_TOPS_Final.xlsx"
    if excel.is_file():
        with excel.open("rb") as fh:
            r = cliente.post("/planta/importar-excel", files={"fichero": (excel.name, fh, "application/octet-stream")})
        assert r.status_code == 200, r.text
        assert r.json()["aplicado"] and r.json()["resumen"]["maquinas"] == 25
        r3a = next(p for p in cliente.get("/planta").json()["plcs"] if p["nombre"] == "R3A-PLC")
        assert r3a["host"] == "172.16.50.200" and r3a["dbs"] == {"DB6": 6}
    # Sin BD configurada, sincronizar el catálogo da 503 (no 500).
    assert cliente.post("/planta/sincronizar-bd").status_code == 503

    # El mensaje `planta` llega por el WebSocket periódicamente.
    with cliente.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "snapshot"
        tipos = []
        for _ in range(12):
            msg = ws.receive_json()
            tipos.append(msg.get("type"))
            if msg.get("type") == "planta":
                assert msg["contadores"]["maquinas"] == 25 and msg["lineas"]
                break
        assert "planta" in tipos, tipos


def test_i1a_ficheros_preparados_planta_e2e(cliente):
    """
    docs/planta/I1A-PLC_planta.json (sacado del PDF de TIA) contra un PLC
    simulado con sus 13 DB: alta desde el modelo de planta, lectura de todos
    los tags y la máquina I1A resuelta por el mapa DB simbólico → número.
    """
    import json
    import socket
    import struct
    from pathlib import Path

    snap7 = pytest.importorskip("snap7")
    from snap7.type import SrvArea

    fichero = Path(__file__).resolve().parent.parent / "docs" / "planta" / "I1A-PLC_planta.json"
    if not fichero.exists():
        pytest.skip("sin los ficheros de ejemplo del I1A")
    cuerpo = json.loads(fichero.read_text(encoding="utf-8"))
    r = cliente.post("/siemens/validar-tags", json={"s7_tags": cuerpo["s7_tags"]})
    assert r.status_code == 200, r.text

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    puerto = sock.getsockname()[1]
    sock.close()
    tam = {1: 58, 11: 136, 23: 36, 100: 76, 106: 12, 110: 26, 101: 92, 102: 92, 103: 92, 24: 12, 25: 12,
           105: 48, 107: 34}
    assert sorted(cuerpo["dbs"].values()) == sorted(tam)
    db = {n: bytearray(t) for n, t in tam.items()}
    struct.pack_into(">h", db[100], 44, 1)                 # DB_DATA.ESTADO_MAQUINA = en marcha
    db[100][42] = 0b10000                                  # DB_DATA.TURNO2_ACT (42.4)
    struct.pack_into(">H", db[100], 24, 2026)              # DB_DATA.FEC_HOR_PLC.YEAR
    struct.pack_into(">f", db[102], 88, 91.5)              # DB_TOT_TURNO2.PORCENTAJE_ON
    struct.pack_into(">f", db[107], 24, 1234.5)            # TOT_HORAS.HOROMETRO_ON
    struct.pack_into(">f", db[1], 10, 12.5)                # "Bloque de datos_1".PV_VEL_HSC2
    marcas = bytearray(256)
    srv = snap7.server.Server()
    for n, datos in db.items():
        srv.register_area(SrvArea.DB, n, datos)
    srv.register_area(SrvArea.MK, 0, marcas)
    srv.start(tcp_port=puerto)
    time.sleep(0.3)
    try:
        r = cliente.put("/planta/plcs/I1A-PLC", json={**cuerpo, "host": f"s7://127.0.0.1:{puerto}/0/1"})
        assert r.status_code == 200, r.text
        r = cliente.post("/planta/plcs/alta", json={"solo": ["I1A-PLC"]})
        assert r.status_code == 200 and r.json()["items"][0]["ok"], r.text
        tags = {}
        limite = time.time() + 10
        while time.time() < limite:
            tags = {t["tag"]: t["value"] for t in cliente.get("/tags", params={"plc": "172.16.50.12"}).json()["tags"]}
            if tags.get("DB100.ESTADO_MAQUINA") == 1:
                break
            time.sleep(0.2)
        assert len(tags) == 413
        assert tags["DB100.TURNO2_ACT"] is True and tags["DB100.FEC_HOR_PLC.YEAR"] == 2026
        assert tags["DB102.PORCENTAJE_ON"] == 91.5 and tags["DB101.PORCENTAJE_ON"] == 0.0
        e = cliente.get("/planta/estado/I1A").json()["maquina"]
        assert e["estado"] == "EN MARCHA" and e["turno_activo"] == 2
        assert e["resumen"]["velocidad_principal"]["valor"] == 12.5
        assert e["resumen"]["horometro"]["valor"] == 1234.5
    finally:
        cliente.delete("/plcs/172.16.50.12")
        srv.stop()
        srv.destroy()


# ====================================================================== #
# Alta automática de los PLC del modelo de planta al arrancar
# ====================================================================== #
def test_los_plc_del_modelo_quedan_dados_de_alta_al_arrancar(tmp_path, monkeypatch):
    """
    Arranque de una instalación nueva, sin ningún PLC en la red: los 10
    S7-1200 del modelo (los que tienen IP) aparecen en GET /plcs sin llamar a
    nada, desconectados y reintentando; los S7-300 (sin IP) no. Al reiniciar
    siguen ahí, sin duplicarse.
    """
    from contextlib import contextmanager

    from fastapi.testclient import TestClient

    from app.config import settings as settings_mod
    from tests.conftest import API_KEY, esperar

    monkeypatch.setenv("PLC_DATOS_DIR", str(tmp_path / "datos"))
    monkeypatch.setenv("PLC_API_KEY", API_KEY)
    monkeypatch.setenv("PLC_PLANTA_AUTOALTA", "true")
    monkeypatch.setenv("PLC_S7_CONNECT_TIMEOUT", "0.3")
    monkeypatch.setenv("PLC_RECONNECT_INITIAL_DELAY", "0.2")
    monkeypatch.setenv("PLC_LOG_LEVEL", "CRITICAL")

    @contextmanager
    def servicio():
        settings_mod.get_settings.cache_clear()
        from app.main import app
        with TestClient(app) as c:
            c.headers.update({"X-API-Key": API_KEY})
            yield c
        settings_mod.get_settings.cache_clear()

    esperadas = {"172.16.50.10", "172.16.50.12", "172.16.50.14", "172.16.50.16", "172.16.50.20", "172.16.50.22",
                 "172.16.50.24", "172.16.50.26", "172.16.50.52", "172.16.50.58"}
    with servicio() as c:
        plcs = c.get("/plcs").json()["plcs"]
        assert {p["plc_id"] for p in plcs} == esperadas                  # ni R3A-PLC ni R4A-PLC (sin IP)
        assert all(p["transporte"] == "s7comm" and p["slot"] == 1 and not p["conectado"] for p in plcs)
        i1a = next(p for p in plcs if p["plc_id"] == "172.16.50.12")
        assert i1a["nombre"] == "I1A-PLC" and len(i1a["s7_tags"].splitlines()) == 413
        # No están en la red: cada uno queda reintentando por su cuenta, con el motivo a la vista.
        assert esperar(lambda: all(p["estado_conexion"] == "reconectando" and p["ultimo_error"] and p["reconexiones"] >= 2
                                   for p in c.get("/plcs").json()["plcs"]), timeout=15)
        r = c.get("/planta/resumen").json()
        assert sum(1 for p in r["plcs"] if p["dado_de_alta"]) == 10
        assert c.get("/planta/estado", params={"detalle": "false"}).json()["contadores"]["sin_comunicacion"] == 16
        # Se quita uno a mano, y a otro se le dice que no vuelva solo.
        assert c.delete("/plcs/172.16.50.12").status_code == 200
        assert c.delete("/plcs/172.16.50.16").status_code == 200
        assert c.put("/planta/plcs/I1B-PLC", json={"autoalta": False}).status_code == 200

    with servicio() as c:   # reinicio (p. ej. reconstruir el contenedor con el mismo volumen de datos)
        ids = [p["plc_id"] for p in c.get("/plcs").json()["plcs"]]
        assert len(ids) == len(set(ids)) == 9                             # los 8 guardados + I1A, que vuelve
        assert "172.16.50.12" in ids and "172.16.50.16" not in ids


def test_planta_guardada_por_una_version_anterior_recibe_las_listas(tmp_path):
    """
    `datos/planta.json` de una versión anterior: los PLC tenían sus tags
    «pendientes de offset». Al arrancar se completan con los del modelo
    inicial, sin tocar lo que el usuario hubiera configurado.
    """
    import json
    from pathlib import Path

    from app.core.planta import Planta

    inicial = Path(__file__).resolve().parents[1] / "app" / "config" / "planta_psi_tops.json"
    viejo = json.loads(inicial.read_text(encoding="utf-8"))
    viejo.pop("revision_plcs", None)
    for p in viejo["plcs"]:
        p["s7_tags"] = "# ESTADO_MAQUINA;DB_DATA.ESTADO_MAQUINA;<offset pendiente>;INT"
        p["dbs"] = {}
        p["tags_pendientes"] = 20
    # Tal cual estaban: el I1A con la única marca que tenía dirección y el resto pendiente;
    # el R3A con sus tres direcciones absolutas del Excel.
    por = {p["nombre"]: p for p in viejo["plcs"]}
    por["I1A-PLC"]["s7_tags"] = "TAG_29;%MD202;REAL\n\n# ESTADO_MAQUINA;DB_DATA.ESTADO_MAQUINA;<offset pendiente>;INT"
    por["R3A-PLC"]["s7_tags"] = "STATIC_2;%DB6.DBW10;INT\nSTATIC_17;%DB100.DBD242;REAL\nSTATIC_3;%DB6.DBD12;REAL"
    # Uno configurado a mano por el usuario (con su mapa de DB): no se toca.
    propio = next(p for p in viejo["plcs"] if p["nombre"] == "I2A-PLC")
    propio["s7_tags"], propio["dbs"] = "estado;DB23;44;INT", {"DB_DATA": 23}
    # Y otro con una dirección que no está en las listas nuevas: tampoco.
    por["R6A-PLC"]["s7_tags"] = "mio;DB999;0;INT"
    datos = tmp_path / "datos"
    datos.mkdir()
    (datos / "planta.json").write_text(json.dumps(viejo), encoding="utf-8")

    planta = Planta(datos, snapshot_fn=lambda *a, **k: {}, hosts_fn=lambda: {}, inicial=inicial)
    planta.cargar()
    por_nombre = {p.nombre: p for p in planta.modelo.plcs}
    assert len(por_nombre["I1A-PLC"].s7_tags.splitlines()) == 413 and por_nombre["I1A-PLC"].dbs["DB_DATA"] == 100
    assert len(por_nombre["R3A-PLC"].s7_tags.splitlines()) == 1037 and por_nombre["R1A-PLC"].dbs["TOT_HORAS"] == 107
    assert por_nombre["R6A-PLC"].s7_tags == "mio;DB999;0;INT"
    assert por_nombre["I2A-PLC"].s7_tags == "estado;DB23;44;INT" and por_nombre["I2A-PLC"].dbs == {"DB_DATA": 23}
    guardado = json.loads((datos / "planta.json").read_text(encoding="utf-8"))
    assert all(any(l and not l.startswith("#") for l in p["s7_tags"].splitlines()) for p in guardado["plcs"])
    assert len(planta.plcs_para_alta()) == 10        # los que tienen IP
    assert guardado["revision_plcs"] == planta.modelo.revision_plcs >= 1

    # Es de una sola vez: lo que el usuario cambie después no se vuelve a pisar al arrancar.
    planta.modelo.plc_logico("I1A-PLC").s7_tags = "estado;DB100;44;INT"
    planta.modelo.plc_logico("I1A-PLC").dbs = {}
    planta.guardar()
    otra = Planta(datos, snapshot_fn=lambda *a, **k: {}, hosts_fn=lambda: {}, inicial=inicial)
    otra.cargar()
    assert otra.modelo.plc_logico("I1A-PLC").s7_tags == "estado;DB100;44;INT"
