# -*- coding: utf-8 -*-
"""
simulador_s7.py
===============
Servidor S7comm (snap7) que IMITA un S7-1200 sin OPC UA, para probar el
driver S7comm sin un PLC real. Publica el DB1 con esta estructura
(acceso estándar, offsets reales):

    temperatura;DB1;0;REAL      oscila
    marcha;DB1;4.0;BOOL         alterna cada 5 s
    paro;DB1;4.1;BOOL           fijo
    contador;DB1;6;DINT         cuenta
    setpoint;DB1;10;REAL        escribible (POST /escritura)
    velocidad;DB1;14;INT        escribible
    texto;DB1;16;STRING[20]     fijo
    turno1_ini;DB1;38;TIME_OF_DAY   06:00:00 (hora del día, como DB_DATA.TURNOn_INI)
    turno1_fin;DB1;42;TIME_OF_DAY   14:00:00
    vel_alim;%MD202;REAL        marcas (área M), como TAG_29 del proyecto PSI TOPS
    marcha_m;M10.1;BOOL         bit de marca, alterna cada 5 s

Uso (con el venv activado):
    python tools/simulador_s7.py                  # puerto 102 (en Linux requiere root o CAP_NET_BIND)
    python tools/simulador_s7.py --puerto 1102    # y en el alta: "host": "s7://127.0.0.1:1102/0/1"

Alta en el backend:
    POST /plcs  {"host": "127.0.0.1", "transporte": "s7comm", "slot": 1, "nombre": "Sim1200",
                 "s7_tags": "<la lista que imprime este script>"}
"""
from __future__ import annotations

import argparse
import math
import struct
import time

import snap7
from snap7.type import SrvArea

S7_TAGS = ("temperatura;DB1;0;REAL\nmarcha;DB1;4.0;BOOL\nparo;DB1;4.1;BOOL\n"
           "contador;DB1;6;DINT\nsetpoint;DB1;10;REAL\nvelocidad;DB1;14;INT\n"
           "texto;DB1;16;STRING[20]\nturno1_ini;DB1;38;TIME_OF_DAY\nturno1_fin;DB1;42;TIME_OF_DAY\n"
           "vel_alim;%MD202;REAL\nmarcha_m;M10.1;BOOL")


def main(puerto: int) -> None:
    # Un bytearray: el servidor de python-snap7 3.x lo guarda por referencia,
    # así que lo que se escriba aquí (o lo que escriba un cliente) se ve al instante.
    datos = bytearray(48)
    # Valores iniciales.
    struct.pack_into(">f", datos, 10, 50.0)       # setpoint
    struct.pack_into(">h", datos, 14, 1200)       # velocidad
    texto = b"Simulador S7"
    datos[16] = 20
    datos[17] = len(texto)
    for k, b in enumerate(texto):
        datos[18 + k] = b
    struct.pack_into(">I", datos, 38, 6 * 3600 * 1000)    # turno1_ini 06:00:00 (ms desde medianoche)
    struct.pack_into(">I", datos, 42, 14 * 3600 * 1000)   # turno1_fin 14:00:00
    # Área de marcas (M): 256 bytes; MD202 = REAL, M10.1 = BOOL.
    marcas = bytearray(256)
    struct.pack_into(">f", marcas, 202, 35.5)

    server = snap7.server.Server()
    server.register_area(SrvArea.DB, 1, datos)
    server.register_area(SrvArea.MK, 0, marcas)
    server.start(tcp_port=puerto)
    print(f"Simulador S7-1200 (snap7) escuchando en el puerto {puerto} · DB1 de 48 bytes + 256 bytes de "
          f"marcas (Ctrl+C para parar)")
    print("Lista de tags para POST /plcs (s7_tags):")
    print(S7_TAGS)
    i = 0
    try:
        while True:
            time.sleep(1)
            i += 1
            struct.pack_into(">f", datos, 0, round(20 + 5 * math.sin(i / 10), 2))
            struct.pack_into(">i", datos, 6, i)
            struct.pack_into(">f", marcas, 202, round(30 + 10 * math.cos(i / 15), 2))   # vel_alim
            if i % 5 == 0:
                datos[4] ^= 0b01     # marcha alterna; paro (bit 1) no se toca
                marcas[10] ^= 0b10   # marcha_m (M10.1) alterna
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
        server.destroy()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Simulador S7comm tipo S7-1200")
    ap.add_argument("--puerto", type=int, default=102)
    main(ap.parse_args().puerto)
