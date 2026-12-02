# -*- coding: utf-8 -*-
"""
plc_simulado.py
===============
Un PLC de la planta SIMULADO con el servidor de snap7, con la lista de tags
real de `docs/planta/<PLC>_planta.json` (por defecto el de I1A: S7-1200,
13 DB). Sirve para probar de punta a punta —PLC → driver S7comm → modelo de
planta → historizador → base de datos → consultas— sin planta ni SQL Server.

    with PlcI1A() as plc:                     # o PlcSimulado("R1A-PLC")
        plc.poner("ESTADO_MAQUINA", 1)
        plc.poner("PV_VEL_HSC2", 12.5)
        … plc.host  →  "s7://127.0.0.1:<puerto>/0/1"
"""
from __future__ import annotations

import json
import socket
import struct
import time
from pathlib import Path
from typing import Any, Dict, Tuple

FICHERO = Path(__file__).resolve().parent.parent / "docs" / "planta" / "I1A-PLC_planta.json"
TAMANOS = {1: 58, 11: 136, 23: 36, 100: 76, 106: 12, 110: 26, 101: 92, 102: 92, 103: 92, 24: 12, 25: 12,
           105: 48, 107: 34}


_BYTES = {"BOOL": 1, "BYTE": 1, "SINT": 1, "USINT": 1, "CHAR": 1, "INT": 2, "UINT": 2, "WORD": 2, "DATE": 2,
          "DINT": 4, "UDINT": 4, "DWORD": 4, "REAL": 4, "TIME": 4, "TIME_OF_DAY": 4, "TOD": 4, "LREAL": 8}


class PlcSimulado:
    def __init__(self, nombre: str = "I1A-PLC") -> None:
        import snap7  # las pruebas hacen importorskip antes
        self._snap7 = snap7
        self.nombre = nombre
        self.cuerpo = json.loads((FICHERO.parent / f"{nombre}_planta.json").read_text(encoding="utf-8"))
        # Tamaño de cada DB: hasta donde llega su último tag (con holgura para los tipos largos).
        tamanos: Dict[int, int] = dict(TAMANOS) if nombre == "I1A-PLC" else {}
        if not tamanos:
            for linea in self.cuerpo["s7_tags"].splitlines():
                partes = [p.strip() for p in linea.split(";")]
                if len(partes) == 4 and partes[1].upper().startswith("DB"):
                    n, off = int(partes[1][2:]), int(partes[2].partition(".")[0])
                    tamanos[n] = max(tamanos.get(n, 0), off + _BYTES.get(partes[3].upper().split("[")[0], 260))
        self.db: Dict[int, bytearray] = {n: bytearray(t) for n, t in tamanos.items()}
        self.marcas = bytearray(256)
        # nombre → (área, DB, offset, bit, tipo). Un nombre repetido en varios DB se pide como "DB101.PORCENTAJE_ON".
        self._dir: Dict[str, Tuple[str, int, int, int, str]] = {}
        for linea in self.cuerpo["s7_tags"].splitlines():
            partes = [p.strip() for p in linea.split(";")]
            if len(partes) == 4 and partes[1].upper().startswith("DB"):
                n = int(partes[1][2:])
                off, _, bit = partes[2].partition(".")
                entrada = ("DB", n, int(off), int(bit or 0), partes[3].upper())
                self._dir.setdefault(partes[0], entrada)
                self._dir[f"DB{n}.{partes[0]}"] = entrada
            elif len(partes) == 3 and partes[1].upper().startswith("%M"):
                self._dir[partes[0]] = ("M", 0, int(partes[1][3:]), 0, partes[2].upper())
        self.host = ""
        self._srv = None

    def poner(self, nombre: str, valor: Any) -> None:
        area, n, off, bit, tipo = self._dir[nombre]
        buf = self.db[n] if area == "DB" else self.marcas
        if tipo == "BOOL":
            buf[off] = (buf[off] | (1 << bit)) if valor else (buf[off] & ~(1 << bit))
        elif tipo == "INT":
            struct.pack_into(">h", buf, off, int(valor))
        elif tipo == "DINT":
            struct.pack_into(">i", buf, off, int(valor))
        elif tipo == "REAL":
            struct.pack_into(">f", buf, off, float(valor))
        elif tipo in ("TIME_OF_DAY", "TOD"):             # "06:00" → milisegundos desde medianoche
            h, m = (int(x) for x in str(valor).split(":")[:2])
            struct.pack_into(">I", buf, off, (h * 3600 + m * 60) * 1000)
        else:
            raise ValueError(f"tipo {tipo} sin soporte en el simulador")

    def turnos(self, activo: int) -> None:
        for n, (ini, fin) in {1: ("06:00", "14:00"), 2: ("14:00", "22:00"), 3: ("22:00", "06:00")}.items():
            self.poner(f"TURNO{n}_INI", ini)
            self.poner(f"TURNO{n}_FIN", fin)
            self.poner(f"TURNO{n}_ACT", n == activo)

    def __enter__(self) -> "PlcSimulado":
        from snap7.type import SrvArea
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        puerto = s.getsockname()[1]
        s.close()
        self._srv = self._snap7.server.Server()
        for n, datos in self.db.items():
            self._srv.register_area(SrvArea.DB, n, datos)
        self._srv.register_area(SrvArea.MK, 0, self.marcas)
        self._srv.start(tcp_port=puerto)
        time.sleep(0.3)
        self.host = f"s7://127.0.0.1:{puerto}/0/1"
        return self

    def __exit__(self, *_exc) -> None:
        if self._srv is not None:
            self._srv.stop()
            self._srv.destroy()


class PlcI1A(PlcSimulado):
    def __init__(self) -> None:
        super().__init__("I1A-PLC")
