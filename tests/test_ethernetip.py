# -*- coding: utf-8 -*-
"""
Driver EtherNet/IP: lista de tags, opciones, codec con orden de bytes,
piezas del protocolo y la API de punta a punta contra el simulador de
adaptador (tools/simulador_enip.py) en modo explícito e implícito.
"""
from __future__ import annotations

import asyncio
import importlib.util
import socket
import struct
import threading
from pathlib import Path

import pytest

from app.drivers.enip_protocolo import (
    ErrorCip,
    interpretar_io,
    interpretar_respuesta_cip,
    paquete_io,
    parametros_red,
    peticion_cip,
    ruta,
    ruta_conexion,
)
from app.drivers.ethernetip_driver import (
    codificar_enip,
    decodificar_enip,
    endpoint_enip,
    normalizar_opciones,
    parsear_endpoint_enip,
    parsear_tags_enip,
    volcado,
)
from tests.conftest import esperar, plc_conectado

RAIZ = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------- #
# Unidad
# ---------------------------------------------------------------------- #
def test_parsear_tags_enip():
    lista = parsear_tags_enip(
        "estado;IN;0;UINT\n"
        "vel;IN;2;UINT;0.1\n"
        "temp;ENTRADA;4;REAL\n"
        "marcha;IN;8.3;BOOL\n"
        "# comentario\n"
        "texto;IN;10;STRING[6]\n"
        "inicio;IN;16;TOD\n"
        "consigna,OUT,0,INT\n"
        "habilitar;SALIDA;2.0;BOOL\n")
    t = {x.nombre: x for x in lista}
    assert (t["estado"].area, t["estado"].offset, t["estado"].tipo, t["estado"].tamano) == ("IN", 0, "UINT", 2)
    assert t["estado"].node_id == "IN0:UINT" and t["marcha"].node_id == "IN8.3:BOOL"
    assert t["vel"].factor == 0.1 and t["vel"].tipo_legible == "REAL" and t["estado"].tipo_legible == "UINT"
    assert t["temp"].area == "IN" and t["temp"].tamano == 4
    assert t["texto"].tamano == 6 and t["texto"].node_id == "IN10:STRING[6]"
    assert t["inicio"].tipo == "TIME_OF_DAY"
    assert t["consigna"].area == "OUT" and t["habilitar"].area == "OUT" and t["habilitar"].bit == 0
    for mala in ("x;DB1;0;INT", "x;IN;0;FLOAT", "x;IN;0.1;INT", "x;IN;0.9;BOOL", "x;IN;0;STRING",
                 "x;IN;0;UINT;0", "x;IN;0.0;BOOL;2", "a;IN;0;INT\na;IN;2;INT", "solo_nombre"):
        with pytest.raises(ValueError):
            parsear_tags_enip(mala)


def test_opciones_enip():
    o = normalizar_opciones(None)
    assert o["modo"] == "explicito" and o["entrada"] == 100 and o["salida"] == 150 and o["orden_bytes"] == "big"
    o = normalizar_opciones({"modo": "Implícito", "tam_entrada": 8, "tam_salida": 8, "rpi_ms": 50, "entrada": None})
    assert o["modo"] == "implicito" and o["rpi_ms"] == 50.0 and o["entrada"] == 100
    o = normalizar_opciones({"modo": "implicito", "conexion": "input_only", "latido": 152, "tam_entrada": 8})
    assert o["conexion"] == "input_only"
    for mala in ({"modo": "raro"}, {"orden_bytes": "medio"}, {"conexion": "x"}, {"desconocida": 1},
                 {"modo": "implicito"},                                            # falta tam_entrada
                 {"modo": "implicito", "tam_entrada": 8},                           # dueño sin tam_salida
                 {"modo": "implicito", "conexion": "input_only", "tam_entrada": 8},  # sin latido
                 {"rpi_ms": 0.5}, {"tam_entrada": 9999}, {"entrada": "abc"}):
        with pytest.raises(ValueError):
            normalizar_opciones(mala)


