# -*- coding: utf-8 -*-
"""
turnos.py
=========
El HORARIO de turnos de la planta (T1 06:00–14:00, T2 14:00–22:00,
T3 22:00–06:00…) y las cuentas que se hacen con él, sin tocar ni el PLC ni
la base de datos:

    turno_de(dt, horario)        qué turno corresponde a una fecha-hora
    limites(n, dt, horario)      inicio y fin (fecha-hora) del turno n que
                                 contiene —o es el más cercano a— dt
    trocear(a, b, horario)       parte un intervalo por los cambios de turno

Un horario es `{1: (time, time), 2: (...), 3: (...)}`. Un turno puede cruzar
la medianoche (22:00–06:00). Todas las fechas son hora LOCAL sin zona, que
es como se guardan en `Plc_VR.fecha_hora`.

El horario sale del PLC (TURNOn_INI / TURNOn_FIN, que `Planta` va
recordando) o, si no se ha leído nunca, de `parametros.turnos` del modelo.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

Horario = Dict[int, Tuple[time, time]]

_RE_HORA = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?")


def a_hora(valor: Any) -> Optional[time]:
    """
    "06:00:00", "6:00", "TOD#06:00:00", `time`, o milisegundos desde
    medianoche (el TIME_OF_DAY crudo de un S7) → `time`. None si no se entiende.
    """
    if isinstance(valor, time):
        return valor.replace(microsecond=0)
    if isinstance(valor, bool) or valor is None:
        return None
    if isinstance(valor, (int, float)):
        ms = int(valor)
        if 0 <= ms < 86_400_000:
            s = ms // 1000
            return time(s // 3600, (s // 60) % 60, s % 60)
        return None
    m = _RE_HORA.search(str(valor))
    if not m:
        return None
    h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if h > 23 or mi > 59 or s > 59:
        return None
    return time(h, mi, s)


def horario_desde(pares: Dict[Any, Any]) -> Horario:
    """
    `{1: ("06:00", "14:00"), "2": ["14:00", "22:00"], "T3": {"inicio": "22:00", "fin": "06:00"}}`
    → horario. Se descartan los turnos sin inicio o fin, y los que empiezan y
    acaban a la misma hora (en el PLC, un turno sin programar: 00:00–00:00).
    """
    salida: Horario = {}
    for clave, par in (pares or {}).items():
        m = re.search(r"(\d)", str(clave))
        if not m:
            continue
        if isinstance(par, dict):
            ini, fin = par.get("inicio"), par.get("fin")
        elif isinstance(par, (list, tuple)) and len(par) >= 2:
            ini, fin = par[0], par[1]
        else:
            continue
        a, b = a_hora(ini), a_hora(fin)
        if a is None or b is None or a == b:
            continue
        salida[int(m.group(1))] = (a, b)
    return salida


def como_texto(horario: Horario) -> Dict[str, Dict[str, str]]:
    """`{"T1": {"inicio": "06:00", "fin": "14:00"}, …}` para devolver por la API o guardar."""
    return {f"T{n}": {"inicio": a.strftime("%H:%M"), "fin": b.strftime("%H:%M")}
            for n, (a, b) in sorted(horario.items())}


def _contiene(par: Tuple[time, time], hora: time) -> bool:
    ini, fin = par
    if ini < fin:
        return ini <= hora < fin
    return hora >= ini or hora < fin        # cruza la medianoche


def turno_de(dt: datetime, horario: Horario) -> Optional[int]:
    """Turno al que pertenece `dt` según el horario (None si cae en un hueco o no hay horario)."""
    hora = dt.time()
    for n in sorted(horario):
        if _contiene(horario[n], hora):
            return n
    return None


def limites(n: Optional[int], dt: datetime, horario: Horario) -> Optional[Tuple[datetime, datetime]]:
    """
    (inicio, fin) del turno `n` que contiene a `dt`. Si `dt` no cae dentro de
    ese turno (el PLC cambia de turno unos segundos antes o después que el
    reloj del servidor), devuelve la ocurrencia más cercana.
    """
    if n is None or n not in horario:
        return None
    ini, fin = horario[n]
    candidatos = []
    for dia in (dt.date() - timedelta(days=1), dt.date(), dt.date() + timedelta(days=1)):
        a = datetime.combine(dia, ini)
        b = datetime.combine(dia, fin)
        if fin <= ini:
            b += timedelta(days=1)
        candidatos.append((a, b))
    for a, b in candidatos:
        if a <= dt < b:
            return a, b
    return min(candidatos, key=lambda ab: min(abs((dt - ab[0]).total_seconds()), abs((dt - ab[1]).total_seconds())))


def _fronteras(dia: date, horario: Horario) -> List[datetime]:
    return [datetime.combine(dia, h) for par in horario.values() for h in par]


def trocear(a: datetime, b: datetime, horario: Horario) -> List[Tuple[Optional[int], datetime, datetime]]:
    """
    Parte [a, b) en tramos de un solo turno: [(turno | None, inicio, fin)].
    Sin horario devuelve un único tramo con turno None.
    """
    if b <= a:
        return []
    if not horario:
        return [(None, a, b)]
    salida: List[Tuple[Optional[int], datetime, datetime]] = []
    t = a
    while t < b:
        siguientes = [f for dia in (t.date(), t.date() + timedelta(days=1)) for f in _fronteras(dia, horario) if f > t]
        fin = min(min(siguientes), b) if siguientes else b
        n = turno_de(t, horario)
        if salida and salida[-1][0] == n and salida[-1][2] == t:
            salida[-1] = (n, salida[-1][1], fin)
        else:
            salida.append((n, t, fin))
        t = fin
    return salida
