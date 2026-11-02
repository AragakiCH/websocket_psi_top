# -*- coding: utf-8 -*-
"""
intervalos_store.py
===================
Periodo de muestreo POR VARIABLE, por PLC (`datos/intervalos.json`):

    {"192.168.0.1": {"*": 1000, "DB_Datos.temperatura": 500, "DB_Datos.presion": 4000}}

La clave "*" es el valor por defecto de ese PLC (si no está, manda
PLC_SAMPLING_INTERVAL_MS / PLC_S7_POLL_INTERVAL_MS). El resto son
`full_name` de tags. Se aplica en caliente al cambiarlo (re-suscripción
sin reconectar) y se vuelve a aplicar en cada reconexión.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Dict

from app.stores.base import escribir_json_atomico, leer_json_tolerante

logger = logging.getLogger("intervalos_store")

MINIMO_MS = 50
MAXIMO_MS = 3_600_000


class IntervalosStore:
    def __init__(self, carpeta: Path) -> None:
        self.ruta = carpeta / "intervalos.json"
        self._lock = threading.Lock()
        crudo = leer_json_tolerante(self.ruta, {})
        self._datos: Dict[str, Dict[str, int]] = {}
        if isinstance(crudo, dict):
            for plc, d in crudo.items():
                if isinstance(d, dict):
                    self._datos[str(plc)] = {str(k): int(v) for k, v in d.items()
                                             if isinstance(v, (int, float)) and v > 0}

    def cargar(self, plc_id: str) -> Dict[str, int]:
        return dict(self._datos.get(plc_id, {}))

    def guardar(self, plc_id: str, intervalos: Dict[str, int], reemplazar: bool = False) -> Dict[str, int]:
        limpio: Dict[str, int] = {}
        for k, v in (intervalos or {}).items():
            k = str(k).strip()
            if not k:
                continue
            if v is None:
                continue               # None = quitar esa clave (ver abajo)
            ms = int(v)
            if not (MINIMO_MS <= ms <= MAXIMO_MS):
                raise ValueError(f"'{k}': {ms} ms fuera de rango ({MINIMO_MS}..{MAXIMO_MS}).")
            limpio[k] = ms
        with self._lock:
            actual = {} if reemplazar else dict(self._datos.get(plc_id, {}))
            for k, v in (intervalos or {}).items():
                if v is None:
                    actual.pop(str(k).strip(), None)
            actual.update(limpio)
            if actual:
                self._datos[plc_id] = actual
            else:
                self._datos.pop(plc_id, None)
            self._volcar()
        return dict(actual)

    def borrar(self, plc_id: str) -> None:
        with self._lock:
            if self._datos.pop(plc_id, None) is not None:
                self._volcar()

    def _volcar(self) -> None:
        try:
            escribir_json_atomico(self.ruta, self._datos)
        except Exception as exc:  # noqa: BLE001
            logger.error("No se pudo guardar intervalos.json: %s", exc)