def test_codec_y_orden_de_bytes():
    tags = {t.nombre: t for t in parsear_tags_enip(
        "u;IN;0;UINT\ni;IN;2;INT\nr;IN;4;REAL\nd;IN;8;DINT\nb;IN;12.5;BOOL\ne;IN;14;UINT;0.1\ns;IN;16;STRING[4]\nt;IN;20;TOD")}
    buf = bytearray(24)
    struct.pack_into(">HhfiB", buf, 0, 0x1234, -5, 12.5, -70000, 0b00100000)
    struct.pack_into(">H", buf, 14, 355)
    buf[16:20] = b"AB\x00\x00"
    struct.pack_into(">I", buf, 20, 6 * 3600 * 1000)
    assert decodificar_enip(buf, tags["u"]) == 0x1234 and decodificar_enip(buf, tags["i"]) == -5
    assert decodificar_enip(buf, tags["r"]) == 12.5 and decodificar_enip(buf, tags["d"]) == -70000
    assert decodificar_enip(buf, tags["b"]) is True and decodificar_enip(buf, tags["e"]) == 35.5
    assert decodificar_enip(buf, tags["s"]) == "AB" and decodificar_enip(buf, tags["t"]) == "06:00:00"
    with pytest.raises(IndexError):
        decodificar_enip(buf[:5], tags["r"])
    # Los cuatro órdenes: 0x12345678 llega como…
    d = tags["d"]
    for orden, crudo in (("big", "12345678"), ("little", "78563412"), ("big_swap", "56781234"), ("little_swap", "34127856")):
        b = bytearray(12)
        b[8:12] = bytes.fromhex(crudo)
        assert decodificar_enip(b, d, orden) == 0x12345678, orden
        assert codificar_enip(d, 0x12345678, b"", orden).hex() == crudo, orden
    assert decodificar_enip(bytes.fromhex("3412"), tags["u"], "little") == 0x1234
    # Codificar: factor (35.5 → 355), bit sin tocar los vecinos, texto con relleno
    assert codificar_enip(tags["e"], 35.5, b"") == struct.pack(">H", 355)
    assert codificar_enip(tags["b"], True, bytes([0b00000001])) == bytes([0b00100001])
    assert codificar_enip(tags["b"], False, bytes([0b11111111])) == bytes([0b11011111])
    assert codificar_enip(tags["s"], "Z", b"") == b"Z\x00\x00\x00"
    with pytest.raises(ValueError):
        codificar_enip(tags["u"], 70000, b"")
    v = volcado(bytes.fromhex("0001016304b0002a"))
    assert v["uint16"] == [1, 355, 1200, 42] and v["hex"].startswith("00 01 01 63") and v["bytes"] == 8
    assert volcado(bytes.fromhex("0100"), "little")["uint16"] == [1]


def test_piezas_del_protocolo():
    assert ruta(0x04, 100, 3) == bytes.fromhex("200424643003")
    assert ruta(0x04, 300, 3) == bytes.fromhex("20042500 2c01 3003".replace(" ", ""))        # instancia de 16 bits
    assert ruta_conexion(151, 150, 100) == bytes.fromhex("2004 2497 2c96 2c64".replace(" ", ""))
    assert peticion_cip(0x0E, ruta(0x04, 100, 3)) == bytes.fromhex("0e03200424643003")
    assert parametros_red(38) == 0x4826 and parametros_red(10, tipo=1) == 0x280A
    with pytest.raises(ValueError):
        parametros_red(600)
    assert interpretar_respuesta_cip(bytes.fromhex("8e000000") + b"\x01\x02", 0x0E) == b"\x01\x02"
    with pytest.raises(ErrorCip) as e:
        interpretar_respuesta_cip(bytes.fromhex("d4000101") + struct.pack("<H", 0x0127), 0x54)
    assert e.value.estado == 0x01 and e.value.extendido == (0x0127,) and "O→T" in str(e.value)
    with pytest.raises(ErrorCip) as e:
        interpretar_respuesta_cip(bytes.fromhex("8e000500"), 0x0E)
    assert "no existe" in str(e.value)
    p = paquete_io(0x11223344, 7, 9, b"\xAA\xBB", cabecera_run_idle=True)
    id_con, sec, carga = interpretar_io(p)
    assert (id_con, sec) == (0x11223344, 7) and carga == struct.pack("<HI", 9, 1) + b"\xAA\xBB"
    assert interpretar_io(paquete_io(1, 1, 1, b""))[2] == struct.pack("<H", 1)                 # latido
    assert interpretar_io(b"\x00\x01") is None
    assert endpoint_enip("10.0.0.5") == "enip://10.0.0.5:44818"
    assert parsear_endpoint_enip("enip://10.0.0.5:44819") == ("10.0.0.5", 44819)
    assert parsear_endpoint_enip("10.0.0.5") == ("10.0.0.5", 44818)


