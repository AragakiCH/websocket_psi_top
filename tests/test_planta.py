# -*- coding: utf-8 -*-
"""Modelo de planta: importación del Excel, resolución de tags y estado vivo."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.core.planta import (
    DETENIDA,
    EN_MARCHA,
    SIN_COMUNICACION,
    SIN_ORIGEN,
    ModeloPlanta,
    Planta,
    normalizar_tag,
    ultimo_tramo,
)
from app.core.planta_importador import (
    codigo_maquina,
    importar_excel,
    resumen_importacion,
    turno_de_fuente,
    variable_canonica,
)

RAIZ = Path(__file__).resolve().parents[1]
EXCEL = RAIZ / "docs" / "planta" / "Equivalencias_TIA_PSI_TOPS_Final.xlsx"
INICIAL = RAIZ / "app" / "config" / "planta_psi_tops.json"


def test_utilidades_de_nombres():
    assert codigo_maquina("Integrado 1A") == "I1A" and codigo_maquina("Rompedora 3B") == "R3B"
    assert variable_canonica('"Bloque de datos_2".PRODUCCION_TURNO2') == "produccion_t2"
    assert variable_canonica("TOT_HORAS.TOT_HORAS[3]") == "horas_detenida_t2"
    assert variable_canonica("TOT_HORAS.TOT_HORAS[4]") == "horas_marcha_t3"
    assert variable_canonica("DB6.STATIC_2") == "estado_maquina" and variable_canonica("TAG_29") == "vel_alimentacion"
    assert variable_canonica("DB_TOT_TURNO3.PORCENTAJE_ON") == "disponibilidad_t3"
    assert turno_de_fuente("Fuente T2 del mismo campo", "x") == 2
    assert turno_de_fuente("", '"Bloque de datos_2".TRABAJO_3') == 3
    assert turno_de_fuente("", "TOT_HORAS.TOT_HORAS[5]") == 3
    assert normalizar_tag('"Bloque de datos_1".PV_VEL_HSC2') == "bloque_de_datos_1.pv_vel_hsc2"
    assert normalizar_tag("TOT_HORAS.TOT_HORAS[0]") == normalizar_tag("TOT_HORAS.TOT_HORAS_0")
    assert ultimo_tramo('"Bloque de datos_1".PV_VEL_HSC2') == "PV_VEL_HSC2"


@pytest.mark.skipif(not EXCEL.is_file(), reason="falta el Excel de equivalencias")
def test_importar_excel_estructura():
    m = importar_excel(EXCEL, EXCEL.name)
    r = resumen_importacion(m)
    assert r["maquinas"] == 25 and r["con_origen"] == 16 and r["plcs"] == 12 and r["lineas"] == 6
    ModeloPlanta.model_validate(m)
    Planta._validar_coherencia(ModeloPlanta.model_validate(m))
    codigos = [x["codigo"] for x in m["maquinas"]]
    assert codigos[:5] == ["R1A", "R1B", "R1C", "I1A", "I1B"]          # orden de la Vista de Planta
    i3a = next(x for x in m["maquinas"] if x["codigo"] == "I3A")
    assert i3a["plc"] == "I1A-PLC" and i3a["maquina_fuente"] == "I1A"
    r1c = next(x for x in m["maquinas"] if x["codigo"] == "R1C")
    assert r1c["plc"] == "" and r1c["asignacion"] == "Sin asignación"
    i1a = next(x for x in m["maquinas"] if x["codigo"] == "I1A")
    d10 = next(g for g in i1a["grupos"] if g["codigo"] == "D10")
    prod = d10["campos"][0]
    assert prod["tipo"] == "turno" and [f["turno"] for f in prod["fuentes"]] == [1, 2, 3] and prod["rol"] == "produccion_turno"
    horas = d10["campos"][1]
    assert horas["factor"] == pytest.approx(1 / 60, rel=1e-3) and horas["conversion"].startswith("min")
    d14 = next(g for g in i1a["grupos"] if g["codigo"] == "D14")
    assert d14["campos"][0]["formato"] == "hh:mm"
    r3a = next(x for x in m["maquinas"] if x["codigo"] == "R3A")
    assert {v["tag"] for v in r3a["variables"]} == {"DB6.STATIC_2", "DB100.STATIC_17", "DB6.STATIC_3"}
    plc_r3a = next(p for p in m["plcs"] if p["nombre"] == "R3A-PLC")
    assert plc_r3a["slot"] == 2 and plc_r3a["host"] == "" and "PROFIBUS" in plc_r3a["observacion"]
    assert "STATIC_2;%DB6.DBW10;INT" in plc_r3a["s7_tags"]
    plc_i1a = next(p for p in m["plcs"] if p["nombre"] == "I1A-PLC")
    assert plc_i1a["host"] == "172.16.50.12" and "TAG_29;%MD202;REAL" in plc_i1a["s7_tags"]
    ind = {c["codigo"]: c for c in m["vista_planta"]["indicadores"]}
    assert ind["turno_actual"]["tipo"] == "turno_indicador" and ind["cabecera_linea_1"]["ref"] == "1"
    assert set(m["vista_planta"]["tarjetas"]) == set(codigos)
    assert m["parametros"]["turno_planta_plc"] == "I1A-PLC"


# ---------------------------------------------------------------------- #
# Estado vivo con un snapshot sintético
# ---------------------------------------------------------------------- #
def _snapshot(ahora=None, **plcs):
    """plcs: plc_id -> {"conectado": bool, "sin_actividad_s": float, "tags": {full_name: value}}"""
    ahora = ahora or datetime.now(timezone.utc)
    out = {"plcs": {}, "tags": {}}
    for pid, info in plcs.items():
        out["plcs"][pid] = {"conectado": info.get("conectado", True), "estado": "conectado",
                            "sin_actividad_s": info.get("sin_actividad_s", 0.2)}
        for tag, value in info.get("tags", {}).items():
            ts = info.get("timestamp") or ahora.isoformat()
            out["tags"][f"{pid}|{tag}"] = {"plc": pid, "tag": tag, "value": value, "type": "x", "timestamp": ts}
    return out


@pytest.fixture()
def planta(tmp_path):
    estado = {"snap": _snapshot()}
    p = Planta(tmp_path, lambda: estado["snap"], lambda: {}, inicial=INICIAL)
    p.cargar()
    assert len(p.modelo.maquinas) == 25
    p.modelo.parametros.antiguedad_max_s = 10
    # Como en la instalación real: el PLC lógico lleva el mapa DB simbólico → número
    # para los nombres repetidos en varios DB (PORCENTAJE_ON está en DB_TOT_TURNO1/2/3).
    p.modelo.plc_logico("I1A-PLC").dbs = {"DB_TOT_TURNO1": 11, "DB_TOT_TURNO2": 12, "DB_TOT_TURNO3": 13, "DB_DATA": 5}
    return p, estado


def _tags_i1a(estado=1, turno=2, vel=12.5, alim=10.0, prod=(100, 200, 300), trabajo=(30, 90, 0)):
    return {
        "DB5.ESTADO_MAQUINA": estado, "DB1.PV_VEL_HSC2": vel, "M.TAG_29": alim, "DB1.PV_CONTADOR2": 4321,
        "DB2.PRODUCCION_TURNO1": prod[0], "DB2.PRODUCCION_TURNO2": prod[1], "DB2.PRODUCCION_TURNO3": prod[2],
        "DB2.TRABAJO_1": trabajo[0], "DB2.TRABAJO_2": trabajo[1], "DB2.TRABAJO_3": trabajo[2],
        "DB2.PAUSA_1": 0, "DB2.PAUSA_2": 30, "DB2.PAUSA_3": 0,
        "DB5.TURNO1_ACT": turno == 1, "DB5.TURNO2_ACT": turno == 2, "DB5.TURNO3_ACT": turno == 3,
        "DB5.TURNO1_INI": "06:00:00", "DB5.TURNO1_FIN": "14:00:00",
        "DB7.HOROMETRO_ON": 1234.5, "DB11.PORCENTAJE_ON": 80.0, "DB12.PORCENTAJE_ON": 91.5, "DB13.PORCENTAJE_ON": 0.0,
    }


def test_estado_planta_resuelve_tags_turno_y_conversiones(planta):
    p, estado = planta
    estado["snap"] = _snapshot(**{"172.16.50.12": {"tags": _tags_i1a()},
                                  "172.16.50.10": {"conectado": False, "tags": {}}})
    s = p.estado()
    assert s["type"] == "planta" and [ln["codigo"] for ln in s["lineas"]] == ["1", "2", "3", "4", "5", "6"]
    l1 = s["lineas"][0]
    assert [m["codigo"] for m in l1["maquinas"]] == ["R1A", "R1B", "R1C", "I1A", "I1B"]
    por = {m["codigo"]: m for ln in s["lineas"] for m in ln["maquinas"]}

    i1a = por["I1A"]
    assert i1a["estado"] == EN_MARCHA and i1a["turno_activo"] == 2 and i1a["turno"]["origen"] == "maquina"
    assert i1a["comunicacion"]["valida"] and i1a["plc_id"] == "172.16.50.12"
    vel = next(c for g in i1a["grupos"] if g["codigo"] == "D07" for c in g["campos"] if c["tipo"] == "tag")
    assert vel["valor"] == 12.5 and vel["texto"] == "12.5 m/min" and vel["calidad"] == "ok"
    assert vel["fuente"]["tag_backend"] == "DB1.PV_VEL_HSC2" and vel["fuente"]["resuelto"] == "nombre"
    alim = next(c for g in i1a["grupos"] if g["codigo"] == "D08" for c in g["campos"] if c["tipo"] == "tag")
    assert alim["valor"] == 10.0 and alim["fuente"]["tag_backend"] == "M.TAG_29"
    d10 = next(g for g in i1a["grupos"] if g["codigo"] == "D10")["campos"]
    assert d10[0]["valor"] == 200 and d10[0]["por_turno"] == {"T1": 100, "T2": 200, "T3": 300} and d10[0]["turno"] == 2
    assert d10[1]["valor"] == 1.5 and d10[1]["texto"] == "1.50 h"          # 90 min → 1.5 h
    assert d10[2]["valor"] == 0.5
    d14 = next(g for g in i1a["grupos"] if g["codigo"] == "D14")["campos"]
    assert d14[0]["valor"] == "06:00" and d14[0]["texto"] == "06:00"
    d16 = next(g for g in i1a["grupos"] if g["codigo"] == "D16")["campos"][0]
    assert d16["valor"] == 91.5 and d16["texto"] == "91.5 %" and d16["fuentes"]["T2"]["resuelto"] == "db_simbolico"
    est = next(c for g in i1a["grupos"] if g["codigo"] == "D02" for c in g["campos"])
    assert est["fuente"]["resuelto"] == "db_simbolico" and est["fuente"]["tag_backend"] == "DB5.ESTADO_MAQUINA"
    rel = next(c for g in i1a["grupos"] if g["codigo"] == "D08" for c in g["campos"] if c["tipo"] == "calculado")
    assert rel["calculo"] == "relacion_salida_alimentacion" and rel["valor"] == 1.25
    ini = next(c for g in i1a["grupos"] if g["codigo"] == "D03" for c in g["campos"])
    assert ini["calculo"] == "inicio_estado" and ini["valor"] == i1a["estado_desde"]
    assert i1a["resumen"]["produccion_turno"]["valor"] == 200

    # Origen compartido: I3A lee los mismos tags de I1A-PLC.
    i3a = por["I3A"]
    assert i3a["estado"] == EN_MARCHA and i3a["maquina_fuente"] == "I1A" and i3a["resumen"]["produccion_turno"]["valor"] == 200
    # Sin PLC en el modelo → SIN ORIGEN; PLC desconectado → SIN COMUNICACIÓN; PLC no dado de alta → SIN COMUNICACIÓN.
    assert por["R1C"]["estado"] == SIN_ORIGEN and por["R1C"]["comunicacion"]["motivo"] == "sin PLC asignado"
    assert por["R1A"]["estado"] == SIN_COMUNICACION and "desconectado" in por["R1A"]["motivo"]
    assert por["R1B"]["estado"] == SIN_COMUNICACION and "no dado de alta" in por["R1B"]["motivo"]
    # Tarjeta de planta de I1A: estado + producción
    tarjeta = {c["codigo"]: c for c in i1a["tarjeta"]}
    assert any(c["valor"] == EN_MARCHA for c in tarjeta.values())

    # Contadores e indicadores de planta
    c = s["contadores"]
    assert c["maquinas"] == 25 and c["sin_origen"] == 9 and c["en_marcha"] == 4 and c["detenidas"] == 0
    assert c["sin_comunicacion"] == 12
    ind = {i["codigo"]: i for i in s["indicadores"]}
    assert ind["turno_actual"]["valor"] == "T2" and ind["contador_en_marcha"]["valor"] == 4
    assert ind["contador_sin_comunicacion"]["valor"] == 12
    # Producción del turno: I1A + I3A + I3B + I4A (todos de I1A-PLC) = 4 × 200
    assert ind["produccion_turno_planta"]["valor"] == 800 and ind["produccion_turno_planta"]["cobertura"] == "4/8"
    assert ind["horas_planta"]["valor"]["en_marcha"] == 6.0           # 4 × 1.5 h
    assert l1["cabecera"]["texto"] == "3 rompedoras · 2 integrados" and l1["cabecera"]["produccion_turno"]["valor"] == 200

    # Una sola máquina
    sola = p.estado("i1a")
    assert sola["maquina"]["codigo"] == "I1A"
    with pytest.raises(KeyError):
        p.estado("no_existe")


def test_estado_detenida_antiguedad_y_polaridad(planta):
    p, estado = planta
    # DETENIDA con valor 0; luego dato viejo → SIN COMUNICACIÓN; polaridad invertida → EN MARCHA.
    estado["snap"] = _snapshot(**{"172.16.50.12": {"tags": _tags_i1a(estado=0)}})
    s = p.estado("I1A")["maquina"]
    assert s["estado"] == DETENIDA
    estado["snap"] = _snapshot(**{"172.16.50.12": {"sin_actividad_s": 60, "tags": _tags_i1a(estado=0)}})
    s = p.estado("I1A")["maquina"]
    assert s["estado"] == SIN_COMUNICACION and "60 s" in s["motivo"]
    estado["snap"] = _snapshot(**{"172.16.50.12": {"tags": _tags_i1a(estado=0)}})
    p.modelo.parametros.estado_marcha_valor = 0
    assert p.estado("I1A")["maquina"]["estado"] == EN_MARCHA
    # Memoria de estado_desde persiste entre instancias
    p._guardar_memoria(forzar=True)
    otra = Planta(p.ruta.parent, lambda: estado["snap"], lambda: {}, inicial=INICIAL)
    otra.cargar()
    assert otra._estado_desde.get("I1A") == p._estado_desde.get("I1A")


def test_historizar_y_catalogo(planta):
    p, estado = planta
    estado["snap"] = _snapshot(**{"172.16.50.12": {"tags": _tags_i1a()}})
    tags = p.tags_para_historizar()
    # I1A-PLC: una entrada por variable resuelta o no, pero NUNCA duplicada para I3A/I3B/I4A.
    i1a = [t for t in tags if t["plc_id"] == "172.16.50.12"]
    assert all(t["maquina"] == "I1A" for t in i1a) and len(i1a) == 29
    assert any(t["tag"] == "M.TAG_29" and t["variable"] == "vel_alimentacion" for t in i1a)
    assert any(t["tag"] == "DB2.TRABAJO_1" and t["variable"] == "horas_marcha_t1" for t in i1a)
    maquinas, variables = p.catalogo_bd()
    assert len(maquinas) == 25 and maquinas[0]["codigo"] == "R1A" and maquinas[0]["orden"] == 1
    assert next(m for m in maquinas if m["codigo"] == "I3A")["maquina_fuente"] == "I1A"
    assert len(variables) == 296 and all(v["codigo_maquina"] for v in variables)
    altas = p.plcs_para_alta()
    assert len(altas) == 10 and all(a["transporte"] == "s7comm" for a in altas)   # los dos S7-300 sin host quedan fuera
    assert p.resumen()["maquinas"] == 25


def test_reemplazar_valida(planta):
    p, _ = planta
    datos = json.loads(INICIAL.read_text(encoding="utf-8"))
    datos["maquinas"][0]["plc"] = "NO-EXISTE"
    with pytest.raises(ValueError):
        p.reemplazar(datos)
    datos = json.loads(INICIAL.read_text(encoding="utf-8"))
    datos["maquinas"][0]["grupos"][0]["campos"][0]["tipo"] = "raro"
    with pytest.raises(ValueError):
        p.reemplazar(datos)


# ---------------------------------------------------------------------- #
# Los PLC del modelo inicial con sus tags de TIA (docs/planta/*_planta.json)
# ---------------------------------------------------------------------- #
def test_modelo_inicial_trae_los_tags_de_cada_plc():
    import json
    from pathlib import Path

    from app.core.planta_importador import (
        aplicar_plcs_tia,
        leer_plcs_tia,
        sin_resolver,
        tags_del_modelo,
    )
    from app.drivers.s7comm_driver import parsear_tags

    raiz = Path(__file__).resolve().parents[1]
    modelo = json.loads((raiz / "app" / "config" / "planta_psi_tops.json").read_text(encoding="utf-8"))
    carpeta = raiz / "docs" / "planta"
    ficheros = leer_plcs_tia(carpeta)
    assert set(ficheros) == {p["nombre"] for p in modelo["plcs"]} and len(ficheros) == 12
    for p in modelo["plcs"]:
        tags = parsear_tags(p["s7_tags"])                       # la lista entera es válida…
        assert len(tags) > 300 and p["dbs"], p["nombre"]
        assert tags_del_modelo(modelo, p["nombre"])              # …las máquinas esperan algo de él…
        assert sin_resolver(modelo, p["nombre"], p["s7_tags"], p["dbs"]) == [], p["nombre"]   # …y todo casa
        assert p["tags_pendientes"] == 0
        assert p["s7_tags"] == ficheros[p["nombre"]]["s7_tags"] and p["dbs"] == ficheros[p["nombre"]]["dbs"]
    # Los S7-1200 llevan su IP; los dos S7-300 por PROFIBUS, aún no (slot 2).
    sin_ip = sorted(p["nombre"] for p in modelo["plcs"] if not p["host"])
    assert sin_ip == ["R3A-PLC", "R4A-PLC"] and all(p["slot"] == 2 for p in modelo["plcs"] if not p["host"])
    # Volver a aplicar los ficheros no cambia nada (el modelo inicial está al día).
    copia = json.loads(json.dumps(modelo))
    assert len(aplicar_plcs_tia(copia, carpeta)) == 12 and copia == modelo


def test_id_backend_de_un_plc_logico():
    from app.core.planta import PlcLogico
    assert PlcLogico(nombre="I1A-PLC", host="172.16.50.12").id_backend() == "172.16.50.12"
    assert PlcLogico(nombre="I1A-PLC", host="172.16.50.12", plc_id="linea1").id_backend() == "linea1"
    # Dirección completa (puerto propio, pasarela): el id es el nombre del PLC lógico, no la URL.
    assert PlcLogico(nombre="R3A-PLC", host="s7://10.0.0.5:1102/0/2").id_backend() == "R3A-PLC"
    assert PlcLogico(nombre="R3A-PLC").id_backend() == ""


def test_herramienta_plcs_tia_generar(tmp_path):
    import importlib.util
    import json
    import shutil
    from pathlib import Path

    pytest.importorskip("pypdf")
    raiz = Path(__file__).resolve().parents[1]
    pdf = raiz / "docs" / "planta" / "I1A-PLC_DBs_TIA.pdf"
    if not pdf.exists():
        pytest.skip("sin el PDF de ejemplo")
    spec = importlib.util.spec_from_file_location("plcs_tia", raiz / "tools" / "plcs_tia.py")
    herramienta = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(herramienta)
    origen = tmp_path / "pdfs"
    origen.mkdir()
    shutil.copy(pdf, origen / "I1A-PLC_172.16.50.12.pdf")
    modelo = json.loads((raiz / "app" / "config" / "planta_psi_tops.json").read_text(encoding="utf-8"))
    assert herramienta.generar(origen, tmp_path / "salida", modelo) == 0
    nuevo = json.loads((tmp_path / "salida" / "I1A-PLC_planta.json").read_text(encoding="utf-8"))
    guardado = json.loads((raiz / "docs" / "planta" / "I1A-PLC_planta.json").read_text(encoding="utf-8"))
    assert nuevo["host"] == "172.16.50.12" and nuevo["slot"] == 1
    assert nuevo["s7_tags"] == guardado["s7_tags"] and nuevo["dbs"] == guardado["dbs"]
    alta = json.loads((tmp_path / "salida" / "I1A-PLC_alta_s7comm.json").read_text(encoding="utf-8"))
    assert alta["host"] == "172.16.50.12" and alta["nombre"] == "I1A-PLC" and alta["transporte"] == "s7comm"
    assert herramienta._nombre_plc(Path("R3A-PLC [CPU 313C-2 DP].pdf")) == "R3A-PLC"
    assert herramienta._nombre_plc(Path("REGISTRADORES_TOPS [CPU 313C-2 DP].pdf")) == "REGISTRADORES_TOPS"
