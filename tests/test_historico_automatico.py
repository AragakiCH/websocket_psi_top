# -*- coding: utf-8 -*-
"""
v1.6.0 · lo que no son consultas:

  * la capa AUTOMÁTICA del historizador (variables del modelo de planta, con
    cadencia por clase) y su convivencia con el grabado manual;
  * la retención (purga por edad y por tamaño) y el informe de almacenamiento;
  * GET /planta/historizar (solo lectura);
  * los cálculos del detalle que salían «pendiente» y turno.inicio / turno.fin;
  * las sesiones de usuario (token).
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import pytest

from app.core import historizador as mod_historizador
from app.core.historizador import Historizador
from app.core.planta import Planta, calculo_por_nombre, clase_de_variable
from app.core.sesiones import Sesiones, token_de_cabecera
from tests.conftest import API_KEY
from tests.test_db_y_historico import ManagerFalso, RepoFalso, TurnosFalso, UsuariosFalso
from tests.test_planta import INICIAL, _snapshot, _tags_i1a

PLC = "172.16.50.12"
MODELO = [
    {"plc_id": PLC, "tag": "DB5.ESTADO_MAQUINA", "maquina": "I1A", "variable": "estado_maquina", "unidad": "",
     "clase": "estado"},
    {"plc_id": PLC, "tag": "DB5.TURNO1_ACT", "maquina": "I1A", "variable": "turno1_activo", "unidad": "", "clase": "turno"},
    {"plc_id": PLC, "tag": "DB1.PV_VEL_HSC2", "maquina": "I1A", "variable": "vel_salida", "unidad": "m/min",
     "clase": "velocidad"},
    {"plc_id": PLC, "tag": "DB2.PRODUCCION_TURNO1", "maquina": "I1A", "variable": "produccion_t1", "unidad": "m",
     "clase": "contador"},
    {"plc_id": "172.16.50.22", "tag": "DB1.VEL", "maquina": "I1B", "variable": "vel_salida", "unidad": "m/min",
     "clase": "velocidad"},
]
E0 = 1_800_000_000          # epoch múltiplo de 60: los muestreos caen en «segundos redondos»


class Reloj:
    """Sustituye a `time` dentro del historizador: el tiempo avanza cuando la prueba lo dice."""

    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t

    def time(self) -> float:
        return E0 + (self.t - 1000.0)


def _msg(tag, valor, plc=PLC):
    return {"timestamp": "2026-12-02T15:00:00+00:00", "plc": plc, "tag": tag, "value": valor, "type": "x",
            "source_ts": "2026-12-02T15:00:00.250+00:00"}


def _historizador(tmp_path, monkeypatch, en_linea=None, snapshot=None, **kw):
    reloj = Reloj()
    monkeypatch.setattr(mod_historizador, "time", reloj)
    manager, repo = ManagerFalso(), RepoFalso()
    salud = {"plcs": {PLC, "172.16.50.22"} if en_linea is None else set(en_linea)}
    h = Historizador(tmp_path, manager, repo, TurnosFalso(), UsuariosFalso(), fuente_auto_fn=lambda: MODELO,
                     salud_fn=lambda: set(salud["plcs"]), snapshot_fn=snapshot, **kw)
    manager.registrar_observador(h._observar)
    return h, manager, reloj, salud

def _tic(h, reloj, segundos):
    """Avanza el reloj hasta `segundos` desde el inicio, dando un tic por segundo. Devuelve las filas nuevas."""
    antes = len(h._cola)
    while reloj.t - 1000.0 < segundos:
        reloj.t += 1.0
        h._tic_automatico(reloj.time())
    return list(h._cola)[antes:]


def _de(filas, variable, maquina="I1A"):
    return [f for f in filas if f["variable"] == variable and f["maquina"] == maquina]


# ====================================================================== #
# Capa automática
# ====================================================================== #
def test_clases_del_modelo():
    assert clase_de_variable("estado_maquina", "", "INT") == "estado"
    assert clase_de_variable("turno2_activo", "", "BOOL") == "turno"
    assert clase_de_variable("vel_alimentacion", "m/min", "REAL") == "velocidad"
    assert clase_de_variable("horometro", "h", "REAL") == "contador"
    assert clase_de_variable("produccion_t1", "m", "DINT") == "contador"
    assert clase_de_variable("turno1_inicio", "", "TIME_OF_DAY") is None        # no es un número: no se guarda


def test_automatico_cadencia_por_clase(tmp_path, monkeypatch):
    h, manager, reloj, _ = _historizador(tmp_path, monkeypatch)
    h._refrescar_automatico()
    assert h.estado()["automatico"]["por_clase"] == {"estado": 1, "turno": 1, "velocidad": 2, "contador": 1}
    # 2 velocidades a 10 s + 1 estado y 1 contador a 60 s (latido / muestreo) + 1 turno cada hora.
    assert h.estado()["automatico"]["filas_dia_max"] == 2 * 8640 + 1440 + 1440 + 24
    for tag, valor in (("DB5.ESTADO_MAQUINA", 1), ("DB5.TURNO1_ACT", True), ("DB1.PV_VEL_HSC2", 12.5),
                       ("DB2.PRODUCCION_TURNO1", 100)):
        manager.emitir(_msg(tag, valor))
    # Estado y turno se guardan «al cambiar»: el primer valor se escribe en cuanto llega, con la hora del PLC.
    assert [(f["variable"], f["valor"]) for f in h._cola] == [("estado_maquina", 1.0), ("turno1_activo", 1.0)]
    assert h._cola[0]["fecha_hora"].endswith(":00:00.250") and h._cola[0]["id_usuario"] is None
    assert h._cola[0]["tag_plc"] is None                      # sin VR_maquina por defecto: la mitad de espacio

    # Primer minuto: velocidad en los segundos 10, 20…60; el contador solo en el 60.
    filas = _tic(h, reloj, 60)
    assert len(_de(filas, "vel_salida")) == 6 and len(_de(filas, "produccion_t1")) == 1
    assert [f["fecha_hora"][17:19] for f in _de(filas, "vel_salida")] == ["10", "20", "30", "40", "50", "00"]
    assert len(_de(filas, "estado_maquina")) == 1             # el latido de los 60 s
    assert _de(filas, "turno1_activo") == [] and _de(filas, "vel_salida", "I1B") == []   # I1B aún no ha dado valor

    # Segundo minuto sin cambios: la velocidad sigue (aunque valga lo mismo); el contador NO (no cambió).
    filas = _tic(h, reloj, 120)
    assert len(_de(filas, "vel_salida")) == 6 and _de(filas, "produccion_t1") == []
    assert len(_de(filas, "estado_maquina")) == 1

    # Cambia el estado a mitad de minuto: fila inmediata; el latido se cuenta desde ahí.
    reloj.t += 12
    manager.emitir(_msg("DB5.ESTADO_MAQUINA", 0))
    manager.emitir(_msg("DB5.ESTADO_MAQUINA", 0))             # repetido: no se duplica
    assert [f["valor"] for f in list(h._cola)[-1:]] == [0.0]
    manager.emitir(_msg("DB2.PRODUCCION_TURNO1", 112))
    filas = _tic(h, reloj, 180)
    assert _de(filas, "estado_maquina") == []                 # 48 s desde el cambio: aún no toca latido
    assert [f["valor"] for f in _de(filas, "produccion_t1")] == [112.0]
    filas = _tic(h, reloj, 200)
    assert len(_de(filas, "estado_maquina")) == 1             # a los 60 s del cambio

    # El contador parado lleva un latido cada 15 min; la bandera de turno, cada hora.
    filas = _tic(h, reloj, 180 + 900)
    assert len(_de(filas, "produccion_t1")) == 1 and _de(filas, "turno1_activo") == []
    filas = _tic(h, reloj, 3600)
    assert len(_de(filas, "turno1_activo")) == 1
    assert h.estado()["automatico"]["grabando"] and h.estado()["automatico"]["encoladas"] == len(h._cola)


def test_automatico_plc_caido_deja_hueco(tmp_path, monkeypatch):
    snap = {"tags": {f"{PLC}|DB1.PV_VEL_HSC2": {"plc": PLC, "tag": "DB1.PV_VEL_HSC2", "value": 9.0, "type": "x"}}}
    h, manager, reloj, salud = _historizador(tmp_path, monkeypatch, snapshot=lambda: snap)
    manager.emitir(_msg("DB5.ESTADO_MAQUINA", 1))             # antes de conocer la lista: se ignora
    assert len(h._cola) == 0
    assert len(_de(_tic(h, reloj, 30), "vel_salida")) == 3    # sembrado desde el snapshot: no hizo falta un cambio
    # Se cae el PLC: ni muestras ni latidos, y lo último que se supo deja de valer.
    salud["plcs"] = set()
    assert _tic(h, reloj, 300) == [] and h.estado()["automatico"]["plcs_sin_comunicacion"] == [PLC, "172.16.50.22"]
    manager.emitir(_msg("DB5.ESTADO_MAQUINA", 0))
    assert len(h._cola) == 3                                  # un «cambio» con el PLC caído tampoco se escribe
    # Vuelve: se resiembra del snapshot y sigue.
    snap["tags"][f"{PLC}|DB1.PV_VEL_HSC2"]["value"] = 11.0
    salud["plcs"] = {PLC}
    filas = _tic(h, reloj, 330)
    assert [f["valor"] for f in _de(filas, "vel_salida")][-1] == 11.0

    # Sin base de datos configurada no se encola nada (la cola no se llena de filas que nadie va a guardar).
    h2, manager2, reloj2, _ = _historizador(tmp_path / "b", monkeypatch, bd_lista_fn=lambda: False)
    manager2.emitir(_msg("DB5.ESTADO_MAQUINA", 1))
    assert _tic(h2, reloj2, 120) == [] and "base de datos" in h2.estado()["automatico"]["motivo"]


def test_automatico_configurable_y_persistente(tmp_path, monkeypatch):
    h, manager, reloj, _ = _historizador(tmp_path, monkeypatch)
    e = h.configurar_automatico(clases={"velocidad": {"intervalo_s": 5}, "contador": {"solo_si_cambia": False}},
                                variables={"turno1_activo": {"guardar": False}, "I1A.produccion_t1": {"intervalo_s": 30}},
                                vr_maquina=True)
    auto = e["automatico"]
    assert auto["clases"]["velocidad"]["intervalo_s"] == 5 and auto["num_tags"] == 4 and "turno" not in auto["por_clase"]
    manager.emitir(_msg("DB1.PV_VEL_HSC2", 12.5))
    manager.emitir(_msg("DB2.PRODUCCION_TURNO1", 7))
    filas = _tic(h, reloj, 60)
    assert len(_de(filas, "vel_salida")) == 12 and len(_de(filas, "produccion_t1")) == 2
    assert filas[0]["tag_plc"] == "DB1.PV_VEL_HSC2" and filas[0]["registro"] == PLC
    for malo in ({"clases": {"rara": {}}}, {"clases": {"velocidad": {"modo": "x"}}},
                 {"clases": {"velocidad": {"intervalo_s": 0}}}, {"variables": {"v": {"clase": "nope"}}}):
        with pytest.raises(ValueError):
            h.configurar_automatico(**malo)
    # Se guarda en historizador.json y se recupera; quitar un ajuste con null; desactivar.
    otro = Historizador(tmp_path, ManagerFalso(), RepoFalso(), TurnosFalso(), UsuariosFalso(), fuente_auto_fn=lambda: MODELO)
    assert otro.auto_clases["velocidad"]["intervalo_s"] == 5 and otro.auto_vr_maquina
    assert otro.auto_variables == {"turno1_activo": {"guardar": False}, "I1A.produccion_t1": {"intervalo_s": 30}}
    e = h.configurar_automatico(variables={"turno1_activo": None}, activo=False)
    assert e["automatico"]["variables"] == {"I1A.produccion_t1": {"intervalo_s": 30}} and not e["automatico"]["grabando"]
    assert _tic(h, reloj, 120) == [] and "desactivado" in e["automatico"]["motivo"]


@pytest.mark.asyncio
async def test_manual_y_automatico_conviven_sin_repetir(tmp_path, monkeypatch):
    h, manager, reloj, _ = _historizador(tmp_path, monkeypatch)
    h._refrescar_automatico()
    # El usuario graba dos tags: uno que también guarda el modelo (misma máquina y variable) y otro suyo.
    h.fijar_tags([{"plc_id": PLC, "tag": "DB5.ESTADO_MAQUINA", "maquina": "I1A", "variable": "estado_maquina"},
                  {"plc_id": PLC, "tag": "DB1.PV_VEL_HSC2", "maquina": "I1A", "variable": "vel_salida", "unidad": "m/min"},
                  {"plc_id": PLC, "tag": "DB9.OTRO", "maquina": "Prueba", "variable": "otro"}])
    await h.iniciar(id_usuario=1, turno="Mañana")
    manager.emitir(_msg("DB5.ESTADO_MAQUINA", 1))
    manager.emitir(_msg("DB1.PV_VEL_HSC2", 12.0))
    manager.emitir(_msg("DB9.OTRO", 5))
    # Cada lectura, UNA fila: la escribe la capa manual (con su usuario); la automática no la repite.
    assert [(f["variable"], f["id_usuario"]) for f in h._cola] == [("estado_maquina", 1), ("vel_salida", 1), ("otro", 1)]
    # La velocidad cambia cada 4 s: la manual escribe cada cambio y la automática cede su muestra de los 10 s…
    for _ in range(5):
        reloj.t += 3
        _tic(h, reloj, reloj.t - 1000.0 + 1)
        manager.emitir(_msg("DB1.PV_VEL_HSC2", 12.0 + reloj.t / 100.0))
    vel = _de(h._cola, "vel_salida")
    assert len(vel) == 6 and all(f["id_usuario"] == 1 for f in vel) and h.auto_cedidas >= 1
    # …pero si la manual calla (el valor no cambia), la automática sigue con su muestreo y su latido.
    filas = _tic(h, reloj, 120)
    assert len(_de(filas, "vel_salida")) >= 9 and all(f["id_usuario"] is None for f in _de(filas, "vel_salida"))
    latidos = _de(filas, "estado_maquina")                   # el estado no cambió: sus latidos de los 60 y 120 s
    assert len(latidos) == 2 and all(f["id_usuario"] is None for f in latidos)
    # Ninguna serie tiene dos filas en el mismo instante.
    claves = [(f["maquina"], f["variable"], f["fecha_hora"]) for f in h._cola if f["variable"] != "vel_salida"]
    assert len(claves) == len(set(claves))

    # PUT /historico/tags reemplaza SOLO la lista manual: la automática sigue con sus 5 variables.
    h.fijar_tags([])
    assert h.estado()["num_tags"] == 0 and h.estado()["automatico"]["num_tags"] == 5
    with pytest.raises(ValueError):
        await h.iniciar()                                    # el grabado manual sigue pidiendo su lista
    await h.detener()
    assert len(_de(_tic(h, reloj, 180), "vel_salida")) == 6  # y la automática no depende de iniciar/detener
    # Las claves que la app ya usaba de GET /historico siguen ahí.
    assert {"activo", "id_usuario", "id_turnos", "modo", "intervalo_ms", "num_tags", "tags", "cola", "encoladas",
            "insertadas", "descartadas", "ultimo_insert", "ultimo_error"} <= set(h.estado())


@pytest.mark.asyncio
async def test_escritura_real_en_bd_sin_vr_maquina(tmp_path, monkeypatch):
    """Las filas automáticas llegan a Plc_VR por el mismo INSERT de siempre (ejecutado en PostgreSQL)."""
    from app.db.repositorios import PlcVrRepo
    from tests.bd_pg import BdPg
    bd = BdPg()
    reloj = Reloj()
    monkeypatch.setattr(mod_historizador, "time", reloj)
    manager = ManagerFalso()
    h = Historizador(tmp_path, manager, PlcVrRepo(bd), TurnosFalso(), UsuariosFalso(), fuente_auto_fn=lambda: MODELO)
    manager.registrar_observador(h._observar)
    h._refrescar_automatico()
    manager.emitir(_msg("DB5.ESTADO_MAQUINA", 1))
    manager.emitir(_msg("DB1.PV_VEL_HSC2", 12.5))
    _tic(h, reloj, 30)
    await h._volcar()
    assert bd.contar() == 4 and bd.contar("vr_maquina") == 0
    assert bd.filas("SELECT maquina, variable, valor, unidad, id_usuario FROM plc_vr ORDER BY id")[1] == (
        "I1A", "vel_salida", 12.5, "m/min", None)
    h.configurar_automatico(vr_maquina=True)
    _tic(h, reloj, 40)
    await h._volcar()
    assert bd.contar() == 5 and bd.filas("SELECT tag_plc, registro FROM vr_maquina") == [("DB1.PV_VEL_HSC2", PLC)]


# ====================================================================== #
# Retención y almacenamiento
# ====================================================================== #
@pytest.mark.asyncio
async def test_retencion_por_edad_y_por_tamano(tmp_path):
    from app.db.repositorios import PlcVrRepo
    from tests.bd_pg import BdPg
    bd = BdPg()
    ahora = datetime.now().replace(microsecond=0)
    # 40 000 lecturas, una cada 30 s, hasta ahora (≈ 13,9 días).
    bd.cargar([("I1A", "vel_salida", float(i), ahora - timedelta(seconds=30 * (39_999 - i))) for i in range(40_000)])
    h = Historizador(tmp_path, ManagerFalso(), PlcVrRepo(bd), TurnosFalso(), UsuariosFalso())
    assert h.estado()["retencion"]["dias"] == 0 and h.estado()["retencion"]["tamano_max_mb"] == 7000
    assert h.estado()["almacenamiento"]["filas"] is None and h.estado()["almacenamiento"]["motivo"]

    # Sin nada que purgar: solo informa (y mide lo que ocupa una fila).
    r = await h.mantener()
    assert r["borradas_por_edad"] == 0 and r["borradas_por_tamano"] == 0 and r["filas_max"] > 20_000_000      # en 7000 MB caben decenas de millones
    alm = h.estado()["almacenamiento"]
    assert alm["filas"] == 40_000 and 2 < alm["mb"] < 12 and alm["bd_mb"] > alm["mb"]
    assert alm["limite_mb"] is None and alm["pct_limite"] is None and alm["edicion"].startswith("PostgreSQL")
    assert 60 < alm["bytes_por_fila"] < 300 and alm["primera"] and alm["ultima"] and alm["actualizado"]
    por_fila = h.estado()["retencion"]["bytes_por_fila"]
    assert por_fila == pytest.approx(alm["bytes"] / 40_000, rel=0.01)

    # Por edad: fuera lo anterior a 7 días (7 × 2880 lecturas se quedan).
    h.configurar_retencion(dias=7)
    r = await h.mantener()
    quedan = bd.contar()
    assert quedan in (7 * 2880, 7 * 2880 - 1) and r["borradas_por_edad"] == 40_000 - quedan   # ±1: la del límite exacto
    assert bd.filas("SELECT MIN(fecha_hora) FROM plc_vr")[0][0] >= ahora - timedelta(days=7)
    assert h.estado()["retencion"]["ultima_purga"]["borradas_por_edad"] == r["borradas_por_edad"]
    # En PostgreSQL el fichero NO encoge al borrar: ocupa lo mismo con la mitad de filas…
    assert r["almacenamiento"]["bytes"] >= alm["bytes"] and r["almacenamiento"]["filas"] == quedan
    # …pero lo que ocupa una fila «sin huecos» sigue siendo lo que se midió con la tabla llena.
    assert h.estado()["retencion"]["bytes_por_fila"] == por_fila

    # Por tamaño: con tope de 1 MB caben `filas_max` lecturas; se baja al 90 % borrando lo más antiguo.
    h.configurar_retencion(dias=0, tamano_max_mb=1)
    r = await h.mantener()
    filas_max = int(1_048_576 / por_fila)
    assert r["filas_max"] == filas_max and 4000 < filas_max < quedan
    assert r["borradas_por_tamano"] == quedan - int(0.9 * filas_max) and r["borradas_por_edad"] == 0
    assert bd.contar() == int(0.9 * filas_max)
    assert bd.filas("SELECT MAX(valor) FROM plc_vr")[0][0] == 39_999.0              # las recientes no se tocan
    # El fichero sigue igual de grande, y aun así NO sigue purgando en cada revisión (cuenta filas, no megas).
    for _ in range(3):
        r = await h.mantener()
        assert r["borradas_por_tamano"] == 0 and r["almacenamiento"]["mb"] > 1
    assert bd.contar() == int(0.9 * filas_max)
    with pytest.raises(ValueError):
        h.configurar_retencion(dias=-1)
    otro = Historizador(tmp_path, ManagerFalso(), PlcVrRepo(bd), TurnosFalso(), UsuariosFalso())
    assert otro.retencion == {"dias": 0, "tamano_max_mb": 1, "cada_min": 60} and otro._bytes_por_fila == por_fila


def test_api_automatico_retencion_y_planta_historizar(cliente):
    # GET /historico: lo de siempre + las tres secciones nuevas (sin BD: almacenamiento con su motivo).
    e = cliente.get("/historico").json()
    assert e["activo"] is False and e["tags"] == [] and e["modo"] == "cambios"
    assert e["automatico"]["activo"] is True and e["automatico"]["grabando"] is False
    assert "base de datos" in e["automatico"]["motivo"] and e["almacenamiento"]["filas"] is None
    assert e["retencion"]["tamano_max_mb"] == 7000

    # GET /planta/historizar: la lista del modelo, sin tocar nada.
    r = cliente.get("/planta/historizar").json()
    assert r["generados"] == 200 and r["configurados"] == 0 and len(r["tags"]) == 200
    uno = next(t for t in r["tags"] if t["maquina"] == "I1A" and t["variable"] == "vel_salida")
    assert set(uno) == {"plc_id", "tag", "maquina", "variable", "unidad", "activo", "clase"}
    assert uno["plc_id"] == "172.16.50.12" and uno["unidad"] == "m/min" and uno["clase"] == "velocidad"
    assert next(t for t in r["tags"] if t["variable"] == "turno1_inicio")["clase"] is None
    assert cliente.get("/historico").json()["tags"] == []            # no ha configurado nada
    # El POST sigue haciendo lo que hacía (y devuelve la misma lista).
    p = cliente.post("/planta/historizar", params={"reemplazar": "true"}).json()
    assert p["configurados"] == 200 and [(t["plc_id"], t["tag"]) for t in p["tags"]] == [(t["plc_id"], t["tag"]) for t in r["tags"]]
    assert cliente.get("/planta/historizar").json()["configurados"] == 200

    r = cliente.put("/historico/automatico", json={"clases": {"velocidad": {"intervalo_s": 5}},
                                                   "variables": {"horometro": {"intervalo_s": 600}}})
    assert r.status_code == 200 and r.json()["automatico"]["clases"]["velocidad"]["intervalo_s"] == 5
    assert r.json()["num_tags"] == 200                              # la lista manual, intacta
    assert cliente.put("/historico/automatico", json={"clases": {"nope": {}}}).status_code == 400
    assert cliente.put("/historico/automatico", json={"activo": False}, headers={"X-API-Key": "mala"}).status_code == 401
    r = cliente.put("/historico/retencion", json={"dias": 90, "tamano_max_mb": 6000})
    assert r.status_code == 200 and r.json()["retencion"]["dias"] == 90
    # Lo que guardaría sola (aún no graba: no hay BD): las 152 variables numéricas del modelo, con su cadencia.
    auto = cliente.get("/historico/automatico/tags").json()
    assert auto["num"] == 152 and not cliente.get("/historico").json()["automatico"]["grabando"]
    vel = next(t for t in auto["tags"] if t["maquina"] == "I1A" and t["variable"] == "vel_salida")
    assert vel["clase"] == "velocidad" and vel["modo"] == "muestreo" and vel["intervalo_s"] == 5
    assert next(t for t in auto["tags"] if t["variable"] == "horometro")["intervalo_s"] == 600
    assert cliente.post("/historico/purgar").json()["motivo"] == "la base de datos no está configurada"


# ====================================================================== #
# Detalle de máquina: cálculos que salían «pendiente», turno.inicio / turno.fin
# ====================================================================== #
def _planta_con_r1a(tmp_path):
    estado = {"snap": _snapshot()}
    p = Planta(tmp_path, lambda: estado["snap"], lambda: {}, inicial=INICIAL)
    p.cargar()
    p.modelo.plc_logico("I1A-PLC").dbs = {"DB_TOT_TURNO1": 11, "DB_TOT_TURNO2": 12, "DB_TOT_TURNO3": 13, "DB_DATA": 5}
    r1a = p.modelo.maquina("R1A")
    tags = {}
    for v in r1a.variables:
        c = v.codigo
        tags[v.tag] = (1 if c == "estado_maquina" else 33.0 if c == "vel_maquina" else
                       [2.5, 1.0, 0.5][int(c[-1]) - 1] if c.startswith("horas_marcha_t") else
                       [0.5, 0.25, 0.0][int(c[-1]) - 1] if c.startswith("horas_detenida_t") else
                       ["06:00:00", "14:00:00", "22:00:00"][int(c[5]) - 1] if c.endswith("_inicio") else
                       ["14:00:00", "22:00:00", "06:00:00"][int(c[5]) - 1] if c.endswith("_fin") else
                       (c == "turno3_activo") if c.endswith("_activo") else 90.0)
    i1a = {**_tags_i1a(), "DB5.TURNO2_INI": "14:00:00", "DB5.TURNO2_FIN": "22:00:00"}
    host = p.modelo.plc_logico(r1a.plc).host
    estado["snap"] = _snapshot(**{"172.16.50.12": {"tags": i1a}, host: {"tags": tags}})
    return p, estado, host, tags


def _calculados(maquina):
    return {c["nombre"]: c for g in maquina["grupos"] for c in g["campos"] if c["tipo"] == "calculado"}


def test_calculo_por_nombre():
    assert calculo_por_nombre("Texto de estado «En marcha desde hh:mm»") == ("texto_estado", "")
    assert calculo_por_nombre("Pie del gráfico · Máx. ventana") == ("max_ventana", "")
    assert calculo_por_nombre("Pie del gráfico · Mín. en marcha") == ("min_en_marcha", "")
    assert calculo_por_nombre("Turnos de hoy · Turno total · TRABAJO") == ("suma_turnos", "horas_marcha")
    assert calculo_por_nombre("Turnos de hoy · Turno total · PAUSA") == ("suma_turnos", "horas_detenida")
    assert calculo_por_nombre("Turnos de hoy · «Totales acumulados (mes)» · trabajo (h)") == ("totales_mes", "")
    assert calculo_por_nombre("otra cosa") == ("", "")


def test_turno_inicio_fin_y_calculos_de_rompedora(tmp_path):
    p, estado, host, tags = _planta_con_r1a(tmp_path)
    m = p.estado("R1A")["maquina"]
    # El turno activo (T3, de noche) con su inicio y su fin como fecha-hora local, sin zona.
    t = m["turno"]
    assert t["activo"] == 3 and t["origen"] == "maquina" and t["horario_origen"] == "plc"
    assert t["horario"] == {"T1": {"inicio": "06:00", "fin": "14:00"}, "T2": {"inicio": "14:00", "fin": "22:00"},
                            "T3": {"inicio": "22:00", "fin": "06:00"}}
    ini, fin = datetime.fromisoformat(t["inicio"]), datetime.fromisoformat(t["fin"])
    assert ini.tzinfo is None and (ini.hour, fin.hour) == (22, 6) and fin - ini == timedelta(hours=8)
    assert abs((ini + timedelta(hours=4) - datetime.now()).total_seconds()) <= 12 * 3600 + 5   # la noche más cercana
    # Lo que la app ya leía sigue ahí.
    assert {"codigo", "nombre", "familia", "linea", "plc", "plc_id", "maquina_fuente", "estado", "estado_desde",
            "motivo", "comunicacion", "resumen", "tarjeta", "grupos", "turno_activo"} <= set(m)
    assert {"activo", "flags", "ambiguo", "origen"} <= set(t)

    c = _calculados(m)
    # Ninguno de los cálculos de la rompedora queda ya «pendiente».
    assert not [n for n, x in c.items() if x["calidad"] == "pendiente"], c
    texto = c["Texto de estado «En marcha desde hh:mm»"]
    assert texto["calidad"] == "ok" and texto["texto"] == f"En marcha desde {m['estado_desde'][11:16]}"
    assert texto["valor"] == m["estado_desde"]
    assert c["Pie del gráfico · Máx. ventana"]["valor"] == 33.0 and c["Pie del gráfico · Mín. en marcha"]["valor"] == 33.0
    trabajo, pausa = c["Turnos de hoy · Turno total · TRABAJO"], c["Turnos de hoy · Turno total · PAUSA"]
    assert trabajo["valor"] == 4.0 and trabajo["texto"] == "4.00 h" and trabajo["detalle"] == {"T1": 2.5, "T2": 1.0, "T3": 0.5}
    assert pausa["valor"] == 0.75
    mes = c["Turnos de hoy · «Totales acumulados (mes)» · trabajo (h)"]
    assert mes["calidad"] == "sin_dato" and mes["valor"] is None and "todavía no" in mes["motivo"]

    # Máx. de la ventana y mín. EN MARCHA: se para la máquina (velocidad 0) y el mínimo en marcha no baja a 0.
    import time as _time
    vel, est = p.modelo.maquina("R1A").variables[1].tag, p.modelo.maquina("R1A").variables[0].tag
    for v, e in ((40.0, 1), (0.0, 0)):
        _time.sleep(1.0)                 # el promedio en memoria admite una muestra por segundo
        estado["snap"] = _snapshot(**{host: {"tags": {**tags, vel: v, est: e}}})
        m = p.estado("R1A")["maquina"]
    c = _calculados(m)
    assert c["Pie del gráfico · Máx. ventana"]["valor"] == 40.0
    assert c["Pie del gráfico · Mín. en marcha"]["valor"] == 33.0
    assert c["Texto de estado «En marcha desde hh:mm»"]["texto"].startswith("Detenida desde ")

    # Totales del mes: los pone la tarea del histórico; aquí solo se enseñan.
    p.fijar_totales_mes({"R1A": {"desde": "2026-12-01T00:00:00", "hasta": "2026-12-02T10:00:00",
                                 "horas": {"en_marcha": 28.0, "detenida": 6.0}, "produccion_m": None,
                                 "motivos": {"produccion_m": "la máquina no tiene contadores de producción en el modelo"}},
                         "I1A": {"desde": "2026-12-01T00:00:00", "hasta": "2026-12-02T10:00:00",
                                 "horas": {"en_marcha": 30.5, "detenida": 3.5}, "produccion_m": 21_500.0, "motivos": {}}})
    estado["snap"] = _snapshot(**{"172.16.50.12": {"tags": _tags_i1a()}, host: {"tags": tags}})
    mes = _calculados(p.estado("R1A")["maquina"])["Turnos de hoy · «Totales acumulados (mes)» · trabajo (h)"]
    assert mes["valor"] == 28.0 and mes["texto"] == "28.00 h" and mes["detalle"]["desde"] == "2026-12-01T00:00:00"
    i1a = p.estado("I1A")["maquina"]
    horas, metros = [x for x in _calculados(i1a).values() if x.get("calculo") == "totales_mes"]
    assert horas["valor"] == {"en_marcha": 30.5, "detenida": 3.5} and horas["calidad"] == "ok"
    assert metros["valor"] == 21_500.0 and metros["texto"] == "21 500 m"
    # I1A: turno 2 según el PLC → 14:00–22:00.
    assert i1a["turno"]["inicio"][11:] == "14:00:00" and i1a["turno"]["fin"][11:] == "22:00:00"
    # Máquina sin datos del mes en la tabla (I1B): sin_dato con motivo, no cero.
    sin = [x for x in _calculados(p.estado("I1B")["maquina"]).values() if x.get("calculo") == "totales_mes"]
    assert sin and all(x["calidad"] == "sin_dato" and x["valor"] is None and x["motivo"] for x in sin)

    # El horario leído del PLC se recuerda: con el PLC caído sigue habiendo turno.inicio / fin de respaldo.
    p._guardar_memoria(forzar=True)
    otra = Planta(tmp_path, lambda: _snapshot(), lambda: {}, inicial=INICIAL)
    otra.cargar()
    assert otra.horario_turnos("R1A")[1] == "plc" and len(otra.horario_turnos("R1A")[0]) == 3
    assert otra.horario_turnos("I3A")[0] and otra.horario_turnos("I6B")[1] == "planta"     # I6B no tiene horario propio
    assert otra.estado("R1A")["maquina"]["turno"]["horario"]["T1"] == {"inicio": "06:00", "fin": "14:00"}
    assert json.loads(otra.ruta_memoria.read_text(encoding="utf-8"))["horarios"]["R1A-PLC"]["3"] == ["22:00:00", "06:00:00"]


# ====================================================================== #
# Sesiones de usuario
# ====================================================================== #
def test_sesiones_token(tmp_path, monkeypatch):
    s = Sesiones(tmp_path, horas=1)
    r = s.emitir({"id": 7, "nombre": "Ana", "correo": "ana@psi", "rol": "supervisor", "contrasena": "no viaja"})
    assert r["token_tipo"] == "Bearer" and r["expira_en_s"] == 3600 and datetime.fromisoformat(r["expira"]).tzinfo is None
    u = s.validar(r["token"])
    assert u == {"id": 7, "nombre": "Ana", "correo": "ana@psi", "rol": "supervisor", "expira": r["expira"]}
    assert s.validar(r["token"][:-4] + "AAAA") is None and s.validar("") is None and s.validar("basura") is None
    assert Sesiones(tmp_path).validar(r["token"]) == u            # misma carpeta (misma .clave): sobrevive a un reinicio
    assert Sesiones(tmp_path / "otra").validar(r["token"]) is None
    assert token_de_cabecera("Bearer abc") == "abc" and token_de_cabecera("bearer  abc ") == "abc"
    assert token_de_cabecera("Basic abc") is None and token_de_cabecera(None) is None
    import time as _time
    real = _time.time
    monkeypatch.setattr("app.core.sesiones.time.time", lambda: real() + 3601)
    assert s.validar(r["token"]) is None                          # caducado


def test_login_por_api_y_websocket(cliente):
    class UsuariosDePrueba:
        async def verificar(self, correo, contrasena):
            if (correo, contrasena) == ("ana@psi", "secreta"):
                return {"id": 7, "nombre": "Ana", "correo": correo, "rol": "operador", "estado": True}
            return None

        async def obtener(self, id_):
            return {"id": id_} if id_ == 7 else None
    cliente.app.state.repos.usuarios = UsuariosDePrueba()
    assert cliente.post("/usuarios/verificar", json={"correo": "ana@psi", "contrasena": "mala"}).status_code == 401
    r = cliente.post("/usuarios/verificar", json={"correo": "ana@psi", "contrasena": "secreta"}).json()
    # Lo de antes (el usuario) + la sesión.
    assert r["id"] == 7 and r["nombre"] == "Ana" and r["rol"] == "operador" and r["token_tipo"] == "Bearer"
    token = r["token"]
    assert len(token) > 60 and r["expira_en_s"] == 12 * 3600

    sin_clave = {"X-API-Key": ""}                                  # la app ya no manda la clave: manda el token
    con_token = {**sin_clave, "Authorization": f"Bearer {token}"}
    assert cliente.get("/usuarios/yo", headers=con_token).json()["correo"] == "ana@psi"
    assert cliente.get("/usuarios/yo", headers=sin_clave).status_code == 401
    assert cliente.put("/historico/retencion", json={"dias": 30}, headers=sin_clave).status_code == 401
    assert cliente.put("/historico/retencion", json={"dias": 30}, headers=con_token).json()["retencion"]["dias"] == 30
    r = cliente.put("/historico/retencion", json={"dias": 30}, headers={**sin_clave, "Authorization": "Bearer falso"})
    assert r.status_code == 401 and "Sesión caducada" in r.json()["detail"]
    # La clave de API sigue valiendo como siempre.
    assert cliente.put("/historico/retencion", json={"dias": 0}).status_code == 200
    # La auditoría apunta el nombre del usuario de la sesión.
    cliente.put("/historico/config", json={"lote_max": 400}, headers=con_token)
    ultimo = cliente.app.state.auditoria
    assert ultimo is not None

    # WebSocket: ?token= autoriza la escritura (aquí la corta la lista blanca, no la falta de clave) y da la identidad.
    with cliente.websocket_connect(f"/ws?token={token}") as ws:
        assert ws.receive_json()["type"] == "snapshot"
        assert ws.receive_json()["usuarios"][0]["usuario"] == "Ana"
        ws.send_json({"tipo": "write", "id": 1, "plc_id": "x", "tag": "y", "valor": 1})
        assert ws.receive_json()["codigo"] != "no_autorizado"
    with cliente.websocket_connect("/ws?token=falso") as ws:
        ws.receive_json(), ws.receive_json()
        ws.send_json({"tipo": "write", "id": 1, "plc_id": "x", "tag": "y", "valor": 1})
        assert ws.receive_json()["codigo"] == "no_autorizado"


def test_iniciar_grabado_a_nombre_de_la_sesion(cliente):
    class Usuarios:
        async def verificar(self, correo, contrasena):
            return {"id": 7, "nombre": "Ana", "correo": correo, "rol": "operador", "estado": True}
    cliente.app.state.repos.usuarios = Usuarios()
    token = cliente.post("/usuarios/verificar", json={"correo": "a", "contrasena": "b"}).json()["token"]
    vistos = {}

    async def iniciar(id_usuario=None, id_turnos=None, turno="", modo=None, intervalo_ms=None):
        vistos["id_usuario"] = id_usuario
        return {"id_turnos": 1}
    cliente.app.state.historizador.iniciar = iniciar
    cliente.app.state.db.config = object()
    cliente.app.state.db.estado = "conectada"
    try:
        r = cliente.post("/historico/iniciar", json={}, headers={"X-API-Key": "", "Authorization": f"Bearer {token}"})
        assert r.status_code == 200 and vistos["id_usuario"] == 7
        cliente.post("/historico/iniciar", json={"id_usuario": 3}, headers={"Authorization": f"Bearer {token}"})
        assert vistos["id_usuario"] == 3                             # lo que diga el cuerpo manda
        cliente.post("/historico/iniciar", json={}, headers={"X-API-Key": API_KEY})
        assert vistos["id_usuario"] is None
    finally:
        cliente.app.state.db.config = None
        cliente.app.state.db.estado = "sin_configurar"


def test_openapi_incluye_lo_nuevo(cliente):
    rutas = cliente.get("/openapi.json").json()["paths"]
    for ruta in ("/historico/serie", "/historico/resumen", "/historico/produccion-diaria", "/historico/horas-turno",
                 "/historico/paradas", "/historico/automatico", "/historico/automatico/tags", "/historico/retencion",
                 "/historico/purgar", "/historico/almacenamiento", "/usuarios/yo"):
        assert ruta in rutas, ruta
    assert set(rutas["/planta/historizar"]) == {"get", "post"}
    assert asyncio.iscoroutinefunction(cliente.app.state.historizador.mantener)


# ====================================================================== #
# De punta a punta: PLC simulado → backend → historizador automático → BD → consultas
# ====================================================================== #
def test_e2e_plc_simulado_se_historiza_solo_y_se_consulta(cliente):
    """
    Nadie configura tags ni pulsa «iniciar»: se da de alta el PLC de I1A
    (simulado), hay base de datos (un PostgreSQL de verdad) y las
    variables del modelo empiezan a guardarse con su cadencia. Luego se para
    la máquina y las consultas del histórico lo cuentan.
    """
    pytest.importorskip("snap7")
    from tests.bd_pg import BdPg
    from tests.conftest import esperar
    from tests.plc_simulado import FICHERO, PlcI1A
    if not FICHERO.exists():
        pytest.skip("sin los ficheros de ejemplo del I1A")

    estado = cliente.app.state
    bd = BdPg()
    estado.repos.plc_vr.db = bd                    # el historizador escribe aquí…
    estado.repos.historico.db = bd                 # …y las consultas leen de aquí
    h = estado.historizador
    h._bd_lista_fn = lambda: True
    h.lote_s = 0.3
    # Para no esperar minutos: velocidad cada 1 s y contadores cada 2 s (la cadencia es configurable).
    r = cliente.put("/historico/automatico", json={"clases": {"velocidad": {"intervalo_s": 1},
                                                              "contador": {"intervalo_s": 2}}})
    assert r.status_code == 200

    with PlcI1A() as plc:
        plc.turnos(activo=2)
        plc.poner("ESTADO_MAQUINA", 1)
        plc.poner("PV_VEL_HSC2", 12.5)
        plc.poner("TAG_29", 10.0)
        plc.poner("PRODUCCION_TURNO2", 1000)
        plc.poner("TRABAJO_2", 90)
        try:
            assert cliente.put("/planta/plcs/I1A-PLC", json={**plc.cuerpo, "host": plc.host}).status_code == 200
            assert cliente.post("/planta/plcs/alta", json={"solo": ["I1A-PLC"]}).json()["items"][0]["ok"]
            assert esperar(lambda: cliente.get("/planta/estado/I1A").json()["maquina"]["estado"] == "EN MARCHA", 15)
            inicio = datetime.now()
            # La capa automática descubre sola las variables de I1A (las de I3A/I3B/I4A son las mismas: una vez).
            assert esperar(lambda: bd.contar(donde="variable = 'vel_salida'") >= 3, 12), h.estado()["automatico"]
            auto = cliente.get("/historico").json()["automatico"]
            assert auto["grabando"] and auto["por_clase"] == {"estado": 10, "turno": 24, "velocidad": 15, "contador": 103}
            assert set(m for (m,) in bd.filas("SELECT DISTINCT maquina FROM plc_vr")) == {"I1A"}
            # El contador avanza y la máquina se para.
            plc.poner("PRODUCCION_TURNO2", 1036)
            time_ = __import__("time")
            time_.sleep(2.5)
            plc.poner("ESTADO_MAQUINA", 0)
            plc.poner("PV_VEL_HSC2", 0.0)
            assert esperar(lambda: bd.contar(donde="variable = 'estado_maquina' AND valor = 0") >= 1, 10)
            time_.sleep(2.5)
            fin = datetime.now()
        finally:
            cliente.delete("/plcs/172.16.50.12")

    # Qué hay en la base: una serie por variable, bajo I1A, sin usuario ni turno, y ninguna fila repetida.
    assert bd.contar("vr_maquina") == 0 and bd.contar(donde="id_usuario IS NOT NULL") == 0
    assert bd.filas("SELECT COUNT(*) FROM (SELECT maquina, variable, fecha_hora FROM plc_vr "
                    "GROUP BY maquina, variable, fecha_hora HAVING COUNT(*) > 1) x")[0][0] == 0
    assert [v for (v,) in bd.filas("SELECT valor FROM plc_vr WHERE variable = 'estado_maquina' ORDER BY id")] == [1.0, 0.0]
    assert [v for (v,) in bd.filas("SELECT valor FROM plc_vr WHERE variable = 'produccion_t2' ORDER BY id")] == [1000.0, 1036.0]
    assert bd.contar(donde="variable = 'turno2_activo'") == 1 and bd.contar(donde="variable = 'turno2_inicio'") == 0
    # El contador de un turno que no cambia se escribe una vez y no se repite cada 2 s.
    assert bd.contar(donde="variable = 'produccion_t1'") == 1

    desde = (inicio - timedelta(seconds=30)).isoformat(timespec="seconds")
    hasta = (fin + timedelta(seconds=1)).isoformat(timespec="seconds")
    serie = cliente.get("/historico/serie", params={"maquina": "I4A", "variable": "vel_salida", "desde": desde,
                                                    "hasta": hasta, "puntos": 2000}).json()
    s = serie["series"][0]
    assert serie["intervalo_s"] == 1 and s["maquina"] == "I4A" and s["maquina_datos"] == "I1A" and s["unidad"] == "m/min"
    assert len(s["puntos"]) >= 5 and s["puntos"][0]["valor"] == 12.5 and s["puntos"][-1]["valor"] == 0.0
    cambios = cliente.get("/historico/serie", params={"maquina": "I1A", "variable": "estado_maquina", "desde": desde,
                                                      "hasta": hasta, "agregacion": "cambios"}).json()["series"][0]
    assert [p["valor"] for p in cambios["puntos"]] == [1.0, 0.0]
    res = cliente.get("/historico/resumen", params={"maquina": "I1A", "desde": desde, "hasta": hasta}).json()["maquinas"][0]
    assert res["produccion_m"] == 36.0 and res["paradas"]["cantidad"] == 1 and res["velocidad"]["max"] == 12.5
    assert res["horas"]["en_marcha"] is not None and res["horas"]["detenida"] is not None
    assert res["lecturas"] == bd.contar(donde=f"fecha_hora >= '{desde}' AND fecha_hora <= '{hasta}'"), (
        desde, hasta, bd.filas("SELECT MIN(fecha_hora), MAX(fecha_hora), COUNT(*) FROM plc_vr"))
    par = cliente.get("/historico/paradas", params={"maquina": "I1A", "desde": desde, "hasta": hasta}).json()
    # El turno de la parada sale del HORARIO leído del PLC (TURNOn_INI / FIN) y de la hora a la que empezó.
    hora = int(par[0]["inicio"][11:13])
    assert len(par) == 1 and par[0]["duracion_s"] >= 2
    assert par[0]["turno"] == (1 if 6 <= hora < 14 else 2 if 14 <= hora < 22 else 3)
    assert estado.planta.horario_turnos("I1A")[1] == "plc"
    # GET /historico informa de filas y tamaño (lo refresca como mucho una vez por minuto); el otro, al momento.
    alm = cliente.get("/historico").json()["almacenamiento"]
    assert 0 < alm["filas"] <= bd.contar() and alm["mb"] is not None and alm["limite_mb"] is None
    assert cliente.get("/historico/almacenamiento").json()["filas"] == bd.contar()
