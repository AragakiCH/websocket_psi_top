# -*- coding: utf-8 -*-
"""
planta_importador.py
====================
Del Excel de equivalencias (TIA → PSI TOPS) al modelo de planta
(`app/core/planta.py`). Lee las hojas `Resumen`, `Vista de Planta` y una
por máquina (`Integrado 1A`, `Rompedora 3B`…) y produce el JSON que entiende
`Planta.reemplazar()`.

Reglas que aplica (son las del propio Excel, columna «Asignación en PSI TOPS»
y «Regla de uso / conversión»):
  * Mismo nombre de elemento dentro del mismo grupo = un solo campo con
    varias fuentes. Si las fuentes son T1/T2/T3 → campo de tipo `turno`
    (se muestra la del turno activo). Si son _INI/_FIN → `rango_horario`.
  * «Estado de máquina» → `estado` (EN MARCHA / DETENIDA / SIN COMUNICACIÓN).
  * «Calcular en PSI» → `calculado` con el cálculo deducido del texto.
  * «Comprobación interna» → `interno`; «Interfaz» → `interfaz`;
    «No necesario» → `no_necesario` (se conserva, sin valor).
  * `Bloque de datos_2`.TRABAJO_n / PAUSA_n / *_TOTAL en horas → factor 1/60
    (el PLC los lleva en minutos). TOT_HORAS[...] y HOROMETRO_ON ya en horas.
  * TIME_OF_DAY → formato hh:mm.
  * La máquina cuyo PLC de origen es el de otra (I3A ← I1A-PLC) queda con
    `maquina_fuente` = esa otra: sus lecturas se historizan una sola vez.

Uso:
    from app.core.planta_importador import importar_excel
    modelo = importar_excel("Equivalencias_TIA_PSI_TOPS_Final.xlsx")
o `python tools/importar_planta.py <xlsx> [salida.json]`.
"""
from __future__ import annotations

import io
import re
from collections import OrderedDict
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from app.core.planta import slug, ultimo_tramo

COLUMNAS = ["elemento", "tag_scada", "modelo", "plc", "protocolo", "red", "variable", "acceso", "tipo",
            "unidad", "pantalla", "alias", "grupo", "asignacion", "regla"]
CABECERA = "Elemento de PSI TOPS / WinCC"
VACIOS = {"", "—", "-", "NO REQUIERE TAG", "NO APLICA", "NO IDENTIFICADO", "NO IDENTIFICADA", "SIN TAG IDENTIFICADO"}


def _limpio(v: Any) -> str:
    return "" if v is None else str(v).strip()


def _es_vacio(v: str) -> bool:
    return _limpio(v) in VACIOS


def codigo_maquina(nombre: str) -> str:
    """'Integrado 1A' → 'I1A'; 'Rompedora 3B' → 'R3B'."""
    m = re.match(r"^\s*(Integrado|Rompedora)\s+(\d+)([A-Z])", nombre or "", re.I)
    if not m:
        return slug(nombre).upper()
    return f"{m.group(1)[0].upper()}{m.group(2)}{m.group(3).upper()}"


def familia_de(nombre: str) -> str:
    n = (nombre or "").lower()
    return "Integrados" if n.startswith("integrado") else ("Rompedoras" if n.startswith("rompedora") else "")


def linea_de(codigo: str) -> str:
    m = re.search(r"(\d+)", codigo or "")
    return m.group(1) if m else ""


