# -*- coding: utf-8 -*-
"""
simulador_enip.py
=================
Simulador de un ADAPTADOR EtherNet/IP, como un gateway PROFIBUS DP ↔
EtherNet/IP delante de un S7-300: para probar el driver `ethernetip` del
backend sin el equipo real.

Por defecto imita lo que hay en planta: el "PLC" envía a la PC 4 números
UInt (8 bytes, big-endian como un S7) y la PC puede enviarle otros 4.

    ENTRADA (assembly 100, 8 bytes, PLC → PC)
        byte 0-1  estado        0 / 1, alterna cada 10 s
        byte 2-3  vel_maquina   velocidad × 10 (355 = 35,5 m/min)
        byte 4-5  horometro     horas, sube 1 cada 5 s
        byte 6-7  contador      sube 1 cada segundo
    SALIDA  (assembly 150, 8 bytes, PC → PLC)   lo que escriba el backend
    LATIDO  (assembly 152)  conexión Input Only     ·  (153) Listen Only
    CONFIG  (assembly 151)

Atiende las dos formas de leer: explícita (Get/Set_Attribute_Single sobre el
Assembly) e implícita (Forward_Open + E/S cíclica por UDP).

Uso (con el venv activado):
    python tools/simulador_enip.py                      # TCP 44818, UDP 2222
    python tools/simulador_enip.py --puerto 44819 --udp 2223 --tam-entrada 16

Alta en el backend (el script imprime el cuerpo exacto al arrancar):
    POST /plcs {"host": "127.0.0.1", "transporte": "ethernetip", "plc_id": "SIM_ENIP",
                "enip_tags": "estado;IN;0;UINT\\nvel_maquina;IN;2;UINT;0.1\\n…",
                "enip": {"modo": "explicito", "entrada": 100, "salida": 150}}
Si backend y simulador están en la MISMA máquina y quieres modo implícito,
los dos no pueden usar el UDP 2222: arranca el backend con
PLC_ENIP_UDP_PUERTO=2223 (el simulador le envía al puerto que el backend pide).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import struct
import time
from typing import Dict, Optional, Tuple

_CAB = struct.Struct("<HHII8sI")

TAGS_EJEMPLO = ("estado;IN;0;UINT\nvel_maquina;IN;2;UINT;0.1\nhorometro;IN;4;UINT\ncontador;IN;6;UINT\n"
                "consigna_1;OUT;0;UINT\nconsigna_2;OUT;2;UINT\nconsigna_3;OUT;4;UINT\nconsigna_4;OUT;6;UINT")


def _leer_ruta(ruta: bytes) -> Dict[str, list]:
    """EPATH → {"clase": [..], "instancia": [..], "atributo": [..], "punto": [..]}"""
    salida: Dict[str, list] = {"clase": [], "instancia": [], "atributo": [], "punto": []}
    nombres = {0x20: "clase", 0x24: "instancia", 0x30: "atributo", 0x2C: "punto"}
    i = 0
    while i < len(ruta):
        seg = ruta[i]
        base = seg & 0xFC
        if base not in nombres:
            break
        if seg & 0x03 == 0:
            salida[nombres[base]].append(ruta[i + 1])
            i += 2
        else:
            salida[nombres[base]].append(struct.unpack_from("<H", ruta, i + 2)[0])
            i += 4
    return salida


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, sim: "SimuladorEnip") -> None:
        self.sim = sim
        self.transporte: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport) -> None:
        self.transporte = transport

    def datagram_received(self, data: bytes, addr) -> None:
        self.sim._udp_recibido(data, addr)


class SimuladorEnip:
    def __init__(self, host: str = "127.0.0.1", puerto: int = 44818, puerto_udp: int = 2222,
                 entrada: int = 100, salida: int = 150, config: int = 151, latido: int = 152, escucha: int = 153,
                 tam_entrada: int = 8, tam_salida: int = 8, animar: bool = True,
                 permitir_set_salida: bool = True, permitir_leer_salida: bool = True) -> None:
        self.host, self.puerto, self.puerto_udp = host, puerto, puerto_udp
        self.entrada, self.salida, self.config, self.latido, self.escucha = entrada, salida, config, latido, escucha
        self.datos_entrada = bytearray(tam_entrada)
        self.datos_salida = bytearray(tam_salida)
        self.animar = animar
        self.permitir_set_salida = permitir_set_salida
        self.permitir_leer_salida = permitir_leer_salida
        self.conexiones: Dict[int, dict] = {}        # id_o2t -> conexión
        self.paquetes_rx = 0
        self.paquetes_tx = 0
        self.run_idle = None                          # último valor de la cabecera run/idle recibido
        self._servidor: Optional[asyncio.AbstractServer] = None
        self._udp: Optional[_Udp] = None
        self._tareas: list = []
        self._escritores: set = set()
        self._sesion = 0

    # ------------------------------------------------------------------ #
    async def iniciar(self) -> None:
        bucle = asyncio.get_running_loop()
        self._servidor = await asyncio.start_server(self._cliente, self.host, self.puerto)
        self._udp = _Udp(self)
        await bucle.create_datagram_endpoint(lambda: self._udp, local_addr=(self.host, self.puerto_udp))
        if self.animar:
            self._tareas.append(asyncio.create_task(self._proceso()))

    async def detener(self) -> None:
        for c in list(self.conexiones.values()):
            c["tarea"].cancel()
        self.conexiones.clear()
        for t in self._tareas:
            t.cancel()
        for w in list(self._escritores):
            try:
                w.close()
            except Exception:  # noqa: BLE001
                pass
        if self._servidor is not None:
            self._servidor.close()
            try:
                await asyncio.wait_for(self._servidor.wait_closed(), 1.0)
            except Exception:  # noqa: BLE001
                pass
        if self._udp is not None and self._udp.transporte is not None:
            self._udp.transporte.close()

    def poner_uint(self, indice: int, valor: int) -> None:
        """Escribe el UInt nº `indice` (0..) de la entrada, big-endian como un S7."""
        struct.pack_into(">H", self.datos_entrada, indice * 2, valor & 0xFFFF)

    async def _proceso(self) -> None:
        """El "PLC": actualiza la entrada cada 100 ms."""
        inicio = time.monotonic()
        try:
            while True:
                t = time.monotonic() - inicio
                if len(self.datos_entrada) >= 8:
                    self.poner_uint(0, int(t // 10) % 2)
                    self.poner_uint(1, int(round((35 + 5 * math.sin(t / 6)) * 10)))
                    self.poner_uint(2, 1200 + int(t // 5))
                    self.poner_uint(3, int(t) & 0xFFFF)
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------ #
    # TCP: encapsulación + mensajería explícita + Forward_Open/Close
    # ------------------------------------------------------------------ #
    async def _cliente(self, lector: asyncio.StreamReader, escritor: asyncio.StreamWriter) -> None:
        self._escritores.add(escritor)
        par = escritor.get_extra_info("peername")
        sesion = 0
        try:
            while True:
                cab = await lector.readexactly(_CAB.size)
                cmd, longitud, ses, _estado, ctx, _opc = _CAB.unpack(cab)
                cuerpo = await lector.readexactly(longitud) if longitud else b""
                estado, resp = 0, b""
                if cmd == 0x65:                                  # RegisterSession
                    self._sesion += 1
                    sesion = ses = self._sesion
                    resp = cuerpo[:4] or struct.pack("<HH", 1, 0)
                elif cmd == 0x66:                                # UnRegisterSession
                    break
                elif cmd == 0x63:                                # ListIdentity
                    resp = self._identidad()
                elif cmd == 0x6F:                                # SendRRData
                    if ses != sesion or not sesion:
                        estado = 0x0064
                    else:
                        resp = self._send_rr_data(cuerpo, par[0] if par else "127.0.0.1")
                else:
                    estado = 0x0001
                escritor.write(_CAB.pack(cmd, len(resp), ses, estado, ctx, 0) + resp)
                await escritor.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self._escritores.discard(escritor)
            try:
                escritor.close()
            except Exception:  # noqa: BLE001
                pass

    def _identidad(self) -> bytes:
        nombre = b"Simulador gateway DP/EIP"
        item = struct.pack("<H", 1) + struct.pack(">HH4s8s", 2, self.puerto, bytes(4), bytes(8)) + \
            struct.pack("<HHHBBHI", 0xFFFE, 12, 4242, 1, 0, 0x0030, 0x12345678) + bytes([len(nombre)]) + nombre + b"\x03"
        return struct.pack("<HHH", 1, 0x000C, len(item)) + item

    def _send_rr_data(self, cuerpo: bytes, ip_origen: str) -> bytes:
        n = struct.unpack_from("<H", cuerpo, 6)[0]
        pos, mensaje, puerto_udp = 8, b"", 2222
        for _ in range(n):
            tipo, longitud = struct.unpack_from("<HH", cuerpo, pos)
            pos += 4
            if tipo == 0x00B2:
                mensaje = cuerpo[pos:pos + longitud]
            elif tipo == 0x8001 and longitud >= 4:              # Sockaddr Info T→O: puerto pedido por el originador
                puerto_udp = struct.unpack_from(">H", cuerpo, pos + 2)[0] or 2222
            pos += longitud
        respuesta = self._cip(mensaje, ip_origen, puerto_udp)
        return struct.pack("<IHH", 0, 0, 2) + struct.pack("<HH", 0, 0) + struct.pack("<HH", 0x00B2, len(respuesta)) + respuesta

    @staticmethod
    def _resp(servicio: int, estado: int = 0, datos: bytes = b"", extendido: Tuple[int, ...] = ()) -> bytes:
        return bytes((servicio | 0x80, 0, estado, len(extendido))) + b"".join(struct.pack("<H", e) for e in extendido) + datos

    def _cip(self, mensaje: bytes, ip_origen: str, puerto_udp: int) -> bytes:
        servicio, palabras = mensaje[0], mensaje[1]
        ruta = _leer_ruta(mensaje[2:2 + 2 * palabras])
        datos = mensaje[2 + 2 * palabras:]
        clase = ruta["clase"][0] if ruta["clase"] else 0
        inst = ruta["instancia"][0] if ruta["instancia"] else 0
        attr = ruta["atributo"][0] if ruta["atributo"] else 0
        if clase == 0x04 and servicio in (0x0E, 0x10):
            if inst == self.entrada:
                buf, escribible = self.datos_entrada, False
            elif inst == self.salida:
                buf, escribible = self.datos_salida, self.permitir_set_salida
                if servicio == 0x0E and not self.permitir_leer_salida:
                    return self._resp(servicio, 0x08)
            else:
                return self._resp(servicio, 0x05)
            if servicio == 0x0E:
                if attr == 3:
                    return self._resp(servicio, 0, bytes(buf))
                if attr == 4:
                    return self._resp(servicio, 0, struct.pack("<H", len(buf)))
                return self._resp(servicio, 0x14)
            if attr != 3:
                return self._resp(servicio, 0x14)
            if not escribible:
                return self._resp(servicio, 0x0E)
            if any(c["dueno"] for c in self.conexiones.values()):
                return self._resp(servicio, 0x10)        # hay un scanner dueño: las salidas son suyas
            if len(datos) < len(buf):
                return self._resp(servicio, 0x13)
            if len(datos) > len(buf):
                return self._resp(servicio, 0x15)
            buf[:] = datos
            return self._resp(servicio)
        if clase == 0x06 and servicio == 0x54:
            return self._forward_open(datos, ip_origen, puerto_udp)
        if clase == 0x06 and servicio == 0x4E:
            return self._forward_close(datos)
        return self._resp(servicio, 0x08 if clase in (0x01, 0x04, 0x06) else 0x05)

    def _forward_open(self, d: bytes, ip_origen: str, puerto_udp: int) -> bytes:
        srv = 0x54
        (_pt, _ticks, _id_o2t, id_t2o, serie, fab, serie_orig, mult, _res,
         rpi_o2t, par_o2t, rpi_t2o, par_t2o, _disparo, palabras) = struct.unpack_from("<BBIIHHIB3sIHIHBB", d, 0)
        ruta = _leer_ruta(d[36:36 + 2 * palabras])
        puntos = ruta["punto"]
        resto = struct.pack("<HHI", serie, fab, serie_orig) + bytes((0, 0))     # cuerpo de la respuesta de error
        if len(puntos) != 2 or not ruta["instancia"]:
            return self._resp(srv, 0x01, resto, (0x0315,))
        o2t, t2o = puntos
        tam_o2t, tam_t2o = par_o2t & 0x1FF, par_t2o & 0x1FF
        if t2o != self.entrada:
            return self._resp(srv, 0x01, resto, (0x012B,))
        if tam_t2o != len(self.datos_entrada) + 2:
            return self._resp(srv, 0x01, resto, (0x0128, len(self.datos_entrada) + 2))
        if o2t == self.salida:
            dueno, cabecera = True, None
            if tam_o2t == len(self.datos_salida) + 6:
                cabecera = True
            elif tam_o2t == len(self.datos_salida) + 2:
                cabecera = False
            else:
                return self._resp(srv, 0x01, resto, (0x0127, len(self.datos_salida) + 6))
            if any(c["dueno"] for c in self.conexiones.values()):
                return self._resp(srv, 0x01, resto, (0x0106,))
        elif o2t in (self.latido, self.escucha):
            dueno, cabecera = False, False
            if tam_o2t not in (0, 2):
                return self._resp(srv, 0x01, resto, (0x0127, 2))
            if o2t == self.escucha and not self.conexiones:
                return self._resp(srv, 0x01, resto, (0x0119,))
        else:
            return self._resp(srv, 0x01, resto, (0x012A,))
        id_o2t = random.randint(0x10000000, 0x7FFFFFFF)
        con = {"id_o2t": id_o2t, "id_t2o": id_t2o, "serie": serie, "fab": fab, "serie_orig": serie_orig,
               "dueno": dueno, "cabecera": cabecera, "destino": (ip_origen, puerto_udp),
               "periodo": max(0.002, rpi_t2o / 1e6), "timeout": max(0.5, rpi_o2t / 1e6 * 4 * (2 ** (mult & 7))),
               "ultima_rx": time.monotonic(), "sec": 0}
        con["tarea"] = asyncio.create_task(self._producir(con))
        self.conexiones[id_o2t] = con
        return self._resp(srv, 0, struct.pack("<IIHHIIIBB", id_o2t, id_t2o, serie, fab, serie_orig, rpi_o2t, rpi_t2o, 0, 0))

    def _forward_close(self, d: bytes) -> bytes:
        _pt, _ticks, serie, fab, serie_orig = struct.unpack_from("<BBHHI", d, 0)
        for id_o2t, c in list(self.conexiones.items()):
            if (c["serie"], c["fab"], c["serie_orig"]) == (serie, fab, serie_orig):
                c["tarea"].cancel()
                self.conexiones.pop(id_o2t, None)
                return self._resp(0x4E, 0, struct.pack("<HHIBB", serie, fab, serie_orig, 0, 0))
        return self._resp(0x4E, 0x01, struct.pack("<HHIBB", serie, fab, serie_orig, 0, 0), (0x0107,))

    # ------------------------------------------------------------------ #
    # UDP: E/S cíclica
    # ------------------------------------------------------------------ #
    async def _producir(self, con: dict) -> None:
        """Envía la entrada (T→O) cada periodo. Si el originador calla más del timeout, cierra la conexión."""
        try:
            while True:
                if time.monotonic() - con["ultima_rx"] > con["timeout"]:
                    self.conexiones.pop(con["id_o2t"], None)
                    return
                con["sec"] += 1
                carga = struct.pack("<H", con["sec"] & 0xFFFF) + bytes(self.datos_entrada)
                paquete = struct.pack("<HHHIIHH", 2, 0x8002, 8, con["id_t2o"], con["sec"], 0x00B1, len(carga)) + carga
                if self._udp is not None and self._udp.transporte is not None:
                    self._udp.transporte.sendto(paquete, con["destino"])
                    self.paquetes_tx += 1
                await asyncio.sleep(con["periodo"])
        except asyncio.CancelledError:
            pass

    def _udp_recibido(self, data: bytes, _addr) -> None:
        try:
            n = struct.unpack_from("<H", data, 0)[0]
            pos, id_con, carga = 2, None, None
            for _ in range(n):
                tipo, longitud = struct.unpack_from("<HH", data, pos)
                pos += 4
                if tipo == 0x8002:
                    id_con = struct.unpack_from("<I", data, pos)[0]
                elif tipo == 0x00B1:
                    carga = data[pos:pos + longitud]
                pos += longitud
        except struct.error:
            return
        con = self.conexiones.get(id_con)
        if con is None or carga is None:
            return
        con["ultima_rx"] = time.monotonic()
        self.paquetes_rx += 1
        if con["dueno"]:
            cuerpo = carga[2:]
            if con["cabecera"]:
                self.run_idle = struct.unpack_from("<I", cuerpo, 0)[0]
                cuerpo = cuerpo[4:]
            if len(cuerpo) == len(self.datos_salida):
                self.datos_salida[:] = cuerpo


async def _main(args) -> None:
    sim = SimuladorEnip(args.host, args.puerto, args.udp, args.entrada, args.salida, tam_entrada=args.tam_entrada,
                        tam_salida=args.tam_salida)
    await sim.iniciar()
    print(f"Simulador EtherNet/IP en {args.host} · TCP {args.puerto} · UDP {args.udp}")
    print(f"  entrada: assembly {sim.entrada} ({len(sim.datos_entrada)} bytes) · salida: assembly {sim.salida} "
          f"({len(sim.datos_salida)} bytes) · config {sim.config} · latido {sim.latido} · listen only {sim.escucha}")
    cuerpo = {"host": args.host if args.host != "0.0.0.0" else "127.0.0.1", "puerto": args.puerto,
              "transporte": "ethernetip", "plc_id": "SIM_ENIP", "enip_tags": TAGS_EJEMPLO,
              "enip": {"modo": "explicito", "entrada": sim.entrada, "salida": sim.salida}}
    print("\nAlta en el backend (modo explícito):\n  POST /plcs\n  " + json.dumps(cuerpo, ensure_ascii=False))
    cuerpo["enip"] = {"modo": "implicito", "conexion": "exclusive_owner", "entrada": sim.entrada, "salida": sim.salida,
                      "config": sim.config, "tam_entrada": len(sim.datos_entrada), "tam_salida": len(sim.datos_salida),
                      "rpi_ms": 100, "puerto_udp": args.udp}
    print("\nO en modo implícito (scanner):\n  " + json.dumps(cuerpo["enip"], ensure_ascii=False))
    print("\nCtrl+C para parar.")
    try:
        while True:
            await asyncio.sleep(2)
            est, vel, hor, cont = struct.unpack_from(">4H", sim.datos_entrada, 0) if len(sim.datos_entrada) >= 8 else (0, 0, 0, 0)
            print(f"  IN estado={est} vel={vel / 10:.1f} horometro={hor} contador={cont} | OUT {sim.datos_salida.hex(' ')} "
                  f"| conexiones E/S: {len(sim.conexiones)} (rx {sim.paquetes_rx}, tx {sim.paquetes_tx})", flush=True)
    finally:
        await sim.detener()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Simulador de adaptador EtherNet/IP (gateway PROFIBUS DP ↔ EtherNet/IP)")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--puerto", type=int, default=44818)
    ap.add_argument("--udp", type=int, default=2222)
    ap.add_argument("--entrada", type=int, default=100)
    ap.add_argument("--salida", type=int, default=150)
    ap.add_argument("--tam-entrada", type=int, default=8)
    ap.add_argument("--tam-salida", type=int, default=8)
    try:
        asyncio.run(_main(ap.parse_args()))
    except KeyboardInterrupt:
        pass
