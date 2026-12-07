# -*- coding: utf-8 -*-
"""
Consultas del histórico (v1.6.0): series reducidas, resumen, producción
diaria, horas por turno y paradas.

Tres niveles, de abajo arriba:
  * las cuentas puras (`turnos`, `historico_calculo`);
  * el SQL de `HistoricoRepo`, EJECUTADO en un PostgreSQL de verdad
    (tests/bd_pg.py; si no hay ninguno a mano, esas pruebas se saltan);
  * `ConsultasHistorico` y sus endpoints sobre un día simulado cuyos
    totales se conocen de antemano (tests/datos_simulados.py).
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from pathlib import Path

import pytest

from app.core import historico_calculo as hc
from app.core import turnos as tu
from app.core.historico_consultas import ConsultasHistorico
from app.core.planta import Planta
from app.db.repositorios import HistoricoRepo, PlcVrRepo
from tests.bd_pg import BdPg
from tests.datos_simulados import DIA, TURNOS, dia_de_maquina

INICIAL = Path(__file__).resolve().parents[1] / "app" / "config" / "planta_psi_tops.json"
HORARIO = tu.horario_desde(TURNOS)


# ====================================================================== #
# Cuentas puras
# ====================================================================== #
def test_turnos_horario_limites_y_troceo():
    assert tu.a_hora("TOD#06:00:00") == time(6) and tu.a_hora("6:30") == time(6, 30)
    assert tu.a_hora(21_600_000) == time(6) and tu.a_hora("x") is None and tu.a_hora(True) is None
    # Un turno 00:00–00:00 es un turno sin programar: se descarta.
    assert tu.horario_desde({"T1": {"inicio": "06:00", "fin": "14:00"}, 2: ("00:00", "00:00")}) == {1: (time(6), time(14))}
    assert tu.como_texto(HORARIO)["T3"] == {"inicio": "22:00", "fin": "06:00"}
    assert tu.turno_de(datetime(2026, 12, 2, 5, 59), HORARIO) == 3 and tu.turno_de(datetime(2026, 12, 2, 6), HORARIO) == 1
    # El turno de noche cruza la medianoche: a las 02:00 empezó ayer.
    assert tu.limites(3, datetime(2026, 12, 2, 2), HORARIO) == (datetime(2026, 12, 1, 22), datetime(2026, 12, 2, 6))
    assert tu.limites(3, datetime(2026, 12, 2, 23), HORARIO) == (datetime(2026, 12, 2, 22), datetime(2026, 12, 3, 6))
    # El PLC dice «turno 2» unos segundos antes de las 14:00 del servidor: la ocurrencia más cercana.
    assert tu.limites(2, datetime(2026, 12, 2, 13, 59, 50), HORARIO)[0] == datetime(2026, 12, 2, 14)
    assert tu.limites(None, datetime(2026, 12, 2), HORARIO) is None and tu.limites(1, datetime(2026, 12, 2), {}) is None
    trozos = tu.trocear(datetime(2026, 12, 1, 13), datetime(2026, 12, 2, 7), HORARIO)
    assert [(n, a.hour, b.hour) for n, a, b in trozos] == [(1, 13, 14), (2, 14, 22), (3, 22, 6), (1, 6, 7)]
    assert tu.trocear(datetime(2026, 12, 1), datetime(2026, 12, 2), {}) == [(None, datetime(2026, 12, 1), datetime(2026, 12, 2))]


def test_fechas_e_intervalos():
    assert hc.a_fecha("2026-12-02T06:00:00") == datetime(2026, 12, 2, 6)
    assert hc.a_fecha("2026-12-02 06:00:00.1234567") == datetime(2026, 12, 2, 6, 0, 0, 123456)   # 7 decimales de SQL Server
    assert hc.a_fecha("2026-12-02") == datetime(2026, 12, 2) and hc.a_fecha("") is None
    assert hc.a_fecha("2026-12-02T06:00:00Z").tzinfo is None            # con zona → hora local, sin zona
    with pytest.raises(ValueError):
        hc.a_fecha("ayer")
    assert hc.iso(datetime(2026, 12, 2, 6, 0, 0, 999)) == "2026-12-02T06:00:00"
    assert hc.para_sql(datetime(2026, 12, 2, 6, 0, 0, 5000)) == "2026-12-02 06:00:00.005"
    # 24 h en 600 puntos → cubos de 5 min (288); 8 h → 1 min; 10 min → 1 s.
    assert hc.intervalo_bonito(86_400, 600) == 300 and hc.intervalo_bonito(28_800, 600) == 60
    assert hc.intervalo_bonito(600, 600) == 1 and hc.intervalo_bonito(86_400 * 400, 100) == 345_600


def test_tramos_de_estado_con_huecos():
    d, h = datetime(2026, 12, 1, 6), datetime(2026, 12, 1, 8)

    def ev(minuto, valor, previo=None, previa=None):
        return {"fecha_hora": d + timedelta(minutes=minuto), "valor": valor, "previo": previo,
                "previa": (d + timedelta(minutes=previa)) if previa is not None else None}
    # Antes del rango valía 1; a los 30 min pasa a 0; a los 40 vuelve a 1; última fila a los 119.
    eventos = [ev(0, 1), ev(30, 0, 1, 29), ev(40, 1, 0, 39), ev(119, 1, 1, 118)]
    tramos = hc.tramos_de_estado(hc.tramos_de_valor({"fecha_hora": d - timedelta(minutes=1), "valor": 1},
                                                    eventos, d, h, 180, 60))
    assert [(a.minute + 60 * (a.hour - 6), e) for a, _b, e in tramos] == [(0, "marcha"), (30, "detenida"), (40, "marcha")]
    r = hc.resumir(tramos, d, h)
    assert r["en_marcha_s"] == 110 * 60 and r["detenida_s"] == 600 and r["sin_datos_s"] == 0
    assert r["disponibilidad_pct"] == 91.67 and r["paradas"] == 1 and r["mas_larga_inicio"] == d + timedelta(minutes=30)
    # Con un hueco de 20 min sin filas (50 → 70): ese rato no es ni marcha ni parada.
    eventos = [ev(0, 1), ev(50, 1, 1, 49), ev(70, 1, 1, 50), ev(119, 1, 1, 118)]
    tramos = hc.tramos_de_estado(hc.tramos_de_valor(None, eventos, d, h, 180, 60))
    r = hc.resumir(tramos, d, h)
    assert r["en_marcha_s"] == (51 + 50) * 60 and r["sin_datos_s"] == 19 * 60 and r["paradas"] == 0
    # Sin ninguna lectura no se sabe nada: todo None, no ceros.
    r = hc.resumir([], d, h)
    assert r["en_marcha_s"] is None and r["disponibilidad_pct"] is None and r["paradas"] is None
    # Paradas cortas filtradas por duración mínima.
    assert hc.paradas_de([(d, d + timedelta(seconds=30), "detenida")], minimo_s=60) == []
    reparto = hc.repartir_por_turno([(datetime(2026, 12, 1, 13), datetime(2026, 12, 1, 15), "marcha")], HORARIO)
    assert reparto[1]["marcha"] == 3600 and reparto[2]["marcha"] == 3600
    assert hc.dias_entre(datetime(2026, 12, 1, 22), datetime(2026, 12, 3)) == [datetime(2026, 12, 1).date(),
                                                                              datetime(2026, 12, 2).date()]


# ====================================================================== #
# SQL de HistoricoRepo, ejecutado
# ====================================================================== #
def _f(h, m=0, s=0):
    return datetime(2026, 12, 1, h, m) + timedelta(seconds=s)


@pytest.mark.asyncio
async def test_sql_cubos_promedio_y_ultimo():
    bd = BdPg()
    bd.cargar([("M", "v", float(i), _f(6, 0, i)) for i in range(120)] + [("M", "otra", 99.0, _f(6, 0, 5)),
                                                                        ("X", "v", 99.0, _f(6, 0, 5)),
                                                                        ("M", "v", None, _f(6, 0, 7))])
    repo = HistoricoRepo(bd)
    filas = await repo.promedios("M", "v", "2026-12-01 06:00:00.000", "2026-12-01 06:01:59.000", 60)
    assert len(filas) == 2 and [f["n"] for f in filas] == [60, 60]
    assert filas[0]["valor"] == 29.5 and filas[0]["minimo"] == 0 and filas[0]["maximo"] == 59
    # El cubo es el número de intervalos desde el 1-1-2000: se reconstruye la hora «redonda».
    assert repo.ORIGEN + timedelta(seconds=int(filas[1]["cubo"]) * 60) == _f(6, 1)
    ult = await repo.ultimos("M", "v", "2026-12-01 06:00:00.000", "2026-12-01 06:01:59.000", 60)
    assert [f["valor"] for f in ult] == [59.0, 119.0] and ult[0]["n"] == 60 and ult[0]["minimo"] == 0
    # Cubos de 7 s: ninguna fila se pierde ni se cuenta dos veces.
    filas = await repo.promedios("M", "v", "2026-12-01 06:00:00.000", "2026-12-01 06:01:59.000", 7)
    assert sum(f["n"] for f in filas) == 120
    est = await repo.estadistica("M", "v", "2026-12-01 06:00:00.000", "2026-12-01 06:00:09.000")
    assert est["n"] == 10 and est["promedio"] == 4.5 and est["maximo"] == 9
    vacio = await repo.estadistica("M", "nada", "2026-12-01 06:00:00.000", "2026-12-01 07:00:00.000")
    assert not vacio["n"] and vacio["promedio"] is None
    en = await repo.estadistica_en_tramos("M", "v", [("2026-12-01 06:00:10.000", "2026-12-01 06:00:20.000"),
                                                    ("2026-12-01 06:01:00.000", "2026-12-01 06:01:05.000")])
    assert en["n"] == 15 and en["minimo"] == 10 and en["maximo"] == 64
    assert await repo.lecturas("M", "2026-12-01 06:00:00.000", "2026-12-01 07:00:00.000") == 122
    assert await repo.lecturas("M", "2026-12-01 06:00:00.000", "2026-12-01 07:00:00.000", ["v"]) == 121


@pytest.mark.asyncio
async def test_sql_eventos_anterior_e_incrementos_con_reinicio():
    bd = BdPg()
    estado = [(5, 50, 1), (6, 0, 1), (6, 1, 1), (6, 2, 0), (6, 3, 0), (6, 4, 1), (6, 30, 1), (6, 31, 1)]
    bd.cargar([("M", "estado_maquina", float(v), _f(h, m)) for h, m, v in estado])
    repo = HistoricoRepo(bd)
    d, h = "2026-12-01 06:00:00.000", "2026-12-01 07:00:00.000"
    ant = await repo.anterior("M", "estado_maquina", d)
    assert ant["valor"] == 1 and ant["fecha_hora"] == _f(5, 50)
    assert await repo.anterior("M", "estado_maquina", "2026-12-01 05:00:00.000") is None
    # Sin hueco: la primera, los cambios y la última.
    ev = await repo.eventos("M", "estado_maquina", d, h)
    assert [(e["fecha_hora"].minute, e["valor"]) for e in ev] == [(0, 1), (2, 0), (4, 1), (31, 1)]
    assert ev[0]["previo"] is None and ev[1]["previo"] == 1 and ev[1]["previa"] == _f(6, 1)
    # Con hueco de 3 min: aparece además la fila que llega tras 26 min sin lecturas.
    ev = await repo.eventos("M", "estado_maquina", d, h, hueco_s=180)
    assert [e["fecha_hora"].minute for e in ev] == [0, 2, 4, 30, 31] and ev[3]["previa"] == _f(6, 4)

    # Contador que sube, se REINICIA (cambio de turno), sufre un ajuste a la baja y sigue.
    contador = [(5, 59, 900), (6, 0, 1000), (6, 10, 1100), (6, 20, 0), (6, 30, 50), (6, 40, 45), (6, 50, 80)]
    bd.cargar([("M", "produccion_t1", float(v), _f(h_, m)) for h_, m, v in contador])
    bd.cargar([("M", "produccion_t2", 7.0, _f(6, 5)), ("M", "produccion_t2", 9.0, _f(6, 15)),
               ("M", "produccion_t1", 100.0, datetime(2026, 12, 2, 0, 5))])
    inc = await repo.incrementos_por_dia("M", ["produccion_t1", "produccion_t2"], d, "2026-12-02 01:00:00.000",
                                         "2026-12-01 05:00:00.000")
    por = {(str(f["dia"])[:10], f["variable"]): f["incremento"] for f in inc}
    # Cuenta lo que sube en (desde, hasta]: 900→1000 acaba justo en `desde` y es del rango anterior;
    # 1000→1100 (+100) →0 (reinicio: +0) →50 (+50) →45 (ajuste: +0) →80 (+35) = 185. Al día siguiente 80→100 = +20.
    assert por[("2026-12-01", "produccion_t1")] == 185 and por[("2026-12-02", "produccion_t1")] == 20
    assert por[("2026-12-01", "produccion_t2")] == 2            # la primera lectura no tiene con qué compararse
    # Dos rangos seguidos no se pisan: el incremento que acaba a las 06:00 es del de antes.
    antes = await repo.incrementos_por_dia("M", ["produccion_t1"], "2026-12-01 05:00:00.000", d, "2026-12-01 04:00:00.000")
    assert [f["incremento"] for f in antes] == [100]
    assert await repo.incrementos_por_dia("M", [], d, h, d) == []


@pytest.mark.asyncio
async def test_sql_almacenamiento_y_purga_por_lotes():
    bd = BdPg()
    bd.cargar([("M", "v", float(i), datetime(2026, 11, 1) + timedelta(hours=i)) for i in range(1000)])
    repo = PlcVrRepo(bd)
    alm = await repo.almacenamiento()
    assert alm["filas"] == 1000 and not alm["filas_estimadas"] and alm["filas_vr_maquina"] == 0
    # Tamaño real en disco (tabla + índices). PostgreSQL no tiene tope por edición: el límite es el disco.
    assert 50_000 < alm["bytes"] < 1_000_000 and alm["mb"] > 0 and alm["bd_mb"] > alm["mb"] and alm["limite_mb"] is None
    assert alm["primera"].startswith("2026-11-01") and alm["edicion"].startswith("PostgreSQL ")
    # Por encima del umbral no se cuenta fila a fila: se estima con MAX(id) − MIN(id) + 1.
    repo.CONTAR_EXACTO_HASTA = 500
    try:
        assert (await repo._filas_de("plc_vr")) == (1000, True)
    finally:
        del repo.CONTAR_EXACTO_HASTA
    assert (await repo.mas_antigua()) == datetime(2026, 11, 1)
    # Solo se tocan las `lote` más antiguas, y de ellas las anteriores a la fecha.
    assert await repo.purgar_lote("2026-11-02 00:00:00.000", 100) == 24
    assert await repo.purgar_lote("2026-11-02 00:00:00.000", 100) == 0
    assert await repo.purgar_lote("9999-12-31 00:00:00.000", 100) == 100 and bd.contar() == 876
    assert bd.filas("SELECT MIN(fecha_hora) FROM plc_vr")[0][0] == datetime(2026, 11, 6, 4)


# ====================================================================== #
# ConsultasHistorico sobre el día simulado
# ====================================================================== #
@pytest.fixture(scope="module")
def consultas(tmp_path_factory):
    bd = BdPg()
    bd.cargar(dia_de_maquina("I1A"))
    bd.cargar(dia_de_maquina("R1A", velocidad="vel_maquina", con_produccion=False,
                             hasta=DIA + timedelta(hours=12)))
    planta = Planta(tmp_path_factory.mktemp("planta"), lambda: {"plcs": {}, "tags": {}}, lambda: {}, inicial=INICIAL)
    planta.cargar()
    planta.modelo.parametros.turnos = TURNOS
    ahora = {"t": DIA + timedelta(days=1)}
    c = ConsultasHistorico(HistoricoRepo(bd), planta, latido_fn=lambda: 60.0, ahora_fn=lambda: ahora["t"])
    return c, bd, ahora


D0, D24 = "2026-12-01T00:00:00", "2026-12-02T00:00:00"


@pytest.mark.asyncio
async def test_serie_reducida_y_maquina_fuente(consultas):
    c, _bd, _ = consultas
    # 24 h de velocidad a 10 s (8 460 filas) en 600 puntos → cubos de 5 min.
    r = await c.serie(["I1A"], ["vel_salida", "vel_alimentacion"], D0, D24, 600, "promedio")
    assert r["desde"] == D0 and r["hasta"] == D24 and r["intervalo_s"] == 300 and len(r["series"]) == 2
    s = r["series"][0]
    assert (s["maquina"], s["maquina_datos"], s["variable"], s["unidad"]) == ("I1A", "I1A", "vel_salida", "m/min")
    assert s["total"] == 8460 and len(s["puntos"]) == 282 and s["motivo"] is None          # 288 cubos − 6 del hueco
    p = s["puntos"][0]
    assert p == {"t": "2026-12-01T00:00:00", "valor": p["valor"], "min": p["min"], "max": p["max"], "n": 30}
    assert p["min"] <= p["valor"] <= p["max"] and 11 <= p["valor"] <= 13
    assert "2026-12-01T02:10:00" not in {x["t"] for x in s["puntos"]}                      # sin datos: sin punto
    parada = next(x for x in s["puntos"] if x["t"] == "2026-12-01T09:05:00")
    assert parada["valor"] == 0 and parada["max"] == 0
    # I3A no tiene datos propios: lee de I1A, y se resuelve en el servidor.
    r3 = await c.serie(["I3A"], ["vel_salida"], D0, D24, 600, "promedio")
    s3 = r3["series"][0]
    assert s3["maquina"] == "I3A" and s3["maquina_datos"] == "I1A" and s3["puntos"] == s["puntos"]
    # `ultimo` devuelve el último valor de cada cubo; el límite de puntos se respeta siempre.
    r = await c.serie(["I1A"], ["vel_salida"], "2026-12-01T06:00:00", "2026-12-01T14:00:00", 2000, "ultimo")
    assert r["intervalo_s"] == 15 and len(r["series"][0]["puntos"]) <= 2000
    r = await c.serie(["I1A"], ["vel_salida"], D0, D24, 5, "promedio")
    assert r["intervalo_s"] == 21_600 and len(r["series"][0]["puntos"]) == 4
    # Variable sin lecturas / máquina que no existe: serie vacía con motivo, no un error.
    r = await c.serie(["I1A", "NOPE"], ["horometro"], D0, D24)
    assert all(s["puntos"] == [] and s["total"] == 0 and s["motivo"] for s in r["series"])
    for malo in ({"agregacion": "media"}, {"maquinas": []}, {"hasta": "2026-11-30T00:00:00"}, {"desde": ""}):
        args = {"maquinas": ["I1A"], "variables": ["vel_salida"], "desde": D0, "hasta": D24, **malo}
        with pytest.raises(ValueError):
            await c.serie(**args)


@pytest.mark.asyncio
async def test_serie_cambios_con_valor_inicial(consultas):
    c, _bd, _ = consultas
    r = await c.serie(["I1A"], ["estado_maquina"], "2026-12-01T08:00:00", "2026-12-01T20:00:00", 600, "cambios")
    s = r["series"][0]
    assert r["intervalo_s"] is None and r["agregacion"] == "cambios"
    # El primer punto es el valor que estaba vigente al empezar (la última lectura anterior a `desde`).
    assert s["puntos"][0] == {"t": "2026-12-01T08:00:00", "valor": 1.0, "inicial": True,
                              "vigente_desde": "2026-12-01T07:59:00"}
    assert [(p["t"][11:16], p["valor"]) for p in s["puntos"][1:]] == [
        ("09:00", 0.0), ("09:20", 1.0), ("13:00", 0.0), ("13:05", 1.0), ("18:30", 0.0), ("19:15", 1.0)]
    assert s["total"] == 721 and s["ultima_lectura"] == "2026-12-01T20:00:00" and not s["truncado"]
    # Con `hueco_s`, la interrupción de 02:00–02:30 sale como un punto sin datos.
    r = await c.serie(["I1A"], ["estado_maquina"], D0, "2026-12-01T06:00:00", 600, "cambios", hueco_s=180)
    pts = r["series"][0]["puntos"]
    assert [(p["t"][11:19], p["valor"]) for p in pts] == [("00:00:00", 1.0), ("02:00:00", None), ("02:30:00", 1.0)]
    assert pts[1]["sin_datos"] is True


@pytest.mark.asyncio
async def test_resumen_del_dia(consultas):
    c, _bd, _ = consultas
    r = await c.resumen(["I1A", "I3A", "R1A", "I2A", "NOPE"], D0, D24)
    assert r["desde"] == D0 and r["hasta"] == D24 and r["hueco_s"] == 180
    i1a, i3a, r1a, i2a, nope = r["maquinas"]
    # 24 h − 0,5 h sin datos − 70 min de paradas.
    assert i1a["horas"] == {"en_marcha": 22.33, "detenida": 1.17, "sin_datos": 0.5}
    assert i1a["disponibilidad_pct"] == 95.04 and i1a["lecturas"] == 19_862
    assert i1a["paradas"] == {"cantidad": 3, "mas_larga_s": 2700, "mas_larga_inicio": "2026-12-01T18:30:00"}
    v = i1a["velocidad"]
    assert v["variable"] == "vel_salida" and v["unidad"] == "m/min" and v["max"] == 13.0
    assert v["min_en_marcha"] == 11.0 and v["promedio"] < v["promedio_en_marcha"] < 12.1    # las paradas bajan el promedio
    # 12 m/min × los minutos en marcha de cada turno, con los tres reinicios de contador del día.
    assert i1a["produccion_m"] == 16_032.0 and i1a["motivo"] is None and i1a["motivos"] == {}
    assert {k: i3a[k] for k in ("horas", "produccion_m", "paradas")} == {k: i1a[k] for k in ("horas", "produccion_m", "paradas")}
    assert i3a["maquina"] == "I3A" and i3a["maquina_datos"] == "I1A"
    # Rompedora con 12 h de datos: la otra mitad del día es «sin datos»; no tiene contadores → null + motivo.
    assert r1a["horas"]["sin_datos"] == 12.5 and r1a["velocidad"]["variable"] == "vel_maquina"
    assert r1a["produccion_m"] is None and "contadores" in r1a["motivos"]["produccion_m"]
    # Máquina del modelo sin ninguna lectura, y máquina que no existe: todo null con su motivo. Nunca cero.
    for m in (i2a, nope):
        assert m["horas"]["en_marcha"] is None and m["disponibilidad_pct"] is None and m["produccion_m"] is None
        assert m["paradas"]["cantidad"] is None and m["velocidad"]["promedio"] is None and m["motivo"]
    assert "no está en el modelo" in nope["motivos"]["horas"] and "sin lecturas" in i2a["motivos"]["horas"]
    # Un turno: 8 h − 25 min de paradas; producción solo del contador de ese turno.
    t1 = (await c.resumen(["I1A"], "2026-12-01T06:00:00", "2026-12-01T14:00:00"))["maquinas"][0]
    assert t1["horas"] == {"en_marcha": 7.58, "detenida": 0.42, "sin_datos": 0.0} and t1["produccion_m"] == 5448.0
    assert t1["paradas"]["cantidad"] == 2
    # Paradas cortas fuera: solo la de 20 min.
    t1 = (await c.resumen(["I1A"], "2026-12-01T06:00:00", "2026-12-01T14:00:00", min_parada_s=600))["maquinas"][0]
    assert t1["paradas"] == {"cantidad": 1, "mas_larga_s": 1200, "mas_larga_inicio": "2026-12-01T09:00:00"}


@pytest.mark.asyncio
async def test_produccion_diaria_horas_turno_y_paradas(consultas):
    c, _bd, ahora = consultas
    prod = await c.produccion_diaria(["I1A", "R1A"], "2026-11-30T00:00:00", D24)
    assert prod == [
        {"fecha": "2026-11-30", "maquina": "I1A", "produccion_m": None, "motivo": "sin lecturas ese día"},
        {"fecha": "2026-12-01", "maquina": "I1A", "produccion_m": 16_032.0, "motivo": None},
        {"fecha": None, "maquina": "R1A", "produccion_m": None,
         "motivo": "la máquina no tiene contadores de producción en el modelo"}]
    horas = await c.horas_turno(["I1A", "I2A"], D0, D24)
    assert horas[:3] == [
        {"maquina": "I1A", "turno": 1, "en_marcha_h": 7.58, "detenida_h": 0.42, "motivo": None},
        {"maquina": "I1A", "turno": 2, "en_marcha_h": 7.25, "detenida_h": 0.75, "motivo": None},
        {"maquina": "I1A", "turno": 3, "en_marcha_h": 7.5, "detenida_h": 0.0, "motivo": None}]
    assert horas[3]["maquina"] == "I2A" and horas[3]["en_marcha_h"] is None and horas[3]["motivo"]
    par = await c.paradas(["I1A"], D0, D24)
    assert [(p["inicio"][11:16], p["fin"][11:16], p["duracion_s"], p["turno"]) for p in par] == [
        ("09:00", "09:20", 1200, 1), ("13:00", "13:05", 300, 1), ("18:30", "19:15", 2700, 2)]
    assert all(p["en_curso"] is False and p["motivo"] is None for p in par)
    assert [p["duracion_s"] for p in await c.paradas(["I1A"], D0, D24, min_s=1000)] == [1200, 2700]
    sin = await c.paradas(["I2A"], D0, D24)
    assert sin == [{"maquina": "I2A", "inicio": None, "fin": None, "duracion_s": None, "turno": None,
                    "en_curso": None, "motivo": "sin lecturas de estado_maquina en el rango"}]
    # A las 19:00 la tercera parada sigue abierta: llega hasta «ahora» y se marca en curso.
    ahora["t"] = DIA + timedelta(hours=19)
    try:
        par = await c.paradas(["I1A"], D0, D24)
        assert par[-1]["inicio"][11:16] == "18:30" and par[-1]["fin"][11:16] == "19:00" and par[-1]["en_curso"] is True
        mes = await c.totales_mes()
        assert mes["I1A"]["desde"] == "2026-12-01T00:00:00" and mes["I1A"]["horas"]["detenida"] == 0.92
        assert mes["I4A"] is mes["I1A"] and mes["R4A"]["horas"]["en_marcha"] is None and mes["R4A"]["motivos"]["horas"]
    finally:
        ahora["t"] = DIA + timedelta(days=1)


# ====================================================================== #
# Endpoints
# ====================================================================== #
def test_endpoints_del_historico(cliente):
    # Sin base de datos configurada: 503 con el motivo, no un 500.
    r = cliente.get("/historico/serie", params={"maquina": "I1A", "variable": "vel_salida", "desde": D0})
    assert r.status_code == 503 and "POST /db/conexion" in r.json()["detail"]

    bd = BdPg()
    bd.cargar(dia_de_maquina("I1A"))
    estado = cliente.app.state
    estado.planta.modelo.parametros.turnos = TURNOS
    estado.consultas = ConsultasHistorico(HistoricoRepo(bd), estado.planta, latido_fn=lambda: 60.0,
                                          ahora_fn=lambda: DIA + timedelta(days=1))

    r = cliente.get("/historico/serie", params={"maquina": ["I1A", "I3A"], "variable": "vel_salida,vel_alimentacion",
                                                "desde": D0, "hasta": D24})
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["intervalo_s"] == 300 and len(cuerpo["series"]) == 4
    assert {(s["maquina"], s["maquina_datos"]) for s in cuerpo["series"]} == {("I1A", "I1A"), ("I3A", "I1A")}
    assert set(cuerpo["series"][0]["puntos"][0]) == {"t", "valor", "min", "max", "n"}
    r = cliente.get("/historico/serie", params={"maquina": "I1A", "variable": "estado_maquina", "desde": D0,
                                                "hasta": D24, "agregacion": "cambios"}).json()
    assert len(r["series"][0]["puntos"]) == 7
    assert cliente.get("/historico/serie", params={"maquina": "I1A", "variable": "v", "desde": D0, "hasta": D24,
                                                   "agregacion": "x"}).status_code == 400
    assert cliente.get("/historico/serie", params={"maquina": "I1A", "variable": "v", "desde": D0,
                                                   "puntos": 5000}).status_code == 422
    assert cliente.get("/historico/serie", params={"maquina": "I1A", "variable": "v"}).status_code == 422   # falta desde

    r = cliente.get("/historico/resumen", params={"maquina": "I1A", "desde": D0, "hasta": D24}).json()
    assert r["maquinas"][0]["disponibilidad_pct"] == 95.04 and r["maquinas"][0]["produccion_m"] == 16_032.0
    # Sin `maquina`: todas las del modelo que tienen PLC (16), cada una con sus null y motivos.
    todas = cliente.get("/historico/resumen", params={"desde": D0, "hasta": D24}).json()["maquinas"]
    assert len(todas) == 16 and sum(1 for m in todas if m["horas"]["en_marcha"] is not None) == 4    # I1A, I3A, I3B, I4A
    r = cliente.get("/historico/produccion-diaria", params={"maquina": "I1A", "desde": D0, "hasta": D24}).json()
    assert r == [{"fecha": "2026-12-01", "maquina": "I1A", "produccion_m": 16_032.0, "motivo": None}]
    r = cliente.get("/historico/horas-turno", params={"maquina": "I1A", "desde": D0, "hasta": D24}).json()
    assert [(x["turno"], x["en_marcha_h"]) for x in r] == [(1, 7.58), (2, 7.25), (3, 7.5)]
    r = cliente.get("/historico/paradas", params={"maquina": "I1A", "desde": D0, "hasta": D24, "min_s": 600}).json()
    assert [x["duracion_s"] for x in r] == [1200, 2700] and r[0]["turno"] == 1
    assert cliente.get("/historico/paradas", params={"desde": D24, "hasta": D0}).status_code == 400
    # Todo eso ha sido SQL ejecutado de verdad en PostgreSQL, sin restos de T-SQL.
    assert len(bd.sql) > 50 and not any("dbo." in s or "DATEDIFF" in s or " TOP " in s for s in bd.sql)
