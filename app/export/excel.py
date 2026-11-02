# -*- coding: utf-8 -*-
"""
excel.py
========
Genera un libro `.xlsx` presentable a partir de una lista de lecturas
(filas de `Plc_VR` + `VR_maquina`, o muestras de una grabación en vivo).

Hojas:
    Información   título, origen, rango, filtros, quién y cuándo
    Datos         tabla PIVOTADA: una fila por instante, una columna por
                  variable ("máquina · variable (unidad)")
    Registros     todas las lecturas en formato largo (una por fila), con
                  autofiltro: tag del PLC, tipo, PLC, turno, usuario
    Estadísticas  por variable: nº, mínimo, máximo, media, desviación,
                  primera y última lectura
    Tendencia     gráfico de líneas con las variables de la hoja Datos

Formato: cabeceras con fondo azul oscuro y texto blanco, paneles
congelados, anchos de columna ajustados, números con 3 decimales y fechas
legibles. Todo con openpyxl, sin Excel instalado.
"""
from __future__ import annotations

import statistics
from collections import OrderedDict
from datetime import datetime
from io import BytesIO
from typing import Any, Dict, Iterable, List, Optional, Tuple

from openpyxl import Workbook
from openpyxl.chart import LineChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

AZUL = "1F3864"
AZUL_CLARO = "D9E2F3"
GRIS = "F2F2F2"
BLANCO = "FFFFFF"

FUENTE_CABECERA = Font(name="Calibri", bold=True, color=BLANCO, size=11)
FUENTE_TITULO = Font(name="Calibri", bold=True, color=AZUL, size=16)
FUENTE_SUB = Font(name="Calibri", italic=True, color="595959", size=10)
FUENTE_NEGRITA = Font(name="Calibri", bold=True)
RELLENO_CABECERA = PatternFill("solid", fgColor=AZUL)
RELLENO_ALTERNO = PatternFill("solid", fgColor=GRIS)
RELLENO_CLAVE = PatternFill("solid", fgColor=AZUL_CLARO)
BORDE = Border(*(Side(style="thin", color="BFBFBF"),) * 4)
CENTRADO = Alignment(horizontal="center", vertical="center", wrap_text=True)
IZQUIERDA = Alignment(horizontal="left", vertical="center")

FORMATO_FECHA = "yyyy-mm-dd hh:mm:ss"
FORMATO_NUM = "#,##0.000"