# ---------------------------------------------------------------------- #
# Nombres canónicos de variable (lo que se historiza y va al catálogo)
# ---------------------------------------------------------------------- #
_CANON = [
    (r"ESTADO_MAQUINA$|^STATIC_2$", "estado_maquina"),
    (r"PV_VEL_HSC2$|VEL_ESTIRO$", "vel_salida"),
    (r"^TAG_29$|VEL_ALIMENTACION$", "vel_alimentacion"),
    (r"VELOCIDAD_1$|^STATIC_17$", "vel_maquina"),
    (r"PV_CONTADOR2$", "metros"),
    (r"PRODUCCION_TURNO([123])$", "produccion_t{0}"),
    (r"PRODUCCION_TOTAL$", "produccion_total"),
    (r"TRABAJO_([123])$", "horas_marcha_t{0}"),
    (r"TRABAJO_TOTAL$", "horas_marcha_total"),
    (r"PAUSA_([123])$", "horas_detenida_t{0}"),
    (r"PAUSA_TOTAL$", "horas_detenida_total"),
    (r"TOT_HORAS\[([024])\]$", "horas_marcha_t{par}"),
    (r"TOT_HORAS\[([135])\]$", "horas_detenida_t{impar}"),
    (r"HOROMETRO_ON$|^STATIC_3$", "horometro"),
    (r"TURNO([123])_INI$", "turno{0}_inicio"),
    (r"TURNO([123])_FIN$", "turno{0}_fin"),
    (r"TURNO([123])_ACT$", "turno{0}_activo"),
    (r"PORCENTAJE_ON$", "disponibilidad_t{dbturno}"),
]


