# -*- coding: utf-8 -*-
"""
datos_simulados.py
==================
Un día de lecturas INVENTADAS pero con la misma forma que deja la capa
automática del historizador, para probar las consultas del histórico con
resultados que se pueden calcular a mano:

    estado_maquina    al cambiar + un latido cada 60 s
    vel_salida        cada 10 s (12 ± 1 m/min en marcha, 0 parada)
    vel_alimentacion  cada 10 s (salida / 1,25)
    produccion_t1..3  cada 60 s solo si cambia (+ latido cada 15 min);
                      12 m por minuto en marcha; cada contador se pone a 0
                      cuando empieza su turno

EL DÍA (2026-12-01, turnos 06–14, 14–22, 22–06)
    paradas     09:00–09:20 · 13:00–13:05 · 18:30–19:15
    sin datos   02:00–02:30 (PLC sin comunicación: no hay filas de nada)
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import List, Optional, Sequence, Tuple

DIA = datetime(2026, 12, 1)
PARADAS = ((timedelta(hours=9), timedelta(hours=9, minutes=20)),
           (timedelta(hours=13), timedelta(hours=13, minutes=5)),
           (timedelta(hours=18, minutes=30), timedelta(hours=19, minutes=15)))
HUECOS = ((timedelta(hours=2), timedelta(hours=2, minutes=30)),)
TURNOS = {"1": ["06:00", "14:00"], "2": ["14:00", "22:00"], "3": ["22:00", "06:00"]}
METROS_POR_MINUTO = 12.0


def _en(tramos: Sequence[Tuple[timedelta, timedelta]], t: datetime, dia: datetime) -> bool:
    """¿Cae `t` en alguno de los tramos? Los tramos son horas del día y se repiten cada día."""
    hoy = t.replace(hour=0, minute=0, second=0, microsecond=0)
    return any(hoy + a <= t < hoy + b for a, b in tramos)


def _turno(t: datetime) -> int:
    return 1 if 6 <= t.hour < 14 else (2 if 14 <= t.hour < 22 else 3)


def dia_de_maquina(maquina: str = "I1A", dia: datetime = DIA, hasta: Optional[datetime] = None,
                   paradas: Sequence[Tuple[timedelta, timedelta]] = PARADAS,
                   huecos: Sequence[Tuple[timedelta, timedelta]] = HUECOS,
                   velocidad: str = "vel_salida", con_produccion: bool = True) -> List[tuple]:
    """Filas (maquina, variable, valor, fecha_hora, unidad) de `dia` 00:00 hasta `hasta` (defecto, 24 h)."""
    fin = hasta or dia + timedelta(days=1)
    filas: List[tuple] = []
    contadores = {1: 0.0, 2: 0.0, 3: 2000.0}          # el T3 viene contando desde las 22:00 de la víspera
    escrito = {1: (None, None), 2: (None, None), 3: (None, None)}     # (valor, cuándo) de la última fila
    estado_previo, turno_previo, latido = None, None, None
    t, k = dia, 0
    while t < fin:
        if _en(huecos, t, dia):
            estado_previo = None                       # al volver, se escribe el estado de nuevo
            t += timedelta(seconds=1)
            continue
        marcha = not _en(paradas, t, dia)
        estado = 1.0 if marcha else 0.0
        if estado != estado_previo or (t - latido).total_seconds() >= 60:
            filas.append((maquina, "estado_maquina", estado, t, ""))
            estado_previo, latido = estado, t
        if t.second % 10 == 0:
            v = (12.0 + math.sin(k / 40.0)) if marcha else 0.0
            filas.append((maquina, velocidad, round(v, 3), t, "m/min"))
            if velocidad == "vel_salida":
                filas.append((maquina, "vel_alimentacion", round(v / 1.25, 3), t, "m/min"))
            k += 1
        if con_produccion and t.second == 0:
            n = _turno(t)
            if n != turno_previo:
                if turno_previo is not None:
                    contadores[n] = 0.0                # empieza el turno: su contador se reinicia
                turno_previo = n
            elif marcha:
                contadores[n] += METROS_POR_MINUTO
            for i in (1, 2, 3):
                valor, cuando = escrito[i]
                if valor != contadores[i] or (t - cuando).total_seconds() >= 900:
                    filas.append((maquina, f"produccion_t{i}", contadores[i], t, "m"))
                    escrito[i] = (contadores[i], t)
        t += timedelta(seconds=1)
    return filas