# ---------------------------------------------------------------------- #
# API de punta a punta contra el simulador (en otro hilo, con su bucle)
# ---------------------------------------------------------------------- #
def _puerto_libre(tipo=socket.SOCK_STREAM) -> int:
    s = socket.socket(socket.AF_INET, tipo)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class _SimEnHilo:
    def __init__(self, **kw):
        spec = importlib.util.spec_from_file_location("simulador_enip", RAIZ / "tools" / "simulador_enip.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.puerto, self.udp = _puerto_libre(), _puerto_libre(socket.SOCK_DGRAM)
        self.sim = mod.SimuladorEnip("127.0.0.1", self.puerto, self.udp, animar=False, **kw)
        self.bucle = asyncio.new_event_loop()
        self.hilo = threading.Thread(target=self.bucle.run_forever, daemon=True)
        self.hilo.start()
        self.llamar(self.sim.iniciar())

    def llamar(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.bucle).result(5)

    def parar(self):
        try:
            self.llamar(self.sim.detener())
        finally:
            self.bucle.call_soon_threadsafe(self.bucle.stop)
            self.hilo.join(2)


@pytest.fixture()
def sim_enip(monkeypatch):
    # El backend escucha la E/S cíclica en un puerto libre (el 2222 estándar puede estar ocupado en CI).
    monkeypatch.setenv("PLC_ENIP_UDP_PUERTO", str(_puerto_libre(socket.SOCK_DGRAM)))
    monkeypatch.setenv("PLC_ENIP_POLL_INTERVAL_MS", "100")
    s = _SimEnHilo()
    s.sim.datos_entrada[:] = struct.pack(">4H", 1, 355, 1200, 42)
    try:
        yield s
    finally:
        s.parar()


TAGS = ("estado;IN;0;UINT\nvel_maquina;IN;2;UINT;0.1\nhorometro;IN;4;UINT\ncontador;IN;6;UINT\n"
        "consigna_1;OUT;0;UINT\nconsigna_2;OUT;2;UINT;0.1\nhabilitar;OUT;4.0;BOOL")


def _valores(cliente, plc="GW"):
    return {t["tag"]: t.get("value") for t in cliente.get("/tags", params={"plc": plc}).json()["tags"]}


def test_enip_explicito_e2e(sim_enip, cliente):
    host = f"enip://127.0.0.1:{sim_enip.puerto}"
    # Diagnóstico previo al alta
    r = cliente.post("/ethernetip/identificar", json={"host": "127.0.0.1", "puerto": sim_enip.puerto})
    assert r.status_code == 200 and r.json()["producto"] == "Simulador gateway DP/EIP"
    r = cliente.post("/ethernetip/leer-assembly", json={"host": "127.0.0.1", "puerto": sim_enip.puerto, "instancia": 100})
    assert r.status_code == 200 and r.json()["uint16"] == [1, 355, 1200, 42] and r.json()["bytes"] == 8
    assert r.json()["uint16_segun_orden"]["little"] == [256, 25345, 45060, 10752]
    assert cliente.post("/ethernetip/leer-assembly", json={"host": "127.0.0.1", "puerto": sim_enip.puerto,
                                                           "instancia": 77}).status_code == 400
    assert cliente.post("/ethernetip/identificar", json={"host": "127.0.0.1", "puerto": _puerto_libre(),
                                                         "timeout_s": 0.5}).status_code == 502
    r = cliente.post("/ethernetip/validar-tags", json={"enip_tags": TAGS, "enip": {"tam_entrada": 8, "tam_salida": 8}})
    assert r.status_code == 200 and r.json()["bytes_necesarios"] == {"entrada": 8, "salida": 5} and r.json()["ok"]
    assert cliente.post("/ethernetip/validar-tags", json={"enip_tags": "x;IN;0;RARO"}).status_code == 400

    # Alta
    r = cliente.post("/plcs", json={"host": host, "plc_id": "GW", "nombre": "Gateway R3A", "enip_tags": TAGS,
                                    "enip": {"modo": "explicito", "entrada": 100, "salida": 150}})
    assert r.status_code == 200, r.text
    assert r.json()["transporte"] == "ethernetip" and r.json()["endpoint"] == host
    assert esperar(lambda: plc_conectado(cliente, "GW"), 8), cliente.get("/health").json()
    assert esperar(lambda: _valores(cliente).get("IN.vel_maquina") == 35.5, 5), _valores(cliente)
    v = _valores(cliente)
    assert v["IN.estado"] == 1 and v["IN.horometro"] == 1200 and v["IN.contador"] == 42 and v["OUT.consigna_1"] == 0
    salud = next(p for p in cliente.get("/health").json()["plcs"] if p["plc"] == "GW")
    assert salud["transporte"] == "ethernetip" and salud["modo_lectura"] == "polling"
    assert salud["modelo"] == "Simulador gateway DP/EIP" and salud["sin_actividad_s"] is not None

    # El PLC cambia valores → el polling los ve
    sim_enip.sim.datos_entrada[:] = struct.pack(">4H", 0, 402, 1201, 43)
    assert esperar(lambda: _valores(cliente).get("IN.vel_maquina") == 40.2 and _valores(cliente).get("IN.estado") == 0, 5)

    # Escritura: solo área OUT, con lista blanca; se escribe el bloque entero sin pisar los vecinos
    for tag in ("OUT.consigna_1", "OUT.consigna_2", "OUT.habilitar", "IN.estado"):
        assert cliente.put("/escritura/permitidos", json={"plc_id": "GW", "tag": tag}).status_code == 200
    r = cliente.post("/escritura", json={"escrituras": [{"plc_id": "GW", "tag": "OUT.consigna_1", "valor": 4660},
                                                         {"plc_id": "GW", "tag": "OUT.consigna_2", "valor": 12.5},
                                                         {"plc_id": "GW", "tag": "OUT.habilitar", "valor": True}]})
    assert r.status_code == 200, r.text
    assert bytes(sim_enip.sim.datos_salida) == struct.pack(">HHB", 4660, 125, 1) + bytes(3)
    assert esperar(lambda: _valores(cliente).get("OUT.consigna_2") == 12.5, 5)
    r = cliente.post("/escritura", json={"escrituras": [{"plc_id": "GW", "tag": "IN.estado", "valor": 1}]})
    assert r.json()["ok"] is False and "ENTRADA" in r.json()["motivo"]     # la entrada no se escribe
    assert bytes(sim_enip.sim.datos_entrada[:2]) == b"\x00\x00"

    # Persistencia de las opciones y validación en el alta
    plc = next(p for p in cliente.get("/plcs").json()["plcs"] if p["plc_id"] == "GW")
    assert plc["enip"]["modo"] == "explicito" and plc["enip"]["entrada"] == 100 and "vel_maquina" in plc["enip_tags"]
    for cuerpo in ({"host": "enip://127.0.0.9", "enip_tags": ""},
                   {"host": "enip://127.0.0.9", "enip_tags": "x;IN;0;UINT", "enip": {"modo": "implicito"}},
                   {"host": "127.0.0.9", "transporte": "ethernetip", "enip_tags": "x;IN;6;DINT", "enip": {"tam_entrada": 8}},
                   {"host": "127.0.0.9", "transporte": "ethernetip", "enip_tags": "x;IN;0;UINT", "enip": {"orden_bytes": "zz"}}):
        assert cliente.post("/plcs", json=cuerpo).status_code == 400, cuerpo
    cliente.delete("/plcs/GW")


def test_enip_implicito_e2e(sim_enip, cliente):
    host = f"enip://127.0.0.1:{sim_enip.puerto}"
    enip = {"modo": "implicito", "conexion": "exclusive_owner", "entrada": 100, "salida": 150, "config": 151,
            "tam_entrada": 8, "tam_salida": 8, "rpi_ms": 40, "puerto_udp": sim_enip.udp}
    # Probar la conexión antes del alta: correcta, y con un tamaño equivocado dice cuál
    r = cliente.post("/ethernetip/probar-conexion", json={"host": "127.0.0.1", "puerto": sim_enip.puerto, "enip": enip})
    assert r.status_code == 200 and r.json()["ok"] and r.json()["uint16"] == [1, 355, 1200, 42], r.text
    r = cliente.post("/ethernetip/probar-conexion", json={"host": "127.0.0.1", "puerto": sim_enip.puerto,
                                                           "enip": {**enip, "tam_entrada": 16}})
    assert r.status_code == 400 and "T→O" in r.json()["detail"]
    assert esperar(lambda: not sim_enip.sim.conexiones, 3)        # la prueba cerró su conexión (Forward_Close)

    r = cliente.post("/plcs", json={"host": host, "plc_id": "GW", "enip_tags": TAGS, "enip": enip})
    assert r.status_code == 200, r.text
    assert esperar(lambda: plc_conectado(cliente, "GW"), 8), cliente.get("/health").json()
    assert esperar(lambda: _valores(cliente).get("IN.vel_maquina") == 35.5, 5), _valores(cliente)
    salud = next(p for p in cliente.get("/health").json()["plcs"] if p["plc"] == "GW")
    assert salud["modo_lectura"] == "ciclico"
    assert len(sim_enip.sim.conexiones) == 1 and sim_enip.sim.run_idle == 1          # somos el dueño, en RUN

    # Cambios cíclicos y escritura por el búfer de salida
    sim_enip.sim.datos_entrada[:] = struct.pack(">4H", 0, 411, 1300, 7)
    assert esperar(lambda: _valores(cliente).get("IN.vel_maquina") == 41.1 and _valores(cliente).get("IN.contador") == 7, 5)
    assert cliente.put("/escritura/permitidos", json={"plc_id": "GW", "tag": "OUT.consigna_1"}).status_code == 200
    r = cliente.post("/escritura", json={"escrituras": [{"plc_id": "GW", "tag": "OUT.consigna_1", "valor": 777}]})
    assert r.status_code == 200, r.text
    assert esperar(lambda: struct.unpack_from(">H", sim_enip.sim.datos_salida, 0)[0] == 777, 3)

    # Cambiar a Input Only (latido): se reconecta, sigue leyendo y ya no deja escribir
    r = cliente.put("/plcs/GW", json={"enip": {"conexion": "input_only", "latido": 152}})
    assert r.status_code == 200, r.text
    assert esperar(lambda: plc_conectado(cliente, "GW") and len(sim_enip.sim.conexiones) == 1
                   and not next(iter(sim_enip.sim.conexiones.values()))["dueno"], 8)
    sim_enip.sim.datos_entrada[:] = struct.pack(">4H", 1, 300, 1301, 8)
    assert esperar(lambda: _valores(cliente).get("IN.vel_maquina") == 30.0, 5)
    plc = next(p for p in cliente.get("/plcs").json()["plcs"] if p["plc_id"] == "GW")
    assert plc["enip"]["conexion"] == "input_only" and plc["enip"]["tam_entrada"] == 8      # el resto se conservó
    r = cliente.post("/escritura", json={"escrituras": [{"plc_id": "GW", "tag": "OUT.consigna_1", "valor": 1}]})
    assert r.json()["ok"] is False and "input_only" in r.json()["motivo"]
    assert struct.unpack_from(">H", sim_enip.sim.datos_salida, 0)[0] == 777

    # Al quitar el PLC se cierra la conexión de E/S en el dispositivo
    cliente.delete("/plcs/GW")
    assert esperar(lambda: not sim_enip.sim.conexiones, 3)


def test_enip_reconecta_si_el_gateway_cae(sim_enip, cliente):
    host = f"enip://127.0.0.1:{sim_enip.puerto}"
    r = cliente.post("/plcs", json={"host": host, "plc_id": "GW", "enip_tags": "estado;IN;0;UINT"})
    assert r.status_code == 200, r.text
    assert esperar(lambda: plc_conectado(cliente, "GW"), 8)
    sim_enip.llamar(sim_enip.sim.detener())                              # se "apaga" el gateway
    assert esperar(lambda: not plc_conectado(cliente, "GW"), 8)
    sim_enip.sim.datos_entrada[:2] = struct.pack(">H", 9)
    sim_enip.llamar(sim_enip.sim.iniciar())                              # vuelve
    assert esperar(lambda: plc_conectado(cliente, "GW") and _valores(cliente).get("IN.estado") == 9, 12)
    cliente.delete("/plcs/GW")


def test_enip_en_el_modelo_de_planta(sim_enip, cliente):
    """El S7-300 de Rompedora 3A/3B deja de estar SIN COMUNICACIÓN al enlazarlo por EtherNet/IP."""
    antes = cliente.get("/planta/estado/R3A").json()["maquina"]
    assert antes["estado"] == "SIN COMUNICACIÓN"
    r = cliente.put("/planta/plcs/R3A-PLC", json={
        "host": f"enip://127.0.0.1:{sim_enip.puerto}", "plc_id": "R3A-PLC", "transporte": "ethernetip",
        "enip_tags": "STATIC_2;IN;0;UINT\nSTATIC_17;IN;2;UINT;0.1\nSTATIC_3;IN;4;UINT",
        "enip": {"modo": "explicito", "entrada": 100, "salida": 150}})
    assert r.status_code == 200, r.text
    alta = cliente.post("/planta/plcs/alta", json={"solo": ["R3A-PLC"]}).json()["items"]
    assert alta == [{"plc": "R3A-PLC", "ok": True, "mensaje": alta[0]["mensaje"], "plc_id": "R3A-PLC"}], alta
    assert esperar(lambda: plc_conectado(cliente, "R3A-PLC"), 8)

    def maquina(codigo):
        return cliente.get(f"/planta/estado/{codigo}").json()["maquina"]
    assert esperar(lambda: maquina("R3A")["estado"] == "EN MARCHA", 5), maquina("R3A")["motivo"]
    m = maquina("R3A")
    assert m["plc_id"] == "R3A-PLC" and m["comunicacion"]["valida"]
    assert m["resumen"]["velocidad_principal"]["valor"] == 35.5 and m["resumen"]["horometro"]["valor"] == 1200
    estado = next(c for g in m["grupos"] for c in g["campos"] if c["tipo"] == "estado")
    assert estado["fuente"]["tag_backend"] == "IN.STATIC_2" and estado["fuente"]["resuelto"] == "nombre"
    assert maquina("R3B")["estado"] == "EN MARCHA"                      # origen compartido con R3A-PLC
    sim_enip.sim.datos_entrada[:2] = struct.pack(">H", 0)
    assert esperar(lambda: maquina("R3A")["estado"] == "DETENIDA", 5)
    # PUT /planta/plcs valida el transporte
    assert cliente.put("/planta/plcs/R3A-PLC", json={"transporte": "modbus"}).status_code == 400
    cliente.delete("/plcs/R3A-PLC")