def _dt(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v
    if isinstance(v, str) and v:
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00").replace(" ", "T")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _cabecera(ws, fila: int, titulos: List[str], anchos: Optional[List[int]] = None) -> None:
    for c, t in enumerate(titulos, 1):
        celda = ws.cell(row=fila, column=c, value=t)
        celda.font, celda.fill, celda.alignment, celda.border = FUENTE_CABECERA, RELLENO_CABECERA, CENTRADO, BORDE
        if anchos and c - 1 < len(anchos):
            ws.column_dimensions[get_column_letter(c)].width = anchos[c - 1]
    ws.row_dimensions[fila].height = 30


def _serie_nombre(r: dict) -> str:
    unidad = f" ({r['unidad']})" if r.get("unidad") else ""
    return f"{r.get('maquina', '')} · {r.get('variable', '')}{unidad}"


def construir_excel(registros: Iterable[dict], titulo: str = "Histórico de variables",
                    meta: Optional[Dict[str, Any]] = None, max_series_grafico: int = 10) -> bytes:
    """
    `registros`: dicts con maquina, variable, valor, unidad, fecha_hora,
    y opcionalmente tag_plc, tipo, registro, estado, id_turnos, id_usuario.
    Devuelve los bytes del .xlsx.
    """
    filas = [r for r in registros if _dt(r.get("fecha_hora")) is not None]
    filas.sort(key=lambda r: _dt(r["fecha_hora"]))
    meta = dict(meta or {})
    wb = Workbook()

    # ------------------------------------------------------------------ #
    # Información
    # ------------------------------------------------------------------ #
    ws = wb.active
    ws.title = "Información"
    ws["A1"] = titulo
    ws["A1"].font = FUENTE_TITULO
    ws["A2"] = "PSI Top · backend Siemens (OPC UA + S7comm)"
    ws["A2"].font = FUENTE_SUB
    series = OrderedDict()
    for r in filas:
        series.setdefault(_serie_nombre(r), r)
    primera = _dt(filas[0]["fecha_hora"]) if filas else None
    ultima = _dt(filas[-1]["fecha_hora"]) if filas else None
    info = OrderedDict([
        ("Generado", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ("Origen", meta.pop("origen", "Base de datos psi_top")),
        ("Lecturas", len(filas)),
        ("Variables", len(series)),
        ("Primera lectura", primera.strftime("%Y-%m-%d %H:%M:%S") if primera else "—"),
        ("Última lectura", ultima.strftime("%Y-%m-%d %H:%M:%S") if ultima else "—"),
        ("Duración", str(ultima - primera).split(".")[0] if primera and ultima else "—"),
    ])
    for k, v in meta.items():
        if v not in (None, "", [], {}):
            info[str(k)] = ", ".join(map(str, v)) if isinstance(v, (list, tuple)) else v
    f = 4
    for k, v in info.items():
        a, b = ws.cell(row=f, column=1, value=k), ws.cell(row=f, column=2, value=v)
        a.font, a.fill, a.border, a.alignment = FUENTE_NEGRITA, RELLENO_CLAVE, BORDE, IZQUIERDA
        b.border, b.alignment = BORDE, IZQUIERDA
        f += 1
    f += 1
    ws.cell(row=f, column=1, value="Variables incluidas").font = FUENTE_NEGRITA
    f += 1
    _cabecera(ws, f, ["Serie", "Máquina", "Variable", "Unidad", "Tag PLC", "Tipo", "PLC"])
    for nombre, r in series.items():
        f += 1
        for c, v in enumerate([nombre, r.get("maquina"), r.get("variable"), r.get("unidad"),
                               r.get("tag_plc"), r.get("tipo"), r.get("registro")], 1):
            celda = ws.cell(row=f, column=c, value=v)
            celda.border = BORDE
    for col, ancho in zip("ABCDEFG", (24, 42, 18, 18, 10, 36, 12)):
        ws.column_dimensions[col].width = ancho
    ws.column_dimensions["A"].width = 24
    ws.column_dimensions["B"].width = 42

    # ------------------------------------------------------------------ #
    # Datos (pivot)
    # ------------------------------------------------------------------ #
    ws = wb.create_sheet("Datos")
    nombres = list(series.keys())
    pivot: "OrderedDict[datetime, Dict[str, float]]" = OrderedDict()
    for r in filas:
        pivot.setdefault(_dt(r["fecha_hora"]), {})[_serie_nombre(r)] = r.get("valor")
    _cabecera(ws, 1, ["Fecha y hora"] + nombres, [20] + [max(14, min(40, len(n) + 2)) for n in nombres])
    for i, (ts, valores) in enumerate(pivot.items(), start=2):
        c0 = ws.cell(row=i, column=1, value=ts)
        c0.number_format, c0.border = FORMATO_FECHA, BORDE
        for j, nombre in enumerate(nombres, start=2):
            celda = ws.cell(row=i, column=j, value=valores.get(nombre))
            celda.number_format, celda.border = FORMATO_NUM, BORDE
            if i % 2 == 0:
                celda.fill = RELLENO_ALTERNO
        if i % 2 == 0:
            c0.fill = RELLENO_ALTERNO
    ws.freeze_panes = "B2"
    if nombres:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(nombres) + 1)}{max(2, len(pivot) + 1)}"
    n_pivot = len(pivot)

    # ------------------------------------------------------------------ #
    # Registros (largo)
    # ------------------------------------------------------------------ #
    ws = wb.create_sheet("Registros")
    cols = ["Fecha y hora", "Máquina", "Variable", "Valor", "Unidad", "Estado", "Tag PLC", "Tipo",
            "PLC", "Turno", "Usuario", "Id"]
    _cabecera(ws, 1, cols, [20, 18, 24, 14, 10, 10, 36, 10, 16, 8, 8, 10])
    for i, r in enumerate(filas, start=2):
        valores = [_dt(r["fecha_hora"]), r.get("maquina"), r.get("variable"), r.get("valor"),
                   r.get("unidad"), r.get("estado"), r.get("tag_plc"), r.get("tipo"), r.get("registro"),
                   r.get("id_turnos"), r.get("id_usuario"), r.get("id")]
        for c, v in enumerate(valores, 1):
            celda = ws.cell(row=i, column=c, value=v)
            celda.border = BORDE
            if c == 1:
                celda.number_format = FORMATO_FECHA
            elif c == 4:
                celda.number_format = FORMATO_NUM
            if i % 2 == 0:
                celda.fill = RELLENO_ALTERNO
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{max(2, len(filas) + 1)}"

    # ------------------------------------------------------------------ #
    # Estadísticas
    # ------------------------------------------------------------------ #
    ws = wb.create_sheet("Estadísticas")
    _cabecera(ws, 1, ["Serie", "Lecturas", "Mínimo", "Máximo", "Media", "Desviación", "Primera", "Última"],
              [42, 11, 14, 14, 14, 14, 20, 20])
    por_serie: Dict[str, List[Tuple[datetime, float]]] = {}
    for r in filas:
        v = r.get("valor")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            por_serie.setdefault(_serie_nombre(r), []).append((_dt(r["fecha_hora"]), float(v)))
    for i, nombre in enumerate(nombres, start=2):
        puntos = por_serie.get(nombre, [])
        vals = [p[1] for p in puntos]
        datos = [nombre, len(vals),
                 min(vals) if vals else None, max(vals) if vals else None,
                 statistics.fmean(vals) if vals else None,
                 statistics.pstdev(vals) if len(vals) > 1 else (0.0 if vals else None),
                 puntos[0][0] if puntos else None, puntos[-1][0] if puntos else None]
        for c, v in enumerate(datos, 1):
            celda = ws.cell(row=i, column=c, value=v)
            celda.border = BORDE
            if c in (3, 4, 5, 6):
                celda.number_format = FORMATO_NUM
            elif c in (7, 8):
                celda.number_format = FORMATO_FECHA
            if i % 2 == 0:
                celda.fill = RELLENO_ALTERNO
    ws.freeze_panes = "A2"

    # ------------------------------------------------------------------ #
    # Tendencia (gráfico sobre la hoja Datos)
    # ------------------------------------------------------------------ #
    if nombres and n_pivot >= 2:
        ws = wb.create_sheet("Tendencia")
        grafico = LineChart()
        grafico.title = titulo
        grafico.y_axis.title = "Valor"
        grafico.x_axis.title = "Fecha y hora"
        grafico.x_axis.number_format = "hh:mm:ss"
        grafico.height, grafico.width = 14, 30
        datos_ws = wb["Datos"]
        n_series = min(len(nombres), max_series_grafico)
        ref = Reference(datos_ws, min_col=2, max_col=1 + n_series, min_row=1, max_row=n_pivot + 1)
        grafico.add_data(ref, titles_from_data=True)
        grafico.set_categories(Reference(datos_ws, min_col=1, min_row=2, max_row=n_pivot + 1))
        for s in grafico.series:
            s.smooth = False
            s.graphicalProperties.line.width = 15000
        ws.add_chart(grafico, "A1")
        ws["A30"] = (f"Se grafican las primeras {n_series} de {len(nombres)} variables."
                     if len(nombres) > n_series else "")
        ws["A30"].font = FUENTE_SUB

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def nombre_fichero(prefijo: str = "historico") -> str:
    return f"{prefijo}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
