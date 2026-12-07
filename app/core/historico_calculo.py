# -*- coding: utf-8 -*-
"""
historico_calculo.py
====================
Las cuentas del histórico que NO son SQL: se hacen aquí, en Python puro,
para poder probarlas una a una sin base de datos.

    a_fecha / iso / para_sql     fechas: hora local sin zona, como en Plc_VR
    intervalo_bonito             tamaño de cubo «redondo» para N puntos
    tramos_de_valor              filas de una variable → tramos de valor constante
    tramos_de_estado             → tramos EN MARCHA / DETENIDA (lo demás, sin datos)
    resumir                      horas, disponibilidad y paradas de esos tramos
    repartir_por_turno           horas por turno según el horario

CÓMO SE RECONSTRUYE EL ESTADO
-----------------------------
`estado_maquina` se guarda cuando CAMBIA y, además, con un «latido» cada
pocos minutos aunque no cambie. Por eso entre dos filas seguidas el valor es
el de la primera… salvo que estén separadas más de `hueco_s`: entonces el
backend (o el PLC) estuvo sin hablar y ese rato no es ni marcha ni parada,
es SIN DATOS. A la última fila conocida antes de un hueco —o antes de
«ahora»— se le da validez `extension_s` (un latido) y no más.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.core.turnos import Horario, trocear, turno_de

MARCHA, DETENIDA = "marcha", "detenida"
Tramo = Tuple[datetime, datetime, Any]

_RE_DECIMALES = re.compile(r"(\.\d{6})\d+")
_PASOS = (1, 2, 5, 10, 15, 20, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400)


# ---------------------------------------------------------------------- #
# Fechas
# ---------------------------------------------------------------------- #
def a_fecha(valor: Any) -> Optional[datetime]:
    """
    Fecha-hora LOCAL sin zona a partir de lo que mande el cliente o devuelva
    la base: `datetime`, "2026-12-02T06:00:00", "2026-12-02 06:00:00.123",
    "2026-12-02" o con zona ("…Z", "…-05:00": se pasa a la hora local del
    servidor). None si viene vacío; ValueError si no se entiende.
    """
    if valor is None or valor == "":
        return None
    if isinstance(valor, datetime):
        dt = valor
    elif isinstance(valor, date):
        dt = datetime(valor.year, valor.month, valor.day)
    else:
        texto = str(valor).strip().replace("Z", "+00:00")
        if " " in texto and "T" not in texto:
            texto = texto.replace(" ", "T", 1)
        # Si llegan más de 6 decimales (SQL Server daba 7), se recortan: fromisoformat admite hasta 6.
        texto = _RE_DECIMALES.sub(r"\1", texto)
        try:
            dt = datetime.fromisoformat(texto)
        except ValueError as exc:
            raise ValueError(f"Fecha no válida: '{valor}'. Usa 2026-12-02T06:00:00 (hora local).") from exc
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def iso(dt: Optional[datetime]) -> Optional[str]:
    """`2026-12-02T06:00:00`: hora local, sin zona y sin decimales."""
    return dt.replace(microsecond=0).isoformat() if dt else None


def para_sql(dt: datetime) -> str:
    """`2026-12-02 06:00:00.000`: literal de fecha-hora que la base lee igual con cualquier configuración."""
    return dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


def intervalo_bonito(rango_s: float, puntos: int) -> int:
    """Segundos por cubo: el paso «redondo» más pequeño que deja como mucho `puntos` cubos."""
    puntos = max(1, int(puntos))
    minimo = max(1.0, float(rango_s) / puntos)
    for paso in _PASOS:
        if paso >= minimo:
            return paso
    return int(math.ceil(minimo / 86400.0)) * 86400


# ---------------------------------------------------------------------- #
# Filas → tramos
# ---------------------------------------------------------------------- #
def tramos_de_valor(anterior: Optional[dict], eventos: Sequence[dict], desde: datetime, hasta: datetime,
                    hueco_s: float, extension_s: float) -> List[Tramo]:
    """
    Tramos [(inicio, fin, valor)] dentro de [desde, hasta) en los que la
    variable valió lo mismo y hay constancia de ello.

    `anterior`  última fila ANTES de `desde`: {"fecha_hora", "valor"} o None.
    `eventos`   filas del rango que importan, en orden: la primera, cada
                cambio de valor, cada fila que llega tras un hueco y la última.
                Cada una {"fecha_hora", "valor", "previo", "previa"}, donde
                previo/previa son el valor y la fecha de la fila que la
                precede dentro del rango (None en la primera).
    `hueco_s`   separación entre dos filas seguidas a partir de la cual se
                entiende que no hubo datos (0 = nunca).
    `extension_s` cuánto se da por bueno un valor después de su última fila
                cuando lo que sigue es un hueco o el final de los datos.
    """
    salida: List[Tramo] = []
    if hasta <= desde:
        return salida
    ext = timedelta(seconds=max(0.0, float(extension_s)))

    def hay_hueco(a: datetime, b: datetime) -> bool:
        return bool(hueco_s) and (b - a).total_seconds() > float(hueco_s)

    def cerrar(valor: Any, a: datetime, b: datetime) -> None:
        a, b = max(a, desde), min(b, hasta)
        if b > a:
            salida.append((a, b, valor))

    filas = [{**e, "fecha_hora": a_fecha(e["fecha_hora"]), "previa": a_fecha(e.get("previa"))} for e in eventos]
    actual: Optional[Tuple[Any, datetime]] = None       # (valor, desde cuándo)
    ultima: Optional[datetime] = None                    # fecha de la última fila vista

    if anterior and anterior.get("valor") is not None:
        t_ant = a_fecha(anterior["fecha_hora"])
        primera = filas[0]["fecha_hora"] if filas else None
        if primera is not None and not hay_hueco(t_ant, primera):
            actual, ultima = (anterior["valor"], desde), t_ant       # sigue vigente al empezar el rango
        elif primera is None and not hay_hueco(t_ant, hasta):
            actual, ultima = (anterior["valor"], desde), t_ant       # rango corto sin filas nuevas
        else:
            cerrar(anterior["valor"], desde, t_ant + ext)            # vale un poco más y luego, hueco

    for e in filas:
        t, v = e["fecha_hora"], e["valor"]
        if actual is None:
            actual = (v, t)
        elif e["previa"] is not None and hay_hueco(e["previa"], t):
            cerrar(actual[0], actual[1], min(e["previa"] + ext, t))
            actual = (v, t)
        elif v != actual[0]:
            cerrar(actual[0], actual[1], t)
            actual = (v, t)
        ultima = t

    if actual is not None and ultima is not None:
        fin = hasta if not hay_hueco(ultima, hasta) else ultima + ext
        cerrar(actual[0], actual[1], fin)
    return salida


def tramos_de_estado(tramos: Sequence[Tramo], marcha_valor: int = 1) -> List[Tramo]:
    """Valor del PLC → `marcha` / `detenida`, uniendo los tramos seguidos del mismo estado."""
    salida: List[Tramo] = []
    for a, b, v in tramos:
        try:
            estado = MARCHA if int(round(float(v))) == int(marcha_valor) else DETENIDA
        except (TypeError, ValueError):
            continue
        if salida and salida[-1][2] == estado and salida[-1][1] == a:
            salida[-1] = (salida[-1][0], b, estado)
        else:
            salida.append((a, b, estado))
    return salida


def paradas_de(tramos: Sequence[Tramo], minimo_s: float = 0.0) -> List[Tuple[datetime, datetime]]:
    """Los tramos DETENIDA, de al menos `minimo_s` segundos."""
    return [(a, b) for a, b, e in tramos if e == DETENIDA and (b - a).total_seconds() >= float(minimo_s)]


def resumir(tramos: Sequence[Tramo], desde: datetime, hasta: datetime, minimo_parada_s: float = 0.0) -> dict:
    """
    Segundos en marcha, detenida y sin datos; disponibilidad; paradas.
    Todo None cuando no hay ningún tramo (no se sabe nada del rango).
    """
    marcha = sum((b - a).total_seconds() for a, b, e in tramos if e == MARCHA)
    detenida = sum((b - a).total_seconds() for a, b, e in tramos if e == DETENIDA)
    total = max(0.0, (hasta - desde).total_seconds())
    paradas = paradas_de(tramos, minimo_parada_s)
    larga = max(paradas, key=lambda p: (p[1] - p[0]).total_seconds()) if paradas else None
    if not tramos:
        return {"en_marcha_s": None, "detenida_s": None, "sin_datos_s": total, "disponibilidad_pct": None,
                "paradas": None, "mas_larga_s": None, "mas_larga_inicio": None}
    return {
        "en_marcha_s": marcha, "detenida_s": detenida, "sin_datos_s": max(0.0, total - marcha - detenida),
        "disponibilidad_pct": round(100.0 * marcha / (marcha + detenida), 2) if (marcha + detenida) > 0 else None,
        "paradas": len(paradas),
        "mas_larga_s": round((larga[1] - larga[0]).total_seconds()) if larga else None,
        "mas_larga_inicio": larga[0] if larga else None,
    }


def repartir_por_turno(tramos: Sequence[Tramo], horario: Horario) -> Dict[Optional[int], Dict[str, float]]:
    """{turno: {"marcha": s, "detenida": s}}. Con horario vacío, todo va al turno None."""
    salida: Dict[Optional[int], Dict[str, float]] = {}
    for a, b, estado in tramos:
        for n, x, y in trocear(a, b, horario):
            cubo = salida.setdefault(n, {MARCHA: 0.0, DETENIDA: 0.0})
            cubo[estado] = cubo.get(estado, 0.0) + (y - x).total_seconds()
    return salida


def turno_en(dt: datetime, horario: Horario) -> Optional[int]:
    return turno_de(dt, horario) if horario else None


def horas(segundos: Optional[float], decimales: int = 2) -> Optional[float]:
    return None if segundos is None else round(float(segundos) / 3600.0, decimales)


def dias_entre(desde: datetime, hasta: datetime) -> List[date]:
    """Días naturales que toca el rango [desde, hasta)."""
    if hasta <= desde:
        return []
    fin = (hasta - timedelta(microseconds=1)).date()
    dias, d = [], desde.date()
    while d <= fin:
        dias.append(d)
        d += timedelta(days=1)
    return dias
