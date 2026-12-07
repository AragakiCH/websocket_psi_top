# -*- coding: utf-8 -*-
"""
historico_consultas.py
======================
Lo que la aplicación pregunta al HISTÓRICO, ya resuelto: series reducidas
para las gráficas, y el resumen por rango (horas en marcha / detenida,
disponibilidad, paradas, producción) por máquina, por día y por turno.

Une tres cosas:
  * el MODELO DE PLANTA, que dice qué variable es el estado, cuál la
    velocidad principal y cuáles los contadores de producción de cada
    máquina, su unidad y su factor, y de qué máquina lee una que comparte PLC
    (I3A → I1A);
  * `HistoricoRepo`, que agrupa y filtra en la base de datos (PostgreSQL);
  * `historico_calculo`, que hace las cuentas (tramos de estado, turnos).

REGLAS
  * Fechas: hora local sin zona (`2026-12-02T06:00:00`), en la entrada y en
    la salida.
  * `Plc_VR` guarda el valor crudo del PLC; aquí se entrega ya multiplicado
    por el `factor` de la variable (minutos → horas) y con su unidad.
  * Lo que no se puede calcular va a `null` con su `motivo`. Nunca a cero.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.core.historico_calculo import (
    DETENIDA,
    MARCHA,
    Tramo,
    a_fecha,
    dias_entre,
    horas,
    intervalo_bonito,
    iso,
    para_sql,
    paradas_de,
    repartir_por_turno,
    resumir,
    tramos_de_estado,
    tramos_de_valor,
    turno_en,
)
from app.core.turnos import Horario, como_texto

AGREGACIONES = ("promedio", "ultimo", "cambios")
PUNTOS_DEFECTO, PUNTOS_MAX = 600, 2000
SERIES_MAX = 40
VARIABLE_ESTADO = "estado_maquina"
VARIABLES_PRODUCCION = ("produccion_t1", "produccion_t2", "produccion_t3")


def _num(v: Any, factor: float = 1.0, decimales: int = 4) -> Optional[float]:
    if v is None:
        return None
    return round(float(v) * float(factor or 1.0), decimales)


class ConsultasHistorico:
    def __init__(self, repo: Any, planta: Any, latido_fn: Optional[Callable[[], float]] = None,
                 ahora_fn: Optional[Callable[[], datetime]] = None) -> None:
        self._repo = repo
        self._planta = planta
        self._latido_fn = latido_fn or (lambda: 300.0)
        self._ahora = ahora_fn or datetime.now

    # ------------------------------------------------------------------ #
    # Resolución contra el modelo de planta
    # ------------------------------------------------------------------ #
    def _maquina(self, codigo: str) -> dict:
        """Máquina pedida → de qué máquina son sus datos y qué dice el modelo de ella."""
        modelo = self._planta.modelo.maquina(codigo)
        if modelo is None:
            return {"maquina": codigo, "maquina_datos": codigo, "modelo": None, "datos": None}
        datos = self._planta.modelo.maquina(modelo.maquina_fuente) if modelo.maquina_fuente else modelo
        datos = datos or modelo
        return {"maquina": modelo.codigo, "maquina_datos": datos.codigo, "modelo": modelo, "datos": datos}

    def maquinas_por_defecto(self) -> List[str]:
        """Las máquinas del modelo que tienen PLC (las que pueden tener histórico)."""
        return [m.codigo for m in sorted(self._planta.modelo.maquinas, key=lambda z: (z.linea, z.orden)) if m.plc]

    @staticmethod
    def _variable(datos: Any, codigo: str) -> Tuple[str, float]:
        """(unidad, factor) de una variable de la máquina según el modelo."""
        for v in (datos.variables if datos is not None else []):
            if v.codigo == codigo:
                return v.unidad or "", float(v.factor or 1.0)
        return "", 1.0

    @staticmethod
    def _variable_por_rol(datos: Any, rol: str, alternativas: Sequence[str] = ()) -> str:
        if datos is None:
            return ""
        codigos = {v.codigo for v in datos.variables}
        for g in datos.grupos:
            for c in g.campos:
                if c.rol == rol and c.variable in codigos:
                    return c.variable
        return next((a for a in alternativas if a in codigos), "")

    def _marcha_valor(self, datos: Any) -> int:
        propio = getattr(datos, "estado_marcha_valor", None) if datos is not None else None
        return int(propio if propio is not None else self._planta.modelo.parametros.estado_marcha_valor)

    def _huecos(self, hueco_s: Optional[int]) -> Tuple[int, float]:
        """(hueco, extensión) en segundos: por defecto 3 latidos y 1 latido."""
        latido = max(1.0, float(self._latido_fn() or 300.0))
        if hueco_s is None:
            return int(round(3 * latido)), latido
        return max(0, int(hueco_s)), min(latido, float(hueco_s)) if hueco_s else latido

    def _rango(self, desde: Any, hasta: Any) -> Tuple[datetime, datetime]:
        d, h = a_fecha(desde), a_fecha(hasta)
        if d is None:
            raise ValueError("Falta `desde` (hora local: 2026-12-02T06:00:00).")
        if h is None:
            h = self._ahora()
        if h <= d:
            raise ValueError("`hasta` tiene que ser posterior a `desde`.")
        return d, h

    # ------------------------------------------------------------------ #
    # 1) Series reducidas
    # ------------------------------------------------------------------ #
    async def serie(self, maquinas: Sequence[str], variables: Sequence[str], desde: Any, hasta: Any = None,
                    puntos: int = PUNTOS_DEFECTO, agregacion: str = "promedio",
                    hueco_s: Optional[int] = None) -> dict:
        if agregacion not in AGREGACIONES:
            raise ValueError(f"agregacion debe ser una de: {', '.join(AGREGACIONES)}.")
        maquinas = [m for m in dict.fromkeys(x.strip() for x in maquinas) if m]
        variables = [v for v in dict.fromkeys(x.strip() for x in variables) if v]
        if not maquinas or not variables:
            raise ValueError("Indica al menos una `maquina` y una `variable`.")
        if len(maquinas) * len(variables) > SERIES_MAX:
            raise ValueError(f"Demasiadas series en una petición ({len(maquinas) * len(variables)}; máximo {SERIES_MAX}).")
        d, h = self._rango(desde, hasta)
        puntos = max(1, min(int(puntos or PUNTOS_DEFECTO), PUNTOS_MAX))
        intervalo = intervalo_bonito((h - d).total_seconds(), puntos)
        ds, hs = para_sql(d), para_sql(h)
        series = []
        for codigo in maquinas:
            m = self._maquina(codigo)
            for variable in variables:
                unidad, factor = self._variable(m["datos"], variable)
                base = {"maquina": m["maquina"], "maquina_datos": m["maquina_datos"], "variable": variable,
                        "unidad": unidad}
                if agregacion == "cambios":
                    series.append({**base, **await self._serie_cambios(m["maquina_datos"], variable, d, h, factor,
                                                                       hueco_s)})
                    continue
                consulta = self._repo.promedios if agregacion == "promedio" else self._repo.ultimos
                filas = await consulta(m["maquina_datos"], variable, ds, hs, intervalo)
                pts = [{"t": iso(self._repo.ORIGEN + timedelta(seconds=int(f["cubo"]) * intervalo)),
                        "valor": _num(f["valor"], factor), "min": _num(f["minimo"], factor),
                        "max": _num(f["maximo"], factor), "n": int(f["n"])} for f in filas]
                total = sum(p["n"] for p in pts)
                series.append({**base, "total": total, "puntos": pts,
                               "motivo": None if pts else "sin lecturas de esa variable en el rango"})
        return {"desde": iso(d), "hasta": iso(h), "agregacion": agregacion,
                "intervalo_s": None if agregacion == "cambios" else intervalo, "series": series}

    async def _serie_cambios(self, maquina: str, variable: str, d: datetime, h: datetime, factor: float,
                             hueco_s: Optional[int] = None) -> dict:
        """
        Un punto por cambio de valor. El primero es el valor vigente al
        empezar el rango (`inicial`), si hay una lectura anterior. Con
        `hueco_s` se añaden además puntos `{"valor": null, "sin_datos": true}`
        donde las lecturas se interrumpen más de ese tiempo.
        """
        ds, hs = para_sql(d), para_sql(h)
        anterior = await self._repo.anterior(maquina, variable, ds)
        eventos = await self._repo.eventos(maquina, variable, ds, hs, int(hueco_s or 0))
        est = await self._repo.estadistica(maquina, variable, ds, hs)
        pts: List[dict] = []
        if hueco_s:
            _hueco, ext = self._huecos(hueco_s)
            tramos = tramos_de_valor(anterior, eventos, d, min(h, self._ahora()), int(hueco_s), ext)
            for i, (a, b, v) in enumerate(tramos):
                if not pts or pts[-1]["valor"] != _num(v, factor):
                    pts.append({"t": iso(a), "valor": _num(v, factor)})
                siguiente = tramos[i + 1][0] if i + 1 < len(tramos) else None
                if (siguiente is not None and siguiente > b) or (siguiente is None and b < min(h, self._ahora())):
                    pts.append({"t": iso(b), "valor": None, "sin_datos": True})
            if pts and anterior is not None and pts[0]["t"] == iso(d):
                pts[0].update({"inicial": True, "vigente_desde": iso(a_fecha(anterior["fecha_hora"]))})
        else:
            vigente = None
            if anterior is not None:
                vigente = anterior["valor"]
                pts.append({"t": iso(d), "valor": _num(vigente, factor), "inicial": True,
                            "vigente_desde": iso(a_fecha(anterior["fecha_hora"]))})
            for e in eventos:
                if e["valor"] == vigente:
                    continue            # la primera fila repite el valor vigente, o es la última sin cambio
                vigente = e["valor"]
                pts.append({"t": iso(a_fecha(e["fecha_hora"])), "valor": _num(vigente, factor)})
        ultima = a_fecha(eventos[-1]["fecha_hora"]) if eventos else None
        motivo = None
        if not pts:
            motivo = "sin lecturas de esa variable en el rango ni antes de él"
        return {"total": int(est.get("n") or 0), "puntos": pts, "ultima_lectura": iso(ultima),
                "truncado": len(eventos) >= 20000, "motivo": motivo}

    # ------------------------------------------------------------------ #
    # Estado de una máquina en un rango → tramos
    # ------------------------------------------------------------------ #
    async def _tramos(self, m: dict, d: datetime, h: datetime, hueco_s: Optional[int]) -> Tuple[List[Tramo], Optional[str]]:
        """(tramos marcha/detenida, motivo si no se pudo)."""
        if m["modelo"] is None:
            return [], "la máquina no está en el modelo de planta"
        if not any(v.codigo == VARIABLE_ESTADO for v in m["datos"].variables):
            return [], "la máquina no tiene variable de estado en el modelo"
        hueco, ext = self._huecos(hueco_s)
        fin = min(h, self._ahora())
        if fin <= d:
            return [], "el rango pedido es futuro"
        ds, hs = para_sql(d), para_sql(fin)
        anterior = await self._repo.anterior(m["maquina_datos"], VARIABLE_ESTADO, ds)
        eventos = await self._repo.eventos(m["maquina_datos"], VARIABLE_ESTADO, ds, hs, hueco)
        valores = tramos_de_valor(anterior, eventos, d, fin, hueco, ext)
        tramos = tramos_de_estado(valores, self._marcha_valor(m["datos"]))
        if not tramos:
            return [], "sin lecturas de estado_maquina en el rango"
        return tramos, None

    # ------------------------------------------------------------------ #
    # 2) Resumen por rango
    # ------------------------------------------------------------------ #
    async def resumen(self, maquinas: Sequence[str], desde: Any, hasta: Any = None,
                      hueco_s: Optional[int] = None, min_parada_s: float = 0.0) -> dict:
        d, h = self._rango(desde, hasta)
        hueco, _ext = self._huecos(hueco_s)
        salida = []
        for codigo in (list(dict.fromkeys(maquinas)) or self.maquinas_por_defecto()):
            salida.append(await self._resumen_maquina(self._maquina(codigo), d, h, hueco_s, min_parada_s))
        return {"desde": iso(d), "hasta": iso(h), "hueco_s": hueco, "maquinas": salida}

    async def _resumen_maquina(self, m: dict, d: datetime, h: datetime, hueco_s: Optional[int],
                               min_parada_s: float = 0.0) -> dict:
        ds, hs = para_sql(d), para_sql(h)
        motivos: Dict[str, str] = {}
        tramos, motivo_estado = await self._tramos(m, d, h, hueco_s)
        r = resumir(tramos, d, min(h, self._ahora()), min_parada_s)
        if motivo_estado:
            motivos["horas"] = motivos["disponibilidad_pct"] = motivos["paradas"] = motivo_estado
        elif r["disponibilidad_pct"] is None:
            motivos["disponibilidad_pct"] = "sin tiempo en marcha ni detenida en el rango"

        # Velocidad principal: promedio y máximo del rango; mínimo solo de los ratos EN MARCHA.
        var_vel = self._variable_por_rol(m["datos"], "velocidad_principal", ("vel_salida", "vel_maquina"))
        velocidad = {"variable": var_vel or None, "unidad": None, "promedio": None, "max": None,
                     "min_en_marcha": None, "promedio_en_marcha": None}
        if not var_vel:
            motivos["velocidad"] = ("la máquina no está en el modelo de planta" if m["modelo"] is None
                                    else "la máquina no tiene variable de velocidad en el modelo")
        else:
            unidad, factor = self._variable(m["datos"], var_vel)
            velocidad["unidad"] = unidad
            est = await self._repo.estadistica(m["maquina_datos"], var_vel, ds, hs)
            if not est.get("n"):
                motivos["velocidad"] = f"sin lecturas de {var_vel} en el rango"
            else:
                velocidad.update({"promedio": _num(est["promedio"], factor, 3), "max": _num(est["maximo"], factor, 3)})
                en_marcha = [(para_sql(a), para_sql(b)) for a, b, e in tramos if e == MARCHA]
                if not en_marcha:
                    motivos["velocidad.min_en_marcha"] = motivo_estado or "la máquina no estuvo en marcha en el rango"
                else:
                    em = await self._repo.estadistica_en_tramos(m["maquina_datos"], var_vel, en_marcha)
                    if em.get("n"):
                        velocidad.update({"min_en_marcha": _num(em["minimo"], factor, 3),
                                          "promedio_en_marcha": _num(em["promedio"], factor, 3)})
                    else:
                        motivos["velocidad.min_en_marcha"] = f"sin lecturas de {var_vel} mientras estuvo en marcha"

        produccion, motivo_prod, _dias = await self._produccion(m, d, h)
        if motivo_prod:
            motivos["produccion_m"] = motivo_prod

        del_modelo = [v.codigo for v in m["datos"].variables] if m["datos"] is not None else []
        distintos = list(dict.fromkeys(motivos.values()))
        return {
            "maquina": m["maquina"], "maquina_datos": m["maquina_datos"],
            "lecturas": await self._repo.lecturas(m["maquina_datos"], ds, hs, del_modelo),
            "velocidad": velocidad,
            "horas": {"en_marcha": horas(r["en_marcha_s"]), "detenida": horas(r["detenida_s"]),
                      "sin_datos": horas(r["sin_datos_s"])},
            "disponibilidad_pct": r["disponibilidad_pct"],
            "paradas": {"cantidad": r["paradas"], "mas_larga_s": r["mas_larga_s"],
                        "mas_larga_inicio": iso(r["mas_larga_inicio"])},
            "produccion_m": produccion,
            "motivo": "; ".join(distintos) if distintos else None,
            "motivos": motivos,
        }

    # ------------------------------------------------------------------ #
    # Producción (contadores de turno, con sus reinicios)
    # ------------------------------------------------------------------ #
    async def _produccion(self, m: dict, d: datetime, h: datetime) -> Tuple[Optional[float], Optional[str], Dict[Any, float]]:
        """(total, motivo, {día: producción})."""
        if m["modelo"] is None:
            return None, "la máquina no está en el modelo de planta", {}
        codigos = {v.codigo for v in m["datos"].variables}
        contadores = [v for v in VARIABLES_PRODUCCION if v in codigos]
        if not contadores:
            return None, "la máquina no tiene contadores de producción en el modelo", {}
        filas = await self._repo.incrementos_por_dia(m["maquina_datos"], contadores, para_sql(d), para_sql(h),
                                                     para_sql(d - timedelta(hours=1)))
        if not filas:
            return None, "sin lecturas de los contadores de producción en el rango", {}
        por_dia: Dict[Any, float] = {}
        for f in filas:
            _u, factor = self._variable(m["datos"], f["variable"])
            dia = a_fecha(f["dia"]).date()
            por_dia[dia] = por_dia.get(dia, 0.0) + float(f["incremento"] or 0.0) * factor
        return round(sum(por_dia.values()), 2), None, por_dia

    async def produccion_diaria(self, maquinas: Sequence[str], desde: Any, hasta: Any = None) -> List[dict]:
        d, h = self._rango(desde, hasta)
        if (h - d).days > 400:
            raise ValueError("Rango demasiado largo para producción diaria (máximo 400 días).")
        dias = dias_entre(d, min(h, self._ahora()) if self._ahora() > d else h)
        salida: List[dict] = []
        for codigo in (list(dict.fromkeys(maquinas)) or self.maquinas_por_defecto()):
            m = self._maquina(codigo)
            _total, motivo, por_dia = await self._produccion(m, d, h)
            if motivo:
                salida.append({"fecha": None, "maquina": m["maquina"], "produccion_m": None, "motivo": motivo})
                continue
            for dia in dias:
                valor = por_dia.get(dia)
                salida.append({"fecha": dia.isoformat(), "maquina": m["maquina"],
                               "produccion_m": round(valor, 2) if valor is not None else None,
                               "motivo": None if valor is not None else "sin lecturas ese día"})
        return salida

    # ------------------------------------------------------------------ #
    # Horas por turno y paradas
    # ------------------------------------------------------------------ #
    def _horario(self, m: dict) -> Tuple[Horario, str]:
        try:
            return self._planta.horario_turnos(m["maquina_datos"])
        except Exception:  # noqa: BLE001
            return {}, ""

    async def horas_turno(self, maquinas: Sequence[str], desde: Any, hasta: Any = None,
                          hueco_s: Optional[int] = None) -> List[dict]:
        d, h = self._rango(desde, hasta)
        salida: List[dict] = []
        for codigo in (list(dict.fromkeys(maquinas)) or self.maquinas_por_defecto()):
            m = self._maquina(codigo)
            tramos, motivo = await self._tramos(m, d, h, hueco_s)
            horario, _origen = self._horario(m)
            if motivo:
                salida.append({"maquina": m["maquina"], "turno": None, "en_marcha_h": None, "detenida_h": None,
                               "motivo": motivo})
                continue
            reparto = repartir_por_turno(tramos, horario)
            if not horario:
                total = reparto.get(None, {})
                salida.append({"maquina": m["maquina"], "turno": None, "en_marcha_h": horas(total.get(MARCHA, 0.0)),
                               "detenida_h": horas(total.get(DETENIDA, 0.0)),
                               "motivo": "no se conoce el horario de turnos: horas sin repartir"})
                continue
            for n in sorted(horario):
                cubo = reparto.get(n)
                salida.append({"maquina": m["maquina"], "turno": n,
                               "en_marcha_h": horas(cubo[MARCHA]) if cubo else None,
                               "detenida_h": horas(cubo[DETENIDA]) if cubo else None,
                               "motivo": None if cubo else "sin lecturas de estado en ese turno"})
            fuera = reparto.get(None)
            if fuera:       # horas que caen fuera de los tres turnos programados
                salida.append({"maquina": m["maquina"], "turno": None, "en_marcha_h": horas(fuera[MARCHA]),
                               "detenida_h": horas(fuera[DETENIDA]), "motivo": "fuera del horario de los turnos"})
        return salida

    async def paradas(self, maquinas: Sequence[str], desde: Any, hasta: Any = None,
                      hueco_s: Optional[int] = None, min_s: float = 0.0) -> List[dict]:
        d, h = self._rango(desde, hasta)
        ahora = self._ahora()
        salida: List[dict] = []
        for codigo in (list(dict.fromkeys(maquinas)) or self.maquinas_por_defecto()):
            m = self._maquina(codigo)
            tramos, motivo = await self._tramos(m, d, h, hueco_s)
            if motivo:
                salida.append({"maquina": m["maquina"], "inicio": None, "fin": None, "duracion_s": None,
                               "turno": None, "en_curso": None, "motivo": motivo})
                continue
            horario, _origen = self._horario(m)
            fin_datos = max(b for _a, b, _e in tramos)
            for a, b in paradas_de(tramos, min_s):
                en_curso = b >= fin_datos and (ahora - b).total_seconds() < 5 and b < h + timedelta(seconds=1)
                salida.append({"maquina": m["maquina"], "inicio": iso(a), "fin": iso(b),
                               "duracion_s": round((b - a).total_seconds()), "turno": turno_en(a, horario),
                               "en_curso": bool(en_curso), "motivo": None})
        salida.sort(key=lambda p: (p["inicio"] is None, p["inicio"] or "", p["maquina"]))
        return salida

    # ------------------------------------------------------------------ #
    # Totales del mes (los enseña GET /planta/estado; se refrescan en segundo plano)
    # ------------------------------------------------------------------ #
    async def totales_mes(self) -> Dict[str, dict]:
        """{código de máquina: {desde, hasta, horas{en_marcha, detenida}, produccion_m, motivos}}."""
        ahora = self._ahora()
        inicio = ahora.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        cache: Dict[str, dict] = {}      # por máquina de datos: las que comparten PLC no se recalculan
        salida: Dict[str, dict] = {}
        for codigo in self.maquinas_por_defecto():
            m = self._maquina(codigo)
            r = cache.get(m["maquina_datos"])
            if r is None:
                motivos: Dict[str, str] = {}
                tramos, motivo = await self._tramos(m, inicio, ahora, None)
                res = resumir(tramos, inicio, ahora)
                if motivo:
                    motivos["horas"] = motivo
                prod, motivo_prod, _ = await self._produccion(m, inicio, ahora)
                if motivo_prod:
                    motivos["produccion_m"] = motivo_prod
                r = cache[m["maquina_datos"]] = {
                    "desde": iso(inicio), "hasta": iso(ahora),
                    "horas": {"en_marcha": horas(res["en_marcha_s"]), "detenida": horas(res["detenida_s"])},
                    "produccion_m": prod, "motivos": motivos}
            salida[m["maquina"]] = r
        return salida

    def horario_de(self, maquina: str) -> dict:
        horario, origen = self._horario(self._maquina(maquina))
        return {"horario": como_texto(horario), "origen": origen}