def variable_canonica(tag: str) -> str:
    """`"Bloque de datos_2".PRODUCCION_TURNO1` → `produccion_t1`; `TOT_HORAS.TOT_HORAS[3]` → `horas_detenida_t2`."""
    t = (tag or "").replace('"', "")
    tramo = ultimo_tramo(t)
    for patron, plantilla in _CANON:
        m = re.search(patron, tramo, re.I)
        if not m:
            continue
        if "{par}" in plantilla:
            return plantilla.replace("{par}", str(int(m.group(1)) // 2 + 1))
        if "{impar}" in plantilla:
            return plantilla.replace("{impar}", str((int(m.group(1)) - 1) // 2 + 1))
        if "{dbturno}" in plantilla:
            mm = re.search(r"TURNO([123])", t, re.I)
            return plantilla.replace("{dbturno}", mm.group(1) if mm else "x")
        if m.groups():
            return plantilla.format(m.group(1))
        return plantilla
    return slug(tramo)


def variable_del_campo(canon: str) -> str:
    """produccion_t1 → produccion_turno (nombre del campo que elige la fuente del turno activo)."""
    return re.sub(r"_t[123]$", "_turno", canon)


ROLES = {"estado_maquina": "estado", "vel_salida": "velocidad_principal", "vel_maquina": "velocidad_principal",
         "vel_alimentacion": "velocidad_alimentacion", "produccion_turno": "produccion_turno",
         "horas_marcha_turno": "horas_marcha_turno", "horas_detenida_turno": "horas_detenida_turno",
         "horometro": "horometro", "disponibilidad_turno": "disponibilidad_turno", "metros": "metros",
         "produccion_total": "produccion_total", "horas_marcha_total": "horas_marcha_total",
         "horas_detenida_total": "horas_detenida_total"}

DECIMALES = {"m/min": 1, "h": 2, "%": 1, "m": 0}


def turno_de_fuente(regla: str, tag: str) -> Optional[int]:
    m = re.search(r"\b[Ff]uente\s*T([123])\b|:\s*T([123])\b|\bT([123])\s*[:.]", regla or "")
    if m:
        return int(next(g for g in m.groups() if g))
    t = (tag or "").upper()
    m = re.search(r"TURNO([123])", t)
    if m:
        return int(m.group(1))
    m = re.search(r"TOT_HORAS\[([0-5])\]", t)
    if m:
        return int(m.group(1)) // 2 + 1
    m = re.search(r"_([123])$", ultimo_tramo(t))
    if m:
        return int(m.group(1))
    return None


def _calculo_de(elemento: str, regla: str) -> Tuple[str, str]:
    """(calculo, ref) para un campo «Calcular en PSI»."""
    e = (elemento or "").lower()
    if "fecha y hora" in e:
        return "fecha_hora", ""
    if e.startswith("en marcha (contador"):
        return "contador_en_marcha", ""
    if e.startswith("detenidas (contador"):
        return "contador_detenidas", ""
    if e.startswith("sin comunicación (contador") or e.startswith("sin comunicacion (contador"):
        return "contador_sin_comunicacion", ""
    if e.startswith("producción del turno") or e.startswith("produccion del turno"):
        return "produccion_turno_planta", ""
    if e.startswith("horas en marcha / detenida"):
        return "horas_planta", ""
    m = re.match(r"cabecera l[ií]nea\s*(\d+)", e)
    if m:
        return "cabecera_linea", m.group(1)
    if "hora de inicio del estado" in e:
        return "inicio_estado", ""
    if "promedio del turno" in e:
        return "promedio_turno", ""
    if "relación salida/alimentación" in e or "relacion salida/alimentacion" in e:
        return "relacion_salida_alimentacion", ""
    if "máximo / mínimo" in e or "maximo / minimo" in e:
        return "resumen_actual_max_min", ""
    if "totales del mes" in e:
        return "totales_mes", ""
    if "horas de trabajo del turno" in e or "horas del turno" in e:
        return "horas_turno_detalle", ""
    return "", ""


def _nombre_grupo(codigo: str, elementos: List[str]) -> str:
    """Nombre legible del widget a partir del primer elemento (sin el detalle del campo)."""
    if not elementos:
        return codigo
    e = elementos[0]
    e = re.sub(r"\s*·\s*(Valor actual|Subtexto.*|Serie:.*|Resumen:.*|Turno seleccionado.*)$", "", e)
    e = re.sub(r"^(RECUADRO\s*\d+\s*[:·]\s*)", "", e)
    e = re.sub(r"^Variables monitoreadas\s*[:·]\s*(fila\s*)?", "", e).strip("«» ")
    e = re.sub(r"\s*\(EN MARCHA.*\)$", "", e)
    return e.strip()[:80] or codigo


# ---------------------------------------------------------------------- #
# Lectura del libro
# ---------------------------------------------------------------------- #
def _leer_libro(origen: Union[str, Path, bytes, io.BytesIO]):
    from openpyxl import load_workbook
    if isinstance(origen, (bytes, bytearray)):
        origen = io.BytesIO(origen)
    return load_workbook(origen, data_only=True, read_only=False)


def _filas_hoja(ws) -> List[dict]:
    """Filas de una hoja con cabecera estándar → dicts con COLUMNAS + fila."""
    cab = None
    for i, row in enumerate(ws.iter_rows(min_row=1, max_row=10, values_only=True), 1):
        if row and _limpio(row[0]) == CABECERA:
            cab = i
            break
    if cab is None:
        return []
    salida = []
    for i, row in enumerate(ws.iter_rows(min_row=cab + 1, values_only=True), cab + 1):
        if not row or row[0] is None or not _limpio(row[0]):
            continue
        d = dict(zip(COLUMNAS, [_limpio(c) for c in list(row[:15]) + [None] * (15 - len(row))]))
        d["fila"] = i
        salida.append(d)
    return salida


def _resumen(ws) -> List[dict]:
    salida = []
    for row in ws.iter_rows(min_row=1, values_only=True):
        if not row or not row[0]:
            continue
        nombre = _limpio(row[0])
        if not (nombre.startswith("Integrado") or nombre.startswith("Rompedora")):
            continue
        salida.append({"nombre": nombre, "modelo": _limpio(row[1]), "plc": _limpio(row[2]),
                       "protocolo": _limpio(row[3]), "red": _limpio(row[4]).replace("\n", " · "),
                       "asignacion": _limpio(row[5]), "observacion": _limpio(row[9]) if len(row) > 9 else ""})
    return salida


# ---------------------------------------------------------------------- #
# Construcción de campos
# ---------------------------------------------------------------------- #
def _fuente(f: dict, plc_maquina: str) -> dict:
    return {"plc": f["plc"] if not _es_vacio(f["plc"]) else plc_maquina, "tag": f["variable"],
            "turno": turno_de_fuente(f["regla"], f["variable"]), "tipo_dato": f["tipo"], "acceso": f["acceso"],
            "scada_tag": f["tag_scada"], "papel": ("inicio" if f["variable"].upper().endswith("_INI")
                                                   else "fin" if f["variable"].upper().endswith("_FIN") else "")}


def _construir_campo(elemento: str, filas: List[dict], plc_maquina: str, codigos_usados: set) -> dict:
    asigs = [f["asignacion"] for f in filas]
    con_tag = [f for f in filas if f["asignacion"] == "Asignar tag" and not _es_vacio(f["variable"])]
    unidad = next((f["unidad"] for f in filas if not _es_vacio(f["unidad"])), "")
    regla = " ".join(dict.fromkeys(f["regla"] for f in filas if f["regla"]))
    codigo = slug(re.sub(r"^(Rompedora|Integrado)\s+\d+[A-Z]:\s*", "", elemento))
    base_codigo, k = codigo, 2
    while codigo in codigos_usados:
        codigo = f"{base_codigo}_{k}"
        k += 1
    codigos_usados.add(codigo)
    campo: Dict[str, Any] = {"codigo": codigo, "nombre": elemento,
                             "unidad": unidad if unidad not in ("ON/OFF", "hh:mm") else "",
                             "regla": regla[:240], "asignacion": " + ".join(dict.fromkeys(asigs)), "fuentes": [],
                             "factor": 1.0, "formato": "hh:mm" if unidad == "hh:mm" else "", "decimales": DECIMALES.get(unidad)}
    if con_tag:
        fuentes = [_fuente(f, plc_maquina) for f in con_tag]
        tags = [ultimo_tramo(f["tag"]).upper() for f in fuentes]
        es_estado = ("estado de máquina" in elemento.lower() or "estado de maquina" in elemento.lower()
                     or any(t in ("ESTADO_MAQUINA", "STATIC_2") for t in tags))
        if es_estado and len(fuentes) == 1:
            campo["tipo"] = "estado"
        elif all(re.search(r"TURNO[123]_ACT$", t) for t in tags) and len(fuentes) >= 2:
            campo["tipo"] = "turno_indicador"
        elif len(fuentes) >= 2 and any(t.endswith("_INI") for t in tags) and any(t.endswith("_FIN") for t in tags):
            campo["tipo"] = "rango_horario"
            campo["formato"] = "hh:mm"
        elif len(fuentes) >= 2:
            campo["tipo"] = "turno"
        else:
            campo["tipo"] = "tag"
        campo["fuentes"] = fuentes
        primera = con_tag[0]
        canon = variable_canonica(primera["variable"])
        campo["variable"] = variable_del_campo(canon) if campo["tipo"] == "turno" else canon
        campo["rol"] = ROLES.get(campo["variable"], "")
        if campo["tipo"] == "estado":
            campo["rol"] = "estado"
        if primera["tipo"].upper() in ("TIME_OF_DAY", "TOD"):
            campo["formato"] = "hh:mm"
        if unidad == "%":
            campo["formato"] = "porcentaje"
        # Conversión minutos → horas de Bloque de datos_2 (lo dice el Excel: dividir por 60)
        if unidad == "h" and all(re.search(r"bloque de datos_2", f["tag"], re.I) and re.search(r"(TRABAJO|PAUSA)", f["tag"], re.I)
                                 for f in fuentes):
            campo["factor"] = round(1 / 60, 6)
            campo["conversion"] = "min→h (÷60)"
        if any(ultimo_tramo(f["tag"]).upper() == "STATIC_3" for f in fuentes):
            campo["nota"] = "escala del horómetro por confirmar (DB6.STATIC_3)"
        if any(ultimo_tramo(f["tag"]).upper() == "TAG_29" for f in fuentes):
            campo["nota"] = "REAL en %MD202 (área M)"
    elif "Calcular en PSI" in asigs:
        campo["tipo"] = "calculado"
        campo["calculo"], campo["ref"] = _calculo_de(elemento, regla)
        if campo["calculo"] in ("fecha_hora", "contador_en_marcha", "contador_detenidas", "contador_sin_comunicacion",
                                "produccion_turno_planta", "horas_planta", "cabecera_linea"):
            corto = campo["calculo"] + (f"_{campo['ref']}" if campo["ref"] else "")
            if corto not in codigos_usados:
                codigos_usados.discard(codigo)
                campo["codigo"] = corto
                codigos_usados.add(corto)
    elif "Comprobación interna" in asigs and elemento.lower().startswith(("sin comunicación (contador", "sin comunicacion (contador")):
        campo["tipo"], campo["calculo"], campo["ref"] = "calculado", "contador_sin_comunicacion", ""
        if "contador_sin_comunicacion" not in codigos_usados:
            codigos_usados.discard(codigo)
            campo["codigo"] = "contador_sin_comunicacion"
            codigos_usados.add("contador_sin_comunicacion")
    elif "Comprobación interna" in asigs and "No necesario" not in asigs:
        campo["tipo"] = "interno"
    elif "Interfaz" in asigs:
        campo["tipo"] = "interfaz"
    elif "Comprobación interna" in asigs and "No necesario" in asigs:
        # Estado de una máquina sin tag: el estado lo pone la comprobación (SIN ORIGEN).
        campo["tipo"] = "estado"
        campo["rol"] = "estado"
    else:
        campo["tipo"] = "no_necesario"
    return campo


def _grupos_de(filas: List[dict], plc_maquina: str) -> List[dict]:
    """Agrupa filas por widget (columna M) y dentro por elemento (columna A), en orden de aparición."""
    grupos: "OrderedDict[str, OrderedDict[str, List[dict]]]" = OrderedDict()
    for f in filas:
        g = f["grupo"] or "SIN_GRUPO"
        grupos.setdefault(g, OrderedDict()).setdefault(f["elemento"], []).append(f)
    salida = []
    codigos: set = set()
    for orden, (codigo, elementos) in enumerate(grupos.items(), 1):
        campos = [_construir_campo(el, fs, plc_maquina, codigos) for el, fs in elementos.items()]
        # Referencias de los cálculos al tag principal del mismo grupo
        principal = next((c for c in campos if c["tipo"] in ("tag", "turno")), None)
        for c in campos:
            if c["tipo"] == "calculado" and c.get("calculo") in ("promedio_turno", "resumen_actual_max_min") and principal and not c.get("ref"):
                c["ref"] = principal.get("variable", "")
        salida.append({"codigo": codigo, "nombre": _nombre_grupo(codigo, list(elementos)), "orden": orden, "campos": campos})
    return salida


def _variables_de(filas: List[dict], plc_maquina: str, grupos: List[dict]) -> List[dict]:
    """Tags únicos de la máquina con nombre canónico y los widgets donde se usan."""
    vistas: "OrderedDict[Tuple[str, str], dict]" = OrderedDict()
    for f in filas:
        if f["asignacion"] != "Asignar tag" or _es_vacio(f["variable"]):
            continue
        plc = f["plc"] if not _es_vacio(f["plc"]) else plc_maquina
        clave = (plc, f["variable"])
        v = vistas.setdefault(clave, {"codigo": variable_canonica(f["variable"]), "nombre": "", "plc": plc,
                                      "tag": f["variable"], "tipo_dato": f["tipo"], "acceso": f["acceso"],
                                      "unidad": "" if _es_vacio(f["unidad"]) or f["unidad"] in ("ON/OFF", "hh:mm") else f["unidad"],
                                      "factor": 1.0, "grupos": []})
        if f["grupo"] and f["grupo"] not in v["grupos"]:
            v["grupos"].append(f["grupo"])
        el = f["elemento"]
        if "monitoread" in el.lower() and not v["nombre"]:
            v["nombre"] = re.sub(r"^Variables monitoreadas\s*[:·]\s*(fila\s*)?", "", el).strip("«» ")
        if not v["unidad"] and not _es_vacio(f["unidad"]) and f["unidad"] not in ("ON/OFF", "hh:mm"):
            v["unidad"] = f["unidad"]
    salida = []
    usados: Dict[str, int] = {}
    for i, v in enumerate(vistas.values(), 1):
        if not v["nombre"]:
            v["nombre"] = ultimo_tramo(v["tag"])
        if v["unidad"] == "h" and re.search(r"bloque de datos_2", v["tag"], re.I) and re.search(r"(TRABAJO|PAUSA)", v["tag"], re.I):
            v["factor"] = round(1 / 60, 6)
        # códigos únicos por máquina
        n = usados.get(v["codigo"], 0) + 1
        usados[v["codigo"]] = n
        if n > 1:
            v["codigo"] = f"{v['codigo']}_{n}"
        v["orden"] = i
        salida.append(v)
    return salida


# ---------------------------------------------------------------------- #
# Importación completa
# ---------------------------------------------------------------------- #
def importar_excel(origen: Union[str, Path, bytes, io.BytesIO], nombre_fichero: str = "") -> dict:
    """Devuelve el modelo de planta (dict listo para `Planta.reemplazar`)."""
    wb = _leer_libro(origen)
    hojas = {ws.title: ws for ws in wb.worksheets}
    if "Resumen" not in hojas or "Vista de Planta" not in hojas:
        raise ValueError("El libro no tiene las hojas 'Resumen' y 'Vista de Planta' del Excel de equivalencias.")
    resumen = _resumen(hojas["Resumen"])
    vista = _filas_hoja(hojas["Vista de Planta"])

    # ---- PLCs lógicos
    plcs: "OrderedDict[str, dict]" = OrderedDict()
    for r in resumen:
        if _es_vacio(r["plc"]):
            continue
        p = plcs.setdefault(r["plc"], {"nombre": r["plc"], "modelo": r["modelo"], "protocolo": r["protocolo"],
                                      "red": r["red"], "host": "", "plc_id": "", "rack": 0, "slot": 0,
                                      "transporte": "s7comm", "s7_tags": "", "observacion": "", "maquinas": []})
        p["maquinas"].append(codigo_maquina(r["nombre"]))
        ip = re.search(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", r["red"])
        if ip and not p["host"]:
            p["host"] = ip.group(1)
    for p in plcs.values():
        p["plc_id"] = p["host"]
        es_300 = "300" in p["modelo"]
        p["slot"] = 2 if es_300 else 1
        if "PROFIBUS" in p["protocolo"].upper():
            m = re.search(r"Address:\s*(\d+)", p["red"])
            p["observacion"] = (f"S7-300 por PROFIBUS (dirección {m.group(1) if m else '?'}): hace falta una pasarela "
                                f"PROFIBUS→Ethernet o un CP Ethernet. Pon aquí la IP de la pasarela en `host` y, según su "
                                f"manual, la dirección del bus en `slot` o el TSAP en el alta del PLC.")
            if m:
                p["direccion_profibus"] = int(m.group(1))
        if p["maquinas"]:
            compartidas = [c for c in p["maquinas"] if c != p["nombre"].split("-")[0]]
            if compartidas and len(p["maquinas"]) > 1:
                p["observacion"] = (p["observacion"] + " " if p["observacion"] else "") + \
                    f"Origen compartido: alimenta también {', '.join(compartidas)}."

    # ---- Orden de las máquinas: como aparecen en Vista de Planta (tarjetas P-<código>)
    codigos_resumen = {codigo_maquina(r["nombre"]) for r in resumen}

    def es_tarjeta(grupo: str) -> bool:
        return grupo.startswith("P-") and grupo[2:] in codigos_resumen

    orden_vista: List[str] = []
    for f in vista:
        if es_tarjeta(f["grupo"]):
            c = f["grupo"][2:]
            if c not in orden_vista:
                orden_vista.append(c)

    # ---- Máquinas
    maquinas: List[dict] = []
    por_codigo: Dict[str, dict] = {}
    for r in resumen:
        codigo = codigo_maquina(r["nombre"])
        plc = "" if _es_vacio(r["plc"]) else r["plc"]
        maq = {"codigo": codigo, "nombre": r["nombre"], "familia": familia_de(r["nombre"]), "linea": linea_de(codigo),
               "orden": 0, "plc": plc, "maquina_fuente": "", "asignacion": r["asignacion"],
               "observacion": r["observacion"], "variables": [], "grupos": []}
        if plc:
            propietario = plc.split("-")[0]
            if propietario != codigo:
                maq["maquina_fuente"] = propietario
        hoja = hojas.get(r["nombre"])
        if hoja is not None:
            filas = _filas_hoja(hoja)
            maq["grupos"] = _grupos_de(filas, plc)
            maq["variables"] = _variables_de(filas, plc, maq["grupos"])
        maquinas.append(maq)
        por_codigo[codigo] = maq
    # orden: primero el de la vista, el resto detrás
    orden = {c: i for i, c in enumerate(orden_vista, 1)}
    siguiente = len(orden) + 1
    for maq in maquinas:
        if maq["codigo"] not in orden:
            orden[maq["codigo"]] = siguiente
            siguiente += 1
    for maq in maquinas:
        maq["orden"] = orden[maq["codigo"]]
    maquinas.sort(key=lambda m: m["orden"])
    # Que el `maquina_fuente` exista; si no, se deja vacío.
    for maq in maquinas:
        if maq["maquina_fuente"] and maq["maquina_fuente"] not in por_codigo:
            maq["maquina_fuente"] = ""

    # ---- Vista de planta: indicadores y tarjetas
    indicadores_filas = [f for f in vista if not es_tarjeta(f["grupo"])]
    tarjetas_filas: "OrderedDict[str, List[dict]]" = OrderedDict()
    for f in vista:
        if es_tarjeta(f["grupo"]):
            tarjetas_filas.setdefault(f["grupo"][2:], []).append(f)
    indicadores: List[dict] = []
    for g in _grupos_de(indicadores_filas, ""):
        for c in g["campos"]:
            c["grupo"] = g["codigo"]
            indicadores.append(c)
    tarjetas: Dict[str, List[dict]] = {}
    for codigo, filas in tarjetas_filas.items():
        plc_maq = por_codigo.get(codigo, {}).get("plc", "")
        campos = []
        for g in _grupos_de(filas, plc_maq):
            for c in g["campos"]:
                c["nombre"] = re.sub(r"^(Rompedora|Integrado)\s+\d+[A-Z]:\s*", "", c["nombre"])
                c["grupo"] = g["codigo"]
                campos.append(c)
        tarjetas[codigo] = campos

    # ---- Parámetros
    turno_plc = next((f["plc"] for f in vista if f["elemento"].lower().startswith("turno actual") and not _es_vacio(f["plc"])), "")
    lineas = sorted({m["linea"] for m in maquinas if m["linea"]}, key=lambda x: int(x))

    # ---- Lista S7comm preliminar por PLC (solo lo que ya tiene dirección absoluta)
    for p in plcs.values():
        lineas_tags, pendientes = [], []
        vistos = set()
        for maq in maquinas:
            for v in maq["variables"]:
                if v["plc"] != p["nombre"] or v["tag"] in vistos:
                    continue
                vistos.add(v["tag"])
                tipo = v["tipo_dato"].upper().replace("TOD", "TIME_OF_DAY") if v["tipo_dato"].upper() == "TOD" else v["tipo_dato"].upper()
                nombre = ultimo_tramo(v["tag"]).replace("[", "_").replace("]", "")
                if v["acceso"].startswith("%"):
                    lineas_tags.append(f"{nombre};{v['acceso']};{tipo}")
                else:
                    pendientes.append(f"# {nombre};{v['tag']};<offset pendiente>;{tipo}")
        p["s7_tags"] = "\n".join(lineas_tags + ([""] if lineas_tags and pendientes else []) + pendientes)
        p["tags_con_direccion"] = len(lineas_tags)
        p["tags_pendientes"] = len(pendientes)

    return {
        "version": 1,
        "nombre": "PSI TOPS",
        "origen": f"{nombre_fichero or (origen if isinstance(origen, (str, Path)) else 'excel')} · importado {date.today().isoformat()}",
        "parametros": {"antiguedad_max_s": 15, "estado_marcha_valor": 1, "turno_planta_plc": turno_plc,
                       "intervalo_ws_ms": 1000, "ws_detalle": "resumen"},
        "plcs": list(plcs.values()),
        "lineas": [{"codigo": ln, "nombre": f"Línea {ln}", "orden": int(ln)} for ln in lineas],
        "maquinas": maquinas,
        "vista_planta": {"indicadores": indicadores, "tarjetas": tarjetas},
    }


def resumen_importacion(modelo: dict) -> dict:
    """Cifras para enseñar tras importar."""
    maqs = modelo.get("maquinas", [])
    campos = sum(len(g["campos"]) for m in maqs for g in m.get("grupos", []))
    tipos: Dict[str, int] = {}
    for m in maqs:
        for g in m.get("grupos", []):
            for c in g["campos"]:
                tipos[c["tipo"]] = tipos.get(c["tipo"], 0) + 1
    return {"maquinas": len(maqs), "con_origen": sum(1 for m in maqs if m.get("plc")),
            "plcs": len(modelo.get("plcs", [])), "lineas": len(modelo.get("lineas", [])),
            "campos": campos, "campos_por_tipo": tipos,
            "variables": sum(len(m.get("variables", [])) for m in maqs),
            "indicadores": len(modelo.get("vista_planta", {}).get("indicadores", [])),
            "tarjetas": len(modelo.get("vista_planta", {}).get("tarjetas", {}))}


# ====================================================================== #
# Enlace de los PLC lógicos con TIA: docs/planta/<PLC>_planta.json
# ====================================================================== #
SUFIJO_PLC_TIA = "_planta.json"
#: Súbela cuando se regeneren las listas de docs/planta y deban llegar a las instalaciones existentes.
REVISION_PLCS = 1
_CLAVES_PLC_TIA = ("host", "plc_id", "rack", "slot", "transporte", "dbs", "s7_tags", "enip_tags", "enip")


def leer_plcs_tia(carpeta) -> Dict[str, dict]:
    """{nombre del PLC lógico: cuerpo} de cada `<PLC>_planta.json` de la carpeta."""
    import json
    from pathlib import Path

    salida: Dict[str, dict] = {}
    carpeta = Path(carpeta)
    if not carpeta.is_dir():
        return salida
    for f in sorted(carpeta.glob("*" + SUFIJO_PLC_TIA)):
        try:
            cuerpo = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(cuerpo, dict):
            salida[f.name[:-len(SUFIJO_PLC_TIA)]] = cuerpo
    return salida


def tags_del_modelo(modelo: dict, plc: str) -> List[str]:
    """Tags (nombre de TIA) que las máquinas del modelo esperan de un PLC lógico."""
    vistos: List[str] = []
    for maq in modelo.get("maquinas", []):
        for v in maq.get("variables", []):
            if v.get("plc") == plc and v.get("tag") and v["tag"] not in vistos:
                vistos.append(v["tag"])
    return vistos


def sin_resolver(modelo: dict, plc: str, s7_tags: str, dbs: Optional[Dict[str, int]] = None) -> List[str]:
    """Tags del modelo que NO casan con ninguna línea de `s7_tags` (con el mapa `dbs`)."""
    from app.core.planta import _IndiceTags
    from app.drivers.s7comm_driver import parsear_tags

    entradas = {f"{t.bloque}.{t.nombre}": {"tag": f"{t.bloque}.{t.nombre}"} for t in parsear_tags(s7_tags or "")}
    indice = _IndiceTags(entradas, dbs or {})
    return [t for t in tags_del_modelo(modelo, plc) if indice.buscar(t)[0] is None]


def aplicar_plcs_tia(modelo: dict, carpeta) -> List[str]:
    """
    Vuelca en `modelo["plcs"]` lo que dicen los `<PLC>_planta.json` de la
    carpeta (lista `s7_tags` completa, mapa `dbs`, transporte, rack/slot…) y
    recalcula cuántos tags del modelo quedan con dirección y cuántos
    pendientes. Devuelve los nombres de los PLC actualizados.
    """
    cuerpos = leer_plcs_tia(carpeta)
    hechos: List[str] = []
    for p in modelo.get("plcs", []):
        cuerpo = cuerpos.get(p.get("nombre", ""))
        if not cuerpo:
            continue
        for k in _CLAVES_PLC_TIA:
            if k in cuerpo and cuerpo[k] not in (None, ""):
                p[k] = cuerpo[k]
        if p.get("transporte", "s7comm") == "s7comm":
            esperados = tags_del_modelo(modelo, p["nombre"])
            faltan = sin_resolver(modelo, p["nombre"], p.get("s7_tags", ""), p.get("dbs"))
            p["tags_con_direccion"] = len(esperados) - len(faltan)
            p["tags_pendientes"] = len(faltan)
        hechos.append(p["nombre"])
    if hechos:
        # Revisión de las listas: una instalación con un planta.json anterior
        # las adopta al arrancar (Planta._completar_desde_inicial).
        modelo["revision_plcs"] = max(int(modelo.get("revision_plcs") or 0), REVISION_PLCS)
    return hechos
