# -*- coding: utf-8 -*-
"""
planta.py
=========
MODELO DE PLANTA: la capa que falta entre "PLC → tag → valor" y lo que la
aplicación enseña: líneas → máquinas → grupos/widgets → campos, en el orden
y con las reglas del Excel de equivalencias (TIA → PSI TOPS).

POR QUÉ
-------
El backend organiza por PLC. La planta se organiza por máquina, y no es lo
mismo: un PLC alimenta varias máquinas (I1A-PLC → Integrado 1A, 3A, 3B y
4A), una máquina puede no tener PLC (SIN ORIGEN), un campo elige entre tres
tags según el turno activo (PRODUCCION_TURNO1/2/3), otro divide entre 60, y
el estado EN MARCHA / DETENIDA / SIN COMUNICACIÓN combina el valor del PLC
con la salud de la conexión y la antigüedad del dato. Todo eso vive aquí,
configurado en `datos/planta.json`, y sale ya resuelto por
`GET /planta/estado` y por el mensaje WebSocket `planta`.

QUÉ HAY EN EL MODELO (ver docs/PLANTA.md)
    parametros   antigüedad máxima del dato, polaridad de ESTADO_MAQUINA,
                 PLC cuyo turno vale para toda la planta
    plcs         PLC lógicos (I1A-PLC…) con su IP y el plc_id del backend
    lineas       orden de las líneas
    maquinas     código, nombre, familia, línea, orden, PLC de origen,
                 variables (tags canónicos) y grupos → campos
    vista_planta indicadores de cabecera y tarjetas por máquina

QUÉ CALCULA `estado()`
    * Resolución PLC lógico → plc_id del backend, y tag del modelo → tag
      real del backend (tolerante con comillas, mayúsculas y nombre de DB).
    * Comunicación: PLC conectado y dato con antigüedad ≤ antiguedad_max_s.
    * Estado de máquina: EN MARCHA / DETENIDA (valor del PLC, polaridad
      configurable) / SIN COMUNICACIÓN (prioridad) / SIN ORIGEN.
    * Turno activo por máquina (TURNOn_ACT de su PLC) con respaldo en el de
      planta, y selección de la fuente T1/T2/T3 de cada campo.
    * Conversiones (factor, p. ej. min→h), formato (hh:mm, decimales).
    * Contadores de planta, producción y horas del turno, cabeceras de
      línea, inicio del estado actual, promedios/máx/mín en memoria.
    * Horario de turnos (TURNOn_INI / TURNOn_FIN del PLC, recordado) y con
      él el inicio y el fin, como fecha-hora, del turno activo.
    * Totales del mes (horas y metros): los calcula el histórico en segundo
      plano y aquí solo se enseñan (`fijar_totales_mes`).
Nada de esto toca los drivers: solo lee el snapshot del PlcManager.
"""
from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field

from app.core import turnos as _turnos
from app.stores.base import escribir_json_atomico, leer_json_tolerante

logger = logging.getLogger("planta")

EN_MARCHA, DETENIDA, SIN_COMUNICACION, SIN_ORIGEN = "EN MARCHA", "DETENIDA", "SIN COMUNICACIÓN", "SIN ORIGEN"
TIPOS_CAMPO = ("tag", "turno", "estado", "turno_indicador", "rango_horario", "calculado",
               "interno", "interfaz", "no_necesario")
VERSION_MODELO = 1


def _ahora() -> datetime:
    return datetime.now().astimezone()


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat(timespec="seconds") if dt else None


# ====================================================================== #
# Normalización de nombres de tag (modelo ↔ backend)
# ====================================================================== #
def normalizar_tag(texto: str) -> str:
    """
    `"Bloque de datos_1".PV_VEL_HSC2` → `bloque_de_datos_1.pv_vel_hsc2`;
    `%MD202` → `md202`. Sirve para comparar lo que dice el Excel con el
    `full_name` que publica el backend sin pelearse por comillas ni espacios.
    """
    t = (texto or "").strip().replace('"', "").replace("'", "").lstrip("%")
    t = re.sub(r"\s+", "_", t).replace("[", "_").replace("]", "")
    return t.lower()


def ultimo_tramo(texto: str) -> str:
    """`DB_DATA.ESTADO_MAQUINA` → `ESTADO_MAQUINA`; `TOT_HORAS.TOT_HORAS[0]` → `TOT_HORAS[0]`."""
    t = (texto or "").strip().replace('"', "")
    return t.rsplit(".", 1)[-1] if "." in t else t


def slug(texto: str, maximo: int = 60) -> str:
    """Código estable a partir de un texto: sin acentos, minúsculas, `_`."""
    t = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    t = re.sub(r"[^A-Za-z0-9]+", "_", t).strip("_").lower()
    return t[:maximo].strip("_") or "campo"


CLASES_HISTORICO = ("estado", "turno", "velocidad", "contador")
_TIPOS_NO_NUMERICOS = ("TIME_OF_DAY", "TOD", "DATE", "DATE_AND_TIME", "DT", "DTL", "STRING", "WSTRING", "CHAR", "TIME")


def clase_de_variable(codigo: str, unidad: str = "", tipo_dato: str = "") -> Optional[str]:
    """
    Cómo se historiza una variable del modelo (ver Historizador):
      `estado`     estado de la máquina: al cambiar, con latido corto
      `turno`      banderas BOOL (turno activo): al cambiar, con latido largo
      `velocidad`  velocidades (m/min): muestreo rápido
      `contador`   contadores, horas, horómetro, porcentajes: muestreo lento
      None         no es un número (horas del día, textos): no se guarda
    """
    tipo = (tipo_dato or "").upper().split("[")[0].strip()
    if tipo in _TIPOS_NO_NUMERICOS:
        return None
    c = (codigo or "").lower()
    if c == "estado_maquina":
        return "estado"
    if tipo == "BOOL" or c.endswith("_activo"):
        return "turno"
    if c.startswith("vel_") or (unidad or "").strip().lower() == "m/min":
        return "velocidad"
    return "contador"


def _sin_acentos(texto: str) -> str:
    return unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode().lower()


def calculo_por_nombre(nombre: str) -> Tuple[str, str]:
    """
    (cálculo, ref) de un campo `calculado` que no dice cuál es: se deduce del
    nombre que trae del Excel. Así los modelos ya guardados, donde estos
    campos tienen `calculo` vacío, también los resuelven.
    """
    n = _sin_acentos(nombre)
    if "en marcha desde" in n:
        return "texto_estado", ""
    if "max. ventana" in n or "max ventana" in n:
        return "max_ventana", ""
    if "min. en marcha" in n or "min en marcha" in n:
        return "min_en_marcha", ""
    if "turno total" in n and "trabajo" in n:
        return "suma_turnos", "horas_marcha"
    if "turno total" in n and "pausa" in n:
        return "suma_turnos", "horas_detenida"
    if "(mes)" in n or "del mes" in n:
        return "totales_mes", ""
    return "", ""


# ====================================================================== #
# Modelo (pydantic: valida lo que llega por PUT /planta y documenta /docs)
# ====================================================================== #
class Fuente(BaseModel):
    """De dónde sale un valor: PLC lógico + tag del PLC (tal como está en TIA)."""
    model_config = ConfigDict(extra="allow")
    plc: str = Field(default="", description="Nombre del PLC lógico (p. ej. I1A-PLC). Vacío = el de la máquina.")
    tag: str = Field(default="", description='Variable del PLC: DB_DATA.ESTADO_MAQUINA, "Bloque de datos_2".TRABAJO_1, TAG_29…')
    tag_backend: str = Field(default="", description="Opcional: full_name exacto en el backend si no coincide con `tag`.")
    turno: Optional[int] = Field(default=None, ge=1, le=3, description="1/2/3 cuando el tag es la fuente de un turno.")
    papel: str = Field(default="", description="inicio | fin (rango horario) u otro papel dentro del campo.")
    tipo_dato: str = ""
    acceso: str = ""
    scada_tag: str = ""


class Campo(BaseModel):
    model_config = ConfigDict(extra="allow")
    codigo: str
    nombre: str
    tipo: str = Field(default="tag", description=" | ".join(TIPOS_CAMPO))
    rol: str = Field(default="", description="estado, velocidad_principal, produccion_turno, horas_marcha_turno… (lo usan los cálculos)")
    variable: str = Field(default="", description="Variable canónica de la máquina a la que pertenece (ver `maquinas[].variables`).")
    unidad: str = ""
    formato: str = Field(default="", description="hh:mm | porcentaje | '' ")
    decimales: Optional[int] = None
    factor: float = Field(default=1.0, description="Multiplicador al valor leído (min→h = 1/60).")
    conversion: str = ""
    fuentes: List[Fuente] = Field(default_factory=list)
    calculo: str = Field(default="", description="Para tipo calculado: fecha_hora, contador_en_marcha, promedio_turno…")
    ref: str = Field(default="", description="Campo/variable al que se refiere un cálculo (p. ej. la serie de un promedio).")
    regla: str = ""
    nota: str = ""
    asignacion: str = ""


class Grupo(BaseModel):
    model_config = ConfigDict(extra="allow")
    codigo: str
    nombre: str = ""
    orden: int = 0
    campos: List[Campo] = Field(default_factory=list)


class Variable(BaseModel):
    """Tag canónico de una máquina: lo que se historiza y lo que sale en el catálogo de la BD."""
    model_config = ConfigDict(extra="allow")
    codigo: str
    nombre: str = ""
    plc: str = ""
    tag: str = ""
    tipo_dato: str = ""
    acceso: str = ""
    unidad: str = ""
    factor: float = 1.0
    grupos: List[str] = Field(default_factory=list)
    orden: int = 0


class Maquina(BaseModel):
    model_config = ConfigDict(extra="allow")
    codigo: str
    nombre: str
    familia: str = ""
    linea: str = ""
    orden: int = 0
    plc: str = Field(default="", description="PLC lógico de origen. Vacío = SIN ORIGEN.")
    maquina_fuente: str = Field(default="", description="Si el PLC es de otra máquina (origen compartido), el código de esa máquina.")
    asignacion: str = ""
    observacion: str = ""
    estado_marcha_valor: Optional[int] = Field(default=None, description="Polaridad propia; vacío = la de parametros.")
    variables: List[Variable] = Field(default_factory=list)
    grupos: List[Grupo] = Field(default_factory=list)


class PlcLogico(BaseModel):
    model_config = ConfigDict(extra="allow")
    nombre: str
    modelo: str = ""
    protocolo: str = ""
    red: str = ""
    host: str = ""
    plc_id: str = Field(default="", description="Id del PLC en el backend. Vacío = el host (IP).")
    rack: int = 0
    slot: int = 0
    transporte: str = Field(default="s7comm", description="s7comm | opcua | ethernetip")
    enip_tags: str = Field(default="", description="Solo ethernetip: lista `nombre;IN|OUT;offset;TIPO[;factor]`.")
    enip: dict = Field(default_factory=dict, description="Solo ethernetip: modo, instancias, tamaños, RPI…")
    s7_tags: str = Field(default="", description="Lista de tags S7comm para darlo de alta (cuando se tengan los offsets).")
    dbs: Dict[str, int] = Field(default_factory=dict,
                                description="Nombre simbólico del DB → número (DB_DATA: 5). Permite casar los tags del "
                                            "Excel con los DBn.nombre del driver S7comm cuando un nombre se repite en varios DB.")
    autoalta: bool = Field(default=True, description="Darlo de alta solo al arrancar el backend (si tiene host y "
                                                     "lista de tags). False = solo a mano.")
    observacion: str = ""

    def tiene_lista(self) -> bool:
        """¿Tiene lo necesario para leer? S7comm: alguna línea de tag con dirección; EtherNet/IP: sus tags."""
        transporte = self.transporte or "s7comm"
        if transporte == "s7comm":
            return any(l.strip() and not l.strip().startswith("#") for l in (self.s7_tags or "").splitlines())
        if transporte == "ethernetip":
            return bool((self.enip_tags or "").strip())
        return True

    def id_backend(self) -> str:
        """
        Id con el que este PLC está (o estará) dado de alta en el backend: el
        `plc_id` si se indicó; si no, la IP. Cuando el `host` no es una IP
        pelada sino una dirección completa (`s7://10.0.0.5:1102/0/2`: puerto
        propio, pasarela…) se usa el nombre del PLC lógico, que es único y
        legible; varias pasarelas pueden compartir IP.
        """
        if (self.plc_id or "").strip():
            return self.plc_id.strip()
        host = (self.host or "").strip()
        return self.nombre if "://" in host else host


class Linea(BaseModel):
    model_config = ConfigDict(extra="allow")
    codigo: str
    nombre: str = ""
    orden: int = 0


class Parametros(BaseModel):
    model_config = ConfigDict(extra="allow")
    antiguedad_max_s: float = Field(default=15.0, ge=1, description="Dato más viejo que esto = SIN COMUNICACIÓN.")
    estado_marcha_valor: int = Field(default=1, description="Valor de ESTADO_MAQUINA que significa EN MARCHA (polaridad por confirmar).")
    turno_planta_plc: str = Field(default="", description="PLC cuyos TURNOn_ACT marcan el turno de planta (respaldo).")
    intervalo_ws_ms: int = Field(default=1000, ge=0, description="Cada cuánto se difunde el mensaje `planta` por WebSocket. 0 = no.")
    ws_detalle: str = Field(default="resumen", description="`resumen` (máquinas con estado, tarjeta y resumen, sin `grupos`; "
                                                            "≈60 KB) o `completo` (todo, ≈600 KB) en el mensaje WebSocket.")
    turnos: Dict[str, List[str]] = Field(
        default_factory=dict,
        description='Horario de turnos de respaldo, por si no se ha podido leer nunca del PLC (TURNOn_INI / '
                    'TURNOn_FIN): {"1": ["06:00", "14:00"], "2": ["14:00", "22:00"], "3": ["22:00", "06:00"]}.')


class VistaPlanta(BaseModel):
    model_config = ConfigDict(extra="allow")
    indicadores: List[Campo] = Field(default_factory=list)
    tarjetas: Dict[str, List[Campo]] = Field(default_factory=dict, description="código de máquina → campos de su tarjeta")


class ModeloPlanta(BaseModel):
    model_config = ConfigDict(extra="allow")
    version: int = VERSION_MODELO
    revision_plcs: int = Field(default=0, description="Revisión de las listas de tags de los PLC (las de TIA) que ya "
                                                      "lleva este modelo. La sube el modelo inicial; ver Planta.cargar.")
    nombre: str = "Planta"
    origen: str = ""
    parametros: Parametros = Field(default_factory=Parametros)
    plcs: List[PlcLogico] = Field(default_factory=list)
    lineas: List[Linea] = Field(default_factory=list)
    maquinas: List[Maquina] = Field(default_factory=list)
    vista_planta: VistaPlanta = Field(default_factory=VistaPlanta)

    def plc_logico(self, nombre: str) -> Optional[PlcLogico]:
        for p in self.plcs:
            if p.nombre == nombre:
                return p
        return None

    def maquina(self, codigo: str) -> Optional[Maquina]:
        for m in self.maquinas:
            if m.codigo.lower() == (codigo or "").lower():
                return m
        return None


# ====================================================================== #
# Índice de tags del backend por PLC (para resolver fuentes)
# ====================================================================== #
class _IndiceTags:
    """
    Los tags que publica el backend para UN plc_id, consultables por el
    nombre que usa el modelo (el de TIA). `dbs` es el mapa opcional
    «nombre simbólico del DB → número» del PLC lógico (`DB_DATA` → 5), que
    permite casar `DB_DATA.ESTADO_MAQUINA` con el `DB5.ESTADO_MAQUINA` que
    publica el driver S7comm aunque haya otro ESTADO_MAQUINA en otro DB.
    """

    def __init__(self, entradas: Dict[str, dict], dbs: Optional[Dict[str, int]] = None) -> None:
        self.por_full: Dict[str, dict] = {}
        self.por_norm: Dict[str, dict] = {}
        self.por_tramo: Dict[str, List[dict]] = {}
        self.dbs = {normalizar_tag(k): int(v) for k, v in (dbs or {}).items() if str(v).strip().isdigit()}
        for e in entradas.values():
            full = e.get("tag") or ""
            self.por_full[full] = e
            self.por_norm[normalizar_tag(full)] = e
            self.por_tramo.setdefault(normalizar_tag(ultimo_tramo(full)), []).append(e)

    def buscar(self, tag: str, tag_backend: str = "") -> Tuple[Optional[dict], str]:
        """
        (entrada, cómo se resolvió). Orden: `tag_backend` explícito, nombre
        exacto, normalizado (sin comillas/espacios/mayúsculas), DB simbólico
        traducido a número, sufijo único, último tramo si es único.
        """
        if tag_backend:
            e = self.por_full.get(tag_backend) or self.por_norm.get(normalizar_tag(tag_backend))
            if e is not None:
                return e, "tag_backend"
        if not tag:
            return None, ""
        e = self.por_full.get(tag)
        if e is not None:
            return e, "exacto"
        norm = normalizar_tag(tag)
        e = self.por_norm.get(norm)
        if e is not None:
            return e, "normalizado"
        tramo = normalizar_tag(ultimo_tramo(tag))
        if "." in norm:
            prefijo = norm.rsplit(".", 1)[0]
            n = self.dbs.get(prefijo)
            if n is not None:
                e = self.por_norm.get(f"db{n}.{tramo}")
                if e is not None:
                    return e, "db_simbolico"
        sufijo = [v for k, v in self.por_norm.items() if k.endswith("." + norm)]
        if len(sufijo) == 1:
            return sufijo[0], "sufijo"
        cand = self.por_tramo.get(tramo, [])
        if len(cand) == 1:
            return cand[0], "nombre"
        return None, "ambiguo" if len(cand) > 1 else "no_encontrado"


# ====================================================================== #
# Estadísticas en memoria (promedio / máx / mín por turno)
# ====================================================================== #
class _Serie:
    __slots__ = ("n", "suma", "minimo", "maximo", "turno", "desde", "_ultima")

    def __init__(self, turno: Optional[int]) -> None:
        self.n, self.suma, self.minimo, self.maximo = 0, 0.0, None, None
        self.turno, self.desde = turno, _iso(_ahora())
        self._ultima = 0.0

    def agregar(self, v: float) -> None:
        # Como mucho una muestra por segundo: `estado()` lo llaman a la vez el
        # WebSocket y cada cliente REST, y el promedio no debe depender de cuántos sean.
        ahora = time.monotonic()
        if ahora - self._ultima < 0.9:
            return
        self._ultima = ahora
        self.n += 1
        self.suma += v
        self.minimo = v if self.minimo is None else min(self.minimo, v)
        self.maximo = v if self.maximo is None else max(self.maximo, v)

    def resumen(self) -> dict:
        return {"muestras": self.n, "promedio": round(self.suma / self.n, 3) if self.n else None,
                "minimo": self.minimo, "maximo": self.maximo, "desde": self.desde, "turno": self.turno}


# ====================================================================== #
# La planta
# ====================================================================== #
class Planta:
    """
    Carga/guarda el modelo y calcula el estado vivo a partir del snapshot
    del PlcManager (`snapshot_fn()` → {"plcs": {...}, "tags": {...}}).
    """

    def __init__(self, datos_dir: Path, snapshot_fn: Callable[[], dict],
                 hosts_fn: Optional[Callable[[], Dict[str, str]]] = None,
                 inicial: Optional[Path] = None) -> None:
        self.ruta = Path(datos_dir) / "planta.json"
        self.ruta_memoria = Path(datos_dir) / "planta_estado.json"
        self._snapshot_fn = snapshot_fn
        self._hosts_fn = hosts_fn or (lambda: {})
        self._inicial = inicial
        self._lock = threading.Lock()
        self.modelo = ModeloPlanta()
        self.cargado_de = ""
        # Memoria viva: estado anterior y desde cuándo, turno anterior, series.
        self._estado_previo: Dict[str, str] = {}
        self._estado_desde: Dict[str, str] = {}
        self._turno_previo: Dict[str, Optional[int]] = {}
        self._series: Dict[Tuple[str, str], _Serie] = {}
        self._ultimo_guardado_memoria = 0.0
        # Horario de turnos leído de cada PLC ({plc: {"1": ["06:00", "14:00"], …}}), recordado
        # en disco para seguir sabiéndolo con el PLC desconectado; y cuándo se miró por última vez.
        self._horarios: Dict[str, Dict[str, List[str]]] = {}
        self._horario_mirado: Dict[str, float] = {}
        # Totales del mes por máquina: los calcula el histórico (BD) y aquí solo se muestran.
        self._totales_mes: Dict[str, dict] = {}
        self._totales_mes_motivo = "todavía no se han calculado (base de datos sin conectar o recién arrancado)"

    # ------------------------------------------------------------------ #
    # Persistencia
    # ------------------------------------------------------------------ #
    def cargar(self) -> None:
        crudo = leer_json_tolerante(self.ruta, None)
        if isinstance(crudo, dict) and crudo.get("maquinas") is not None:
            try:
                self.modelo = ModeloPlanta.model_validate(crudo)
                self.cargado_de = str(self.ruta)
            except Exception as exc:  # noqa: BLE001
                logger.error("planta.json inválido (%s): se arranca con el modelo inicial.", exc)
                crudo = None
        if (not isinstance(crudo, dict) or crudo.get("maquinas") is None) and self._inicial and Path(self._inicial).is_file():
            try:
                self.modelo = ModeloPlanta.model_validate(leer_json_tolerante(Path(self._inicial), {}))
                self.cargado_de = str(self._inicial)
                self.guardar()
                logger.info("Planta: modelo inicial cargado de %s (%d máquinas).", self._inicial, len(self.modelo.maquinas))
            except Exception as exc:  # noqa: BLE001
                logger.error("No se pudo cargar el modelo inicial de planta %s: %s", self._inicial, exc)
        self._completar_desde_inicial()
        memoria = leer_json_tolerante(self.ruta_memoria, {})
        if isinstance(memoria, dict):
            self._estado_previo = dict(memoria.get("estado", {}))
            self._estado_desde = dict(memoria.get("estado_desde", {}))
            horarios = memoria.get("horarios", {})
            if isinstance(horarios, dict):
                self._horarios = {k: v for k, v in horarios.items() if isinstance(v, dict)}

    def _completar_desde_inicial(self) -> None:
        """
        Un `datos/planta.json` guardado por una versión anterior no trae la
        lista de tags de cada PLC: entonces solo llevaba lo que ya tenía
        dirección en el Excel (a veces nada) y el resto «pendiente de offset».
        Si el modelo inicial trae una revisión más nueva de esas listas, se
        les pone a los PLC que siguen con la lista preliminar; lo que el
        usuario haya configurado no se toca. Se hace una vez por revisión.
        """
        if not self._inicial or not Path(self._inicial).is_file() or str(self.cargado_de) == str(self._inicial):
            return
        try:
            inicial = ModeloPlanta.model_validate(leer_json_tolerante(Path(self._inicial), {}))
        except Exception as exc:  # noqa: BLE001
            logger.warning("No se pudo leer el modelo inicial %s para completar los PLC: %s", self._inicial, exc)
            return
        if self.modelo.revision_plcs >= inicial.revision_plcs:
            return
        de_fabrica = {p.nombre: p for p in inicial.plcs}
        completados = []
        for p in self.modelo.plcs:
            q = de_fabrica.get(p.nombre)
            if q is None or not q.tiene_lista() or (p.transporte or "s7comm") != (q.transporte or "s7comm"):
                continue
            if not self._lista_preliminar(p, q):
                continue
            p.s7_tags, p.enip_tags = q.s7_tags, q.enip_tags
            if not p.dbs:
                p.dbs = dict(q.dbs)
            if not p.enip:
                p.enip = dict(q.enip or {})
            for extra in ("tags_con_direccion", "tags_pendientes"):
                if hasattr(q, extra):
                    setattr(p, extra, getattr(q, extra))
            completados.append(p.nombre)
        self.modelo.revision_plcs = inicial.revision_plcs
        self.guardar()
        if completados:
            logger.info("Planta: lista de tags completada desde el modelo inicial para %s.", ", ".join(completados))

    @staticmethod
    def _lista_preliminar(p: PlcLogico, q: PlcLogico) -> bool:
        """
        ¿La lista de `p` es todavía la preliminar que generó la importación del
        Excel y no una que haya puesto el usuario? Lo es si no tiene ninguna
        línea útil, si aún lleva líneas «<offset pendiente>», o si —sin mapa
        `dbs`— todas sus direcciones están ya en la lista nueva `q`.
        """
        if not p.tiene_lista() or "<offset pendiente>" in (p.s7_tags or ""):
            return True
        if p.dbs or (p.transporte or "s7comm") != "s7comm":
            return False
        try:
            from app.drivers.s7comm_driver import parsear_tags
            mias = {(t.area, t.db, t.offset, t.bit) for t in parsear_tags(p.s7_tags)}
            nuevas = {(t.area, t.db, t.offset, t.bit) for t in parsear_tags(q.s7_tags)}
        except ValueError:
            return False
        return mias < nuevas

    def guardar(self) -> None:
        with self._lock:
            escribir_json_atomico(self.ruta, self.modelo.model_dump(mode="json"))

    def _guardar_memoria(self, forzar: bool = False) -> None:
        if not forzar and time.monotonic() - self._ultimo_guardado_memoria < 5:
            return
        self._ultimo_guardado_memoria = time.monotonic()
        try:
            escribir_json_atomico(self.ruta_memoria, {"estado": self._estado_previo, "estado_desde": self._estado_desde,
                                                      "horarios": self._horarios})
        except Exception as exc:  # noqa: BLE001
            logger.debug("No se pudo guardar planta_estado.json: %s", exc)

    def reemplazar(self, datos: dict) -> ModeloPlanta:
        """Valida y sustituye el modelo entero (PUT /planta, importación)."""
        nuevo = ModeloPlanta.model_validate(datos)
        self._validar_coherencia(nuevo)
        with self._lock:
            self.modelo = nuevo
            self._series.clear()
        self.guardar()
        self.cargado_de = str(self.ruta)
        return nuevo

    @staticmethod
    def _validar_coherencia(m: ModeloPlanta) -> None:
        codigos = [x.codigo for x in m.maquinas]
        repetidos = {c for c in codigos if codigos.count(c) > 1}
        if repetidos:
            raise ValueError(f"Códigos de máquina repetidos: {', '.join(sorted(repetidos))}.")
        plcs = {p.nombre for p in m.plcs}
        for maq in m.maquinas:
            if maq.plc and maq.plc not in plcs:
                raise ValueError(f"La máquina {maq.codigo} usa el PLC '{maq.plc}', que no está en `plcs`.")
            for g in maq.grupos:
                for c in g.campos:
                    if c.tipo not in TIPOS_CAMPO:
                        raise ValueError(f"{maq.codigo}/{g.codigo}/{c.codigo}: tipo '{c.tipo}' no válido ({', '.join(TIPOS_CAMPO)}).")
                    for f in c.fuentes:
                        if f.plc and f.plc not in plcs:
                            raise ValueError(f"{maq.codigo}/{g.codigo}/{c.codigo}: PLC '{f.plc}' no está en `plcs`.")

    # ------------------------------------------------------------------ #
    # Resumen del modelo (sin valores)
    # ------------------------------------------------------------------ #
    def resumen(self) -> dict:
        m = self.modelo
        snap = self._snapshot_seguro()
        plcs_backend = snap.get("plcs", {})
        hosts = self._hosts_fn() or {}
        plcs = []
        for p in m.plcs:
            pid = self._resolver_plc_id(p, plcs_backend, hosts)
            maqs = [x.codigo for x in m.maquinas if x.plc == p.nombre]
            plcs.append({"nombre": p.nombre, "modelo": p.modelo, "protocolo": p.protocolo, "red": p.red, "host": p.host,
                         "plc_id": pid or p.id_backend(), "dado_de_alta": bool(pid),
                         "conectado": bool(plcs_backend.get(pid, {}).get("conectado")) if pid else False,
                         "maquinas": maqs})
        por_linea: Dict[str, List[str]] = {}
        for x in m.maquinas:
            por_linea.setdefault(x.linea, []).append(x.codigo)
        return {
            "nombre": m.nombre, "version": m.version, "origen": m.origen, "cargado_de": self.cargado_de,
            "fichero": str(self.ruta), "parametros": m.parametros.model_dump(),
            "lineas": [{**ln.model_dump(), "maquinas": por_linea.get(ln.codigo, [])} for ln in sorted(m.lineas, key=lambda z: z.orden)],
            "maquinas": len(m.maquinas), "con_origen": sum(1 for x in m.maquinas if x.plc),
            "sin_origen": sum(1 for x in m.maquinas if not x.plc),
            "campos": sum(len(g.campos) for x in m.maquinas for g in x.grupos),
            "variables": sum(len(x.variables) for x in m.maquinas),
            "plcs": plcs,
        }

    # ------------------------------------------------------------------ #
    # Estado vivo
    # ------------------------------------------------------------------ #
    def _snapshot_seguro(self) -> dict:
        try:
            return self._snapshot_fn() or {}
        except Exception as exc:  # noqa: BLE001
            logger.debug("Snapshot no disponible: %s", exc)
            return {}

    @staticmethod
    def _resolver_plc_id(p: PlcLogico, plcs_backend: Dict[str, dict], hosts: Dict[str, str]) -> str:
        """plc_id real en el backend para un PLC lógico (por id, o por host), '' si no está dado de alta."""
        candidatos = [p.plc_id, p.id_backend(), p.host]
        for c in candidatos:
            if c and c in plcs_backend:
                return c
        for pid, host in hosts.items():
            if p.host and host == p.host:
                return pid
        return ""

    def estado(self, maquina: Optional[str] = None, detalle: bool = True) -> dict:
        """
        El JSON ordenado de toda la planta (o de una máquina) con los valores
        actuales. Con `detalle=False` las máquinas van sin `grupos` (queda el
        estado, la tarjeta de planta y el `resumen` por rol): es lo que viaja
        por WebSocket por defecto.
        """
        m = self.modelo
        snap = self._snapshot_seguro()
        plcs_backend: Dict[str, dict] = snap.get("plcs", {}) or {}
        tags_backend: Dict[str, dict] = snap.get("tags", {}) or {}
        hosts = self._hosts_fn() or {}
        ahora = _ahora()
        ahora_utc = datetime.now(timezone.utc)
        max_s = float(m.parametros.antiguedad_max_s)

        # 1) Índices por PLC lógico
        ctx: Dict[str, dict] = {}
        for p in m.plcs:
            pid = self._resolver_plc_id(p, plcs_backend, hosts)
            info = plcs_backend.get(pid, {}) if pid else {}
            entradas = {k: v for k, v in tags_backend.items() if k.startswith(pid + "|")} if pid else {}
            sin_act = info.get("sin_actividad_s")
            conectado = bool(info.get("conectado"))
            valida = conectado and (sin_act is None or float(sin_act) <= max_s)
            motivo = ("" if valida else
                      ("PLC no dado de alta en el backend" if not pid else
                       ("PLC desconectado" if not conectado else f"sin lecturas desde hace {float(sin_act):.0f} s")))
            ctx[p.nombre] = {"plc": p, "plc_id": pid, "indice": _IndiceTags(entradas, p.dbs), "conectado": conectado,
                             "sin_actividad_s": sin_act, "valida": valida, "motivo": motivo,
                             "estado_conexion": info.get("estado", "")}
            if valida:
                self._recordar_horario(p.nombre, ctx[p.nombre]["indice"], ahora_utc, max_s)

        # 2) Turno de planta (respaldo)
        turno_planta = self._turno_de(ctx.get(m.parametros.turno_planta_plc), ahora_utc, max_s) if m.parametros.turno_planta_plc else {"activo": None, "flags": {}}

        # 3) Máquinas
        maquinas_out: Dict[str, dict] = {}
        for maq in m.maquinas:
            if maquina and maq.codigo.lower() != maquina.lower():
                continue
            maquinas_out[maq.codigo] = self._estado_maquina(maq, ctx, turno_planta, ahora, ahora_utc, max_s)

        # 4) Agregados de planta (solo con todas las máquinas)
        salida: dict = {"timestamp": _iso(ahora), "type": "planta", "nombre": m.nombre,
                        "turno_planta": {**turno_planta, "fuente": m.parametros.turno_planta_plc},
                        "parametros": {"antiguedad_max_s": max_s, "estado_marcha_valor": m.parametros.estado_marcha_valor}}
        if maquina:
            unica = next(iter(maquinas_out.values()), None)
            if unica is None:
                raise KeyError(f"No existe la máquina '{maquina}' en el modelo de planta.")
            salida["maquina"] = unica
            return salida
        salida["contadores"] = self._contadores(maquinas_out)
        if not detalle:
            for m_out in maquinas_out.values():
                m_out.pop("grupos", None)
        salida["detalle"] = detalle
        lineas = []
        for ln in sorted(m.lineas, key=lambda z: z.orden):
            maqs = [maquinas_out[x.codigo] for x in sorted(m.maquinas, key=lambda z: z.orden) if x.linea == ln.codigo]
            lineas.append({"codigo": ln.codigo, "nombre": ln.nombre, "orden": ln.orden,
                           "cabecera": self._cabecera_linea(maqs), "maquinas": maqs})
        sueltas = [maquinas_out[x.codigo] for x in m.maquinas if not any(x.linea == ln.codigo for ln in m.lineas)]
        if sueltas:
            lineas.append({"codigo": "", "nombre": "Sin línea", "orden": 999, "cabecera": self._cabecera_linea(sueltas), "maquinas": sueltas})
        salida["lineas"] = lineas
        salida["indicadores"] = [self._campo_indicador(c, maquinas_out, salida, turno_planta, ahora)
                                 for c in m.vista_planta.indicadores]
        self._guardar_memoria()
        return salida

    # ---- turno ------------------------------------------------------- #
    @staticmethod
    def _valor_entrada(e: Optional[dict], ahora_utc: datetime, max_s: float) -> Tuple[Any, Optional[float]]:
        """(valor, antigüedad_s) de una entrada del snapshot. Valor None si no hay dato."""
        if not e:
            return None, None
        v = e.get("value")
        ts = e.get("timestamp")
        edad = None
        if ts:
            try:
                edad = (ahora_utc - datetime.fromisoformat(str(ts).replace("Z", "+00:00"))).total_seconds()
            except ValueError:
                edad = None
        return v, edad

    def _turno_de(self, c: Optional[dict], ahora_utc: datetime, max_s: float) -> dict:
        """Lee TURNO1/2/3_ACT en el PLC de un contexto. {activo, flags, ambiguo}."""
        if not c or not c["valida"]:
            return {"activo": None, "flags": {}}
        flags: Dict[str, Any] = {}
        for n in (1, 2, 3):
            e, _ = c["indice"].buscar(f"TURNO{n}_ACT")
            v, _edad = self._valor_entrada(e, ahora_utc, max_s)
            if v is not None:
                flags[f"T{n}"] = bool(v)
        activos = [n for n in (1, 2, 3) if flags.get(f"T{n}")]
        return {"activo": activos[0] if activos else None, "flags": flags, "ambiguo": len(activos) > 1}

    # ---- horario de turnos ------------------------------------------- #
    def _recordar_horario(self, plc: str, indice: _IndiceTags, ahora_utc: datetime, max_s: float) -> None:
        """Lee TURNOn_INI / TURNOn_FIN del PLC (una vez por minuto) y lo guarda en la memoria."""
        ahora = time.monotonic()
        if ahora - self._horario_mirado.get(plc, 0.0) < 60.0:
            return
        self._horario_mirado[plc] = ahora
        leido: Dict[str, List[str]] = {}
        for n in (1, 2, 3):
            ini, _ = self._valor_entrada(indice.buscar(f"TURNO{n}_INI")[0], ahora_utc, max_s)
            fin, _ = self._valor_entrada(indice.buscar(f"TURNO{n}_FIN")[0], ahora_utc, max_s)
            a, b = _turnos.a_hora(ini), _turnos.a_hora(fin)
            if a is not None and b is not None and a != b:
                leido[str(n)] = [a.strftime("%H:%M:%S"), b.strftime("%H:%M:%S")]
        if leido and leido != self._horarios.get(plc):
            self._horarios[plc] = leido
            self._guardar_memoria(forzar=True)

    def _horario_de_plc(self, plc: str) -> Tuple[_turnos.Horario, str]:
        """(horario, de dónde sale): el del PLC de la máquina, el de planta o el de `parametros.turnos`."""
        if plc:
            h = _turnos.horario_desde(self._horarios.get(plc, {}))
            if h:
                return h, "plc"
        planta = self.modelo.parametros.turno_planta_plc
        if planta:
            h = _turnos.horario_desde(self._horarios.get(planta, {}))
            if h:
                return h, "planta"
        h = _turnos.horario_desde(self.modelo.parametros.turnos or {})
        return h, ("parametros" if h else "")

    def horario_turnos(self, maquina: str) -> Tuple[_turnos.Horario, str]:
        """Horario de turnos que rige para una máquina y su origen (`plc`, `planta`, `parametros` o '')."""
        maq = self.modelo.maquina(maquina)
        return self._horario_de_plc(maq.plc if maq else "")

    def fijar_totales_mes(self, totales: Optional[Dict[str, dict]], motivo: str = "") -> None:
        """Lo llama la tarea del histórico con {máquina: {horas, produccion_m, motivos…}}; None = no se pudo."""
        if totales is None:
            self._totales_mes_motivo = motivo or "no se pudieron calcular"
            return
        self._totales_mes, self._totales_mes_motivo = dict(totales), ""

    # ---- máquina ----------------------------------------------------- #
    def _estado_maquina(self, maq: Maquina, ctx: Dict[str, dict], turno_planta: dict,
                        ahora: datetime, ahora_utc: datetime, max_s: float) -> dict:
        c = ctx.get(maq.plc) if maq.plc else None
        comunicacion = {"conectado": bool(c and c["conectado"]), "valida": bool(c and c["valida"]),
                        "sin_actividad_s": c["sin_actividad_s"] if c else None,
                        "plc_id": c["plc_id"] if c else "", "motivo": (c["motivo"] if c else "sin PLC asignado")}
        # Turno activo: el del PLC de la máquina, si no el de planta.
        turno = self._turno_de(c, ahora_utc, max_s) if c else {"activo": None, "flags": {}}
        turno_activo = turno["activo"] if turno["activo"] is not None else turno_planta.get("activo")
        origen_turno = "maquina" if turno["activo"] is not None else ("planta" if turno_planta.get("activo") else "")
        if self._turno_previo.get(maq.codigo) != turno_activo:
            self._turno_previo[maq.codigo] = turno_activo
            for k in [k for k in self._series if k[0] == maq.codigo]:
                self._series.pop(k, None)

        grupos_out, estado_maq, motivo = [], None, ""
        campos_por_rol: Dict[str, dict] = {}
        campos_por_variable: Dict[str, dict] = {}
        for g in sorted(maq.grupos, key=lambda z: z.orden):
            campos_out = []
            for campo in g.campos:
                r = self._campo(campo, maq, c, turno_activo, ahora, ahora_utc, max_s)
                campos_out.append(r)
                if campo.rol and campo.rol not in campos_por_rol and r.get("calidad") in ("ok", "sin_comunicacion", "sin_origen", "sin_tag"):
                    campos_por_rol[campo.rol] = r
                if campo.variable and campo.tipo == "tag" and campo.variable not in campos_por_variable:
                    campos_por_variable[campo.variable] = r
                if campo.tipo == "estado" and estado_maq is None:
                    estado_maq, motivo = r.get("valor"), r.get("motivo", "")
            grupos_out.append({"codigo": g.codigo, "nombre": g.nombre, "orden": g.orden, "campos": campos_out})

        if estado_maq is None:   # máquina sin campo de estado en su detalle
            estado_maq = SIN_ORIGEN if not maq.plc else (SIN_COMUNICACION if not comunicacion["valida"] else DETENIDA)
            motivo = comunicacion["motivo"] if estado_maq != DETENIDA else "sin campo de estado en el modelo"

        # Desde cuándo está en este estado (memoria persistida)
        if self._estado_previo.get(maq.codigo) != estado_maq:
            self._estado_previo[maq.codigo] = estado_maq
            self._estado_desde[maq.codigo] = _iso(ahora)
        estado_desde = self._estado_desde.get(maq.codigo)

        # Velocidad mientras está EN MARCHA (para «Mín. en marcha»): serie aparte.
        vel = campos_por_rol.get("velocidad_principal")
        if estado_maq == EN_MARCHA and vel and vel.get("variable") and self._numero(vel) is not None:
            self._serie(maq.codigo, f"{vel['variable']}@marcha", turno_activo).agregar(self._numero(vel))

        # Cálculos que dependen de la máquina entera (segunda pasada)
        for g in grupos_out:
            for r in g["campos"]:
                if r.get("tipo") == "calculado":
                    self._calcular_en_maquina(r, maq, campos_por_rol, estado_maq, estado_desde, turno_activo,
                                              campos_por_variable)

        # Inicio y fin del turno activo como fecha-hora local (para el rango «Turno» de las gráficas).
        horario, origen_horario = self._horario_de_plc(maq.plc)
        lim = _turnos.limites(turno_activo, ahora.replace(tzinfo=None), horario) if turno_activo else None
        turno_out = {**turno, "origen": origen_turno,
                     "inicio": lim[0].isoformat(timespec="seconds") if lim else None,
                     "fin": lim[1].isoformat(timespec="seconds") if lim else None,
                     "horario": _turnos.como_texto(horario), "horario_origen": origen_horario}

        return {
            "codigo": maq.codigo, "nombre": maq.nombre, "familia": maq.familia, "linea": maq.linea, "orden": maq.orden,
            "plc": maq.plc, "plc_id": comunicacion["plc_id"], "maquina_fuente": maq.maquina_fuente,
            "estado": estado_maq, "estado_desde": estado_desde, "motivo": motivo,
            "turno_activo": turno_activo, "turno": turno_out,
            "comunicacion": comunicacion,
            "resumen": {rol: {"valor": r.get("valor"), "texto": r.get("texto"), "unidad": r.get("unidad"),
                              "calidad": r.get("calidad")}
                        for rol, r in campos_por_rol.items()},
            "tarjeta": [self._campo(cp, maq, c, turno_activo, ahora, ahora_utc, max_s)
                        for cp in self.modelo.vista_planta.tarjetas.get(maq.codigo, [])],
            "grupos": grupos_out,
        }

    # ---- campo ------------------------------------------------------- #
    def _campo(self, campo: Campo, maq: Maquina, c: Optional[dict], turno_activo: Optional[int],
               ahora: datetime, ahora_utc: datetime, max_s: float) -> dict:
        base = {"codigo": campo.codigo, "nombre": campo.nombre, "tipo": campo.tipo, "rol": campo.rol,
                "variable": campo.variable, "unidad": campo.unidad, "formato": campo.formato,
                "valor": None, "texto": "—", "calidad": "sin_dato", "motivo": ""}
        if campo.tipo == "no_necesario":
            return {**base, "calidad": "no_necesario", "motivo": "sin fuente equivalente en el proyecto TIA"}
        if campo.tipo == "interfaz":
            return {**base, "calidad": "interfaz"}
        if campo.tipo == "interno":
            return {**base, "calidad": "interno", "motivo": "lo calcula el estado de la máquina"}
        if campo.tipo == "calculado":
            return {**base, "calidad": "calculado", "calculo": campo.calculo, "ref": campo.ref}
        if not maq.plc and not any(f.plc for f in campo.fuentes):
            return {**base, "valor": SIN_ORIGEN if campo.tipo == "estado" else None,
                    "texto": SIN_ORIGEN if campo.tipo == "estado" else "—", "calidad": "sin_origen",
                    "motivo": "máquina sin PLC asignado"}

        # Fuentes → lecturas
        lecturas = []
        for f in campo.fuentes:
            cf = c if (not f.plc or (c and f.plc == c["plc"].nombre)) else self._ctx_de(f.plc)
            e, como = (cf["indice"].buscar(f.tag, f.tag_backend) if cf else (None, "sin_plc"))
            v, edad = self._valor_entrada(e, ahora_utc, max_s)
            valida = bool(cf and cf["valida"]) and e is not None
            lecturas.append({"fuente": f, "entrada": e, "como": como, "valor": v, "edad": edad,
                             "valida": valida, "ctx": cf})
        if not lecturas:
            return {**base, "calidad": "sin_tag", "motivo": "campo sin fuentes"}

        if campo.tipo == "estado":
            return self._campo_estado(base, campo, maq, lecturas)
        if campo.tipo == "turno_indicador":
            return self._campo_turno_indicador(base, lecturas)
        if campo.tipo == "rango_horario":
            return self._campo_rango(base, campo, lecturas)
        if campo.tipo == "turno":
            return self._campo_turno(base, campo, maq, lecturas, turno_activo)
        return self._campo_tag(base, campo, maq, lecturas[0], turno_activo)

    def _ctx_de(self, nombre_plc: str) -> Optional[dict]:
        """Contexto de un PLC distinto del de la máquina (p. ej. excepción de estado de I3A vía I2B)."""
        # Se reconstruye bajo demanda a partir del snapshot (caso raro).
        p = self.modelo.plc_logico(nombre_plc)
        if p is None:
            return None
        snap = self._snapshot_seguro()
        plcs_backend = snap.get("plcs", {}) or {}
        pid = self._resolver_plc_id(p, plcs_backend, self._hosts_fn() or {})
        info = plcs_backend.get(pid, {}) if pid else {}
        entradas = {k: v for k, v in (snap.get("tags") or {}).items() if k.startswith(pid + "|")} if pid else {}
        sin_act = info.get("sin_actividad_s")
        conectado = bool(info.get("conectado"))
        valida = conectado and (sin_act is None or float(sin_act) <= float(self.modelo.parametros.antiguedad_max_s))
        return {"plc": p, "plc_id": pid, "indice": _IndiceTags(entradas, p.dbs), "conectado": conectado,
                "sin_actividad_s": sin_act, "valida": valida,
                "motivo": "" if valida else ("PLC no dado de alta en el backend" if not pid else "PLC desconectado")}

    def _convertir(self, campo: Campo, valor: Any) -> Tuple[Any, str]:
        """(valor convertido, texto para mostrar)."""
        if valor is None:
            return None, "—"
        if isinstance(valor, bool):
            return valor, "Sí" if valor else "No"
        if isinstance(valor, (int, float)):
            v = float(valor) * float(campo.factor or 1.0)
            dec = campo.decimales
            if dec is None:
                dec = 0 if float(v).is_integer() and campo.factor == 1.0 else 2
            v = round(v, dec) if dec is not None else v
            if isinstance(v, float) and v.is_integer() and (dec == 0):
                v = int(v)
            texto = f"{v:,.{dec}f}".replace(",", " ") if dec else f"{int(v):,}".replace(",", " ")
            if campo.formato == "porcentaje" or campo.unidad == "%":
                texto = f"{texto} %"
            elif campo.unidad:
                texto = f"{texto} {campo.unidad}"
            return v, texto
        if isinstance(valor, str) and campo.formato == "hh:mm":
            m = re.match(r"^(\d{1,2}):(\d{2})", valor)
            return (f"{int(m.group(1)):02d}:{m.group(2)}" if m else valor), (f"{int(m.group(1)):02d}:{m.group(2)}" if m else valor)
        return valor, str(valor)

    def _campo_tag(self, base: dict, campo: Campo, maq: Maquina, lec: dict, turno_activo: Optional[int]) -> dict:
        f: Fuente = lec["fuente"]
        fuente_out = {"plc": f.plc or maq.plc, "tag": f.tag, "tag_backend": (lec["entrada"] or {}).get("tag", ""),
                      "resuelto": lec["como"], "antiguedad_s": round(lec["edad"], 1) if lec["edad"] is not None else None}
        if lec["entrada"] is None:
            motivo = {"sin_plc": "PLC no dado de alta", "ambiguo": "varios tags del PLC coinciden con el nombre",
                      "no_encontrado": "el PLC no publica ese tag"}.get(lec["como"], "tag no resuelto")
            return {**base, "calidad": "sin_tag" if lec["como"] != "sin_plc" else "sin_comunicacion",
                    "motivo": motivo, "fuente": fuente_out}
        if not lec["valida"]:
            v, texto = self._convertir(campo, lec["valor"])
            return {**base, "valor": v, "texto": texto, "calidad": "sin_comunicacion",
                    "motivo": (lec["ctx"] or {}).get("motivo", "sin comunicación"), "fuente": fuente_out}
        v, texto = self._convertir(campo, lec["valor"])
        if isinstance(v, (int, float)) and not isinstance(v, bool) and campo.variable:
            self._serie(maq.codigo, campo.variable, turno_activo).agregar(float(v))
        return {**base, "valor": v, "texto": texto, "calidad": "ok" if v is not None else "sin_dato", "fuente": fuente_out}

    def _campo_estado(self, base: dict, campo: Campo, maq: Maquina, lecturas: List[dict]) -> dict:
        lec = lecturas[0]
        f: Fuente = lec["fuente"]
        fuente_out = {"plc": f.plc or maq.plc, "tag": f.tag, "tag_backend": (lec["entrada"] or {}).get("tag", ""),
                      "resuelto": lec["como"], "antiguedad_s": round(lec["edad"], 1) if lec["edad"] is not None else None}
        if lec["ctx"] is None or not lec["ctx"]["plc_id"]:
            return {**base, "valor": SIN_COMUNICACION, "texto": SIN_COMUNICACION, "calidad": "sin_comunicacion",
                    "motivo": "PLC no dado de alta en el backend", "fuente": fuente_out}
        if not lec["ctx"]["valida"]:
            return {**base, "valor": SIN_COMUNICACION, "texto": SIN_COMUNICACION, "calidad": "sin_comunicacion",
                    "motivo": lec["ctx"]["motivo"], "fuente": fuente_out}
        if lec["entrada"] is None:
            return {**base, "valor": SIN_COMUNICACION, "texto": SIN_COMUNICACION, "calidad": "sin_tag",
                    "motivo": "el PLC no publica el tag de estado", "fuente": fuente_out}
        v = lec["valor"]
        if v is None:
            return {**base, "valor": SIN_COMUNICACION, "texto": SIN_COMUNICACION, "calidad": "sin_dato",
                    "motivo": "sin lectura todavía", "fuente": fuente_out}
        marcha_val = maq.estado_marcha_valor if maq.estado_marcha_valor is not None else self.modelo.parametros.estado_marcha_valor
        try:
            en_marcha = (int(v) == int(marcha_val)) if not isinstance(v, bool) else (v == bool(marcha_val))
        except (TypeError, ValueError):
            en_marcha = bool(v)
        est = EN_MARCHA if en_marcha else DETENIDA
        return {**base, "valor": est, "texto": est, "valor_plc": v, "calidad": "ok", "fuente": fuente_out,
                "nota": "polaridad 0/1 por confirmar en el PLC" if marcha_val in (0, 1) else ""}

    def _campo_turno(self, base: dict, campo: Campo, maq: Maquina, lecturas: List[dict], turno_activo: Optional[int]) -> dict:
        por_turno: Dict[str, Any] = {}
        detalle: Dict[str, dict] = {}
        calidad_global, motivo = "ok", ""
        for lec in lecturas:
            n = lec["fuente"].turno
            clave = f"T{n}" if n else lec["fuente"].tag
            v, texto = self._convertir(campo, lec["valor"]) if lec["entrada"] is not None else (None, "—")
            por_turno[clave] = v
            detalle[clave] = {"tag": lec["fuente"].tag, "texto": texto, "resuelto": lec["como"], "valida": lec["valida"]}
            if lec["entrada"] is None:
                calidad_global, motivo = "sin_tag", "alguna fuente no se encontró en el PLC"
            elif not lec["valida"] and calidad_global == "ok":
                calidad_global, motivo = "sin_comunicacion", (lec["ctx"] or {}).get("motivo", "sin comunicación")
        activo_clave = f"T{turno_activo}" if turno_activo else None
        valor = por_turno.get(activo_clave) if activo_clave else None
        texto = detalle.get(activo_clave, {}).get("texto", "—") if activo_clave else "—"
        if activo_clave and activo_clave in por_turno and isinstance(valor, (int, float)) and not isinstance(valor, bool) and campo.variable:
            self._serie(maq.codigo, campo.variable, turno_activo).agregar(float(valor))
        if not activo_clave and calidad_global == "ok":
            calidad_global, motivo = "sin_turno", "no hay turno activo (TURNOn_ACT) para elegir la fuente"
        return {**base, "valor": valor, "texto": texto, "turno": turno_activo, "por_turno": por_turno,
                "fuentes": detalle, "calidad": calidad_global, "motivo": motivo}

    def _campo_turno_indicador(self, base: dict, lecturas: List[dict]) -> dict:
        flags = {}
        for lec in lecturas:
            n = lec["fuente"].turno
            if n and lec["entrada"] is not None and lec["valida"]:
                flags[f"T{n}"] = bool(lec["valor"])
        activos = [k for k, v in flags.items() if v]
        if not flags:
            return {**base, "calidad": "sin_comunicacion", "motivo": "sin lectura de los indicadores de turno", "flags": {}}
        valor = activos[0] if activos else None
        return {**base, "valor": valor, "texto": valor or "—", "flags": flags, "calidad": "ok",
                "motivo": "varios turnos activos a la vez" if len(activos) > 1 else ("ningún turno activo" if not activos else "")}

    def _campo_rango(self, base: dict, campo: Campo, lecturas: List[dict]) -> dict:
        partes = {}
        calidad = "ok"
        for lec in lecturas:
            papel = lec["fuente"].papel or ("inicio" if lec["fuente"].tag.upper().endswith("_INI") else "fin")
            v, texto = self._convertir(Campo(codigo="x", nombre="x", formato="hh:mm"), lec["valor"]) if lec["entrada"] is not None else (None, "—")
            partes[papel] = v
            if lec["entrada"] is None:
                calidad = "sin_tag"
            elif not lec["valida"] and calidad == "ok":
                calidad = "sin_comunicacion"
        ini, fin = partes.get("inicio"), partes.get("fin")
        texto = f"{ini or '—'} – {fin or '—'}"
        return {**base, "valor": {"inicio": ini, "fin": fin}, "texto": texto, "calidad": calidad}

    # ---- cálculos ---------------------------------------------------- #
    def _serie(self, maquina: str, variable: str, turno: Optional[int]) -> _Serie:
        k = (maquina, variable)
        s = self._series.get(k)
        if s is None or s.turno != turno:
            s = self._series[k] = _Serie(turno)
        return s

    @staticmethod
    def _numero(r: Optional[dict]) -> Optional[float]:
        if not r or r.get("calidad") != "ok":
            return None
        v = r.get("valor")
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    def _calcular_en_maquina(self, r: dict, maq: Maquina, por_rol: Dict[str, dict], estado: str,
                             estado_desde: Optional[str], turno_activo: Optional[int],
                             por_variable: Optional[Dict[str, dict]] = None) -> None:
        calc = r.get("calculo") or ""
        if not calc:
            # Campo calculado sin `calculo` (así vienen los de las rompedoras): se deduce del nombre.
            calc, ref = calculo_por_nombre(r.get("nombre", ""))
            if calc:
                r["calculo"] = calc
                if ref and not r.get("ref"):
                    r["ref"] = ref
        var_vel = (por_rol.get("velocidad_principal") or {}).get("variable")
        if calc == "texto_estado":
            hora = (estado_desde or "")[11:16]
            nombre = {EN_MARCHA: "En marcha", DETENIDA: "Detenida", SIN_COMUNICACION: "Sin comunicación",
                      SIN_ORIGEN: "Sin origen"}.get(estado, estado)
            r.update({"valor": estado_desde, "texto": f"{nombre} desde {hora}" if hora else nombre,
                      "calidad": "ok", "estado": estado})
        elif calc in ("max_ventana", "min_en_marcha"):
            clave = (maq.codigo, var_vel if calc == "max_ventana" else f"{var_vel}@marcha") if var_vel else None
            s = self._series.get(clave) if clave else None
            if s and s.n:
                v = s.maximo if calc == "max_ventana" else s.minimo
                r.update({"valor": v, "texto": f"{v:.1f} {r.get('unidad') or ''}".strip(), "calidad": "ok",
                          "detalle": {"desde": s.desde, "muestras": s.n, "turno": s.turno},
                          "nota": "ventana = desde el inicio del turno o del servicio; para otra ventana, "
                                  "GET /historico/resumen (velocidad.max / velocidad.min_en_marcha)"})
            else:
                r.update({"calidad": "sin_dato",
                          "motivo": ("la máquina no tiene velocidad en el modelo" if not var_vel else
                                     "todavía sin muestras" if calc == "max_ventana" else
                                     "todavía sin muestras con la máquina en marcha")})
        elif calc == "suma_turnos":
            ref = r.get("ref") or ""
            partes = {f"T{n}": self._numero((por_variable or {}).get(f"{ref}_t{n}")) for n in (1, 2, 3)}
            faltan = [k for k, v in partes.items() if v is None]
            if faltan:
                r.update({"calidad": "sin_dato", "detalle": partes,
                          "motivo": f"sin lectura de {', '.join(faltan)} ({ref}_t1..3)"})
            else:
                total = round(sum(partes.values()), 2)
                r.update({"valor": total, "texto": f"{total:.2f} {r.get('unidad') or ''}".strip(), "calidad": "ok",
                          "detalle": partes})
        elif calc == "totales_mes":
            self._calcular_totales_mes(r, maq)
        elif calc == "inicio_estado":
            r.update({"valor": estado_desde, "texto": (estado_desde or "")[11:16] if estado_desde else "—", "calidad": "ok",
                      "estado": estado})
        elif calc == "promedio_turno":
            ref = r.get("ref") or (por_rol.get("velocidad_principal") or {}).get("variable")
            s = self._series.get((maq.codigo, ref)) if ref else None
            if s and s.n:
                res = s.resumen()
                r.update({"valor": res["promedio"], "texto": f"{res['promedio']:.2f} {r.get('unidad') or ''}".strip(),
                          "calidad": "ok", "detalle": res, "nota": "promedio en memoria desde el inicio del turno o del servicio"})
            else:
                r.update({"calidad": "sin_dato", "motivo": "todavía sin muestras"})
        elif calc == "resumen_actual_max_min":
            ref = r.get("ref") or (por_rol.get("velocidad_principal") or {}).get("variable")
            s = self._series.get((maq.codigo, ref)) if ref else None
            actual = self._numero(por_rol.get("velocidad_principal"))
            if s and s.n:
                res = s.resumen()
                r.update({"valor": {"actual": actual, "maximo": res["maximo"], "minimo": res["minimo"]},
                          "texto": f"{actual if actual is not None else '—'} / {res['maximo']} / {res['minimo']}", "calidad": "ok",
                          "nota": "máximo y mínimo en memoria desde el inicio del turno o del servicio"})
            else:
                r.update({"calidad": "sin_dato", "motivo": "todavía sin muestras"})
        elif calc == "relacion_salida_alimentacion":
            sal, ali = self._numero(por_rol.get("velocidad_principal")), self._numero(por_rol.get("velocidad_alimentacion"))
            if sal is not None and ali:
                rel = round(sal / ali, 3)
                r.update({"valor": rel, "texto": f"{rel:.3f}", "calidad": "ok"})
            else:
                r.update({"calidad": "sin_dato", "motivo": "faltan velocidad de salida o de alimentación"})
        elif calc == "horas_turno_detalle":
            mar, det = self._numero(por_rol.get("horas_marcha_turno")), self._numero(por_rol.get("horas_detenida_turno"))
            r.update({"valor": {"en_marcha": mar, "detenida": det}, "texto": f"{mar if mar is not None else '—'} h / {det if det is not None else '—'} h",
                      "calidad": "ok" if mar is not None or det is not None else "sin_dato"})
        else:
            r.update({"calidad": "pendiente", "motivo": f"cálculo '{calc or 'sin definir'}' no implementado en el backend"})

    def _calcular_totales_mes(self, r: dict, maq: Maquina) -> None:
        """Horas y metros del mes en curso, tal como los dejó la tarea del histórico."""
        t = self._totales_mes.get(maq.codigo)
        if t is None:
            r.update({"calidad": "sin_dato", "motivo": self._totales_mes_motivo or "sin datos del mes para esta máquina"})
            return
        detalle = {"desde": t.get("desde"), "hasta": t.get("hasta")}
        motivos = t.get("motivos") or {}
        unidad = (r.get("unidad") or "").strip().lower()
        if unidad == "m":
            v = t.get("produccion_m")
            if v is None:
                r.update({"calidad": "sin_dato", "motivo": motivos.get("produccion_m", "sin producción registrada este mes"),
                          "detalle": detalle})
            else:
                r.update({"valor": v, "texto": f"{v:,.0f} m".replace(",", " "), "calidad": "ok", "detalle": detalle})
            return
        mar, det = (t.get("horas") or {}).get("en_marcha"), (t.get("horas") or {}).get("detenida")
        if mar is None and det is None:
            r.update({"calidad": "sin_dato", "motivo": motivos.get("horas", "sin horas registradas este mes"),
                      "detalle": detalle})
        elif "trabajo" in _sin_acentos(r.get("nombre", "")):      # rompedoras: solo las horas de trabajo
            r.update({"valor": mar, "texto": f"{mar:.2f} h" if mar is not None else "—", "calidad": "ok",
                      "detalle": {**detalle, "detenida": det}})
        else:
            r.update({"valor": {"en_marcha": mar, "detenida": det},
                      "texto": f"{mar if mar is not None else '—'} h / {det if det is not None else '—'} h",
                      "calidad": "ok", "detalle": detalle})

    def _contadores(self, maquinas: Dict[str, dict]) -> dict:
        c = {"maquinas": len(maquinas), "con_origen": 0, "en_marcha": 0, "detenidas": 0, "sin_comunicacion": 0, "sin_origen": 0}
        for m in maquinas.values():
            e = m["estado"]
            if m["plc"]:
                c["con_origen"] += 1
            if e == EN_MARCHA:
                c["en_marcha"] += 1
            elif e == DETENIDA:
                c["detenidas"] += 1
            elif e == SIN_COMUNICACION:
                c["sin_comunicacion"] += 1
            else:
                c["sin_origen"] += 1
        return c

    def _suma_rol(self, maquinas: List[dict], rol: str, familia: Optional[str] = None) -> dict:
        total, con_dato, candidatas = 0.0, 0, 0
        for m in maquinas:
            if familia and m["familia"] != familia:
                continue
            if not m["plc"]:
                continue
            candidatas += 1
            v = self._numero(m["resumen"].get(rol))
            if v is not None:
                total += v
                con_dato += 1
        return {"valor": round(total, 3) if con_dato else None, "con_dato": con_dato, "con_fuente": candidatas,
                "cobertura": f"{con_dato}/{candidatas}"}

    def _cabecera_linea(self, maqs: List[dict]) -> dict:
        prod = self._suma_rol(maqs, "produccion_turno", "Integrados")
        return {"rompedoras": sum(1 for m in maqs if m["familia"] == "Rompedoras"),
                "integrados": sum(1 for m in maqs if m["familia"] == "Integrados"),
                "texto": f"{sum(1 for m in maqs if m['familia'] == 'Rompedoras')} rompedoras · "
                         f"{sum(1 for m in maqs if m['familia'] == 'Integrados')} integrados",
                "produccion_turno": prod, "en_marcha": sum(1 for m in maqs if m["estado"] == EN_MARCHA)}

    def _campo_indicador(self, campo: Campo, maquinas: Dict[str, dict], salida: dict, turno_planta: dict, ahora: datetime) -> dict:
        base = {"codigo": campo.codigo, "nombre": campo.nombre, "tipo": campo.tipo, "unidad": campo.unidad,
                "calculo": campo.calculo, "valor": None, "texto": "—", "calidad": "calculado", "motivo": ""}
        if campo.tipo == "no_necesario":
            return {**base, "calidad": "no_necesario", "motivo": "no se implementa (ver Excel: EN PAUSA)"}
        if campo.tipo == "interfaz":
            return {**base, "calidad": "interfaz"}
        if campo.tipo == "turno_indicador":
            # El indicador de turno de planta se resuelve con el PLC indicado en las fuentes (o el de planta).
            plc = next((f.plc for f in campo.fuentes if f.plc), "") or self.modelo.parametros.turno_planta_plc
            ctx = self._ctx_de(plc) if plc else None
            t = self._turno_de(ctx, datetime.now(timezone.utc), float(self.modelo.parametros.antiguedad_max_s))
            v = f"T{t['activo']}" if t.get("activo") else None
            return {**base, "valor": v, "texto": v or "—", "flags": t.get("flags", {}),
                    "calidad": "ok" if t.get("flags") else "sin_comunicacion", "plc": plc}
        lista = list(maquinas.values())
        cont = salida.get("contadores", {})
        calc = campo.calculo
        if calc == "fecha_hora":
            return {**base, "valor": _iso(ahora), "texto": ahora.strftime("%d/%m/%Y %H:%M:%S"), "calidad": "ok",
                    "zona": str(ahora.tzinfo)}
        if calc in ("contador_en_marcha", "contador_detenidas", "contador_sin_comunicacion", "contador_sin_origen"):
            clave = {"contador_en_marcha": "en_marcha", "contador_detenidas": "detenidas",
                     "contador_sin_comunicacion": "sin_comunicacion", "contador_sin_origen": "sin_origen"}[calc]
            return {**base, "valor": cont.get(clave), "texto": str(cont.get(clave, "—")), "calidad": "ok",
                    "subtexto": f"de {cont.get('con_origen', 0)} con origen" if clave != "sin_origen" else f"de {cont.get('maquinas', 0)}"}
        if calc == "produccion_turno_planta":
            s = self._suma_rol(lista, "produccion_turno", "Integrados")
            return {**base, "valor": s["valor"], "texto": f"{s['valor']:,.0f} {campo.unidad}".replace(",", " ") if s["valor"] is not None else "—",
                    "calidad": "ok" if s["con_dato"] else "sin_dato", "cobertura": s["cobertura"], "detalle": s}
        if calc == "horas_planta":
            mar, det = self._suma_rol(lista, "horas_marcha_turno"), self._suma_rol(lista, "horas_detenida_turno")
            return {**base, "valor": {"en_marcha": mar["valor"], "detenida": det["valor"]},
                    "texto": f"{mar['valor'] if mar['valor'] is not None else '—'} h / {det['valor'] if det['valor'] is not None else '—'} h",
                    "calidad": "ok" if (mar["con_dato"] or det["con_dato"]) else "sin_dato",
                    "cobertura": {"en_marcha": mar["cobertura"], "detenida": det["cobertura"]}}
        if calc == "cabecera_linea":
            ln = next((l for l in salida.get("lineas", []) if l["codigo"] == (campo.ref or "")), None)
            if ln is None:
                return {**base, "calidad": "sin_dato", "motivo": f"línea '{campo.ref}' no está en el modelo"}
            return {**base, "valor": ln["cabecera"], "texto": ln["cabecera"]["texto"], "calidad": "ok", "linea": ln["codigo"]}
        return {**base, "calidad": "pendiente", "motivo": f"cálculo '{calc or 'sin definir'}' no implementado"}

    # ------------------------------------------------------------------ #
    # Utilidades para otras capas
    # ------------------------------------------------------------------ #
    def tags_para_historizar(self) -> List[dict]:
        """
        Lista para PUT /historico/tags: una entrada por variable de máquina
        con PLC propio (las máquinas con origen compartido NO se repiten: su
        dato se guarda bajo la máquina fuente).
        """
        return [{k: t[k] for k in ("plc_id", "tag", "maquina", "variable", "unidad", "activo")}
                for t in self._tags_del_modelo()]

    def tags_automaticos(self) -> List[dict]:
        """
        Lo mismo, para el historizador AUTOMÁTICO: solo las variables
        numéricas, cada una con su `clase` (estado | velocidad | contador),
        que decide cada cuánto se guarda.
        """
        return [t for t in self._tags_del_modelo() if t["clase"]]

    def _tags_del_modelo(self) -> List[dict]:
        snap = self._snapshot_seguro()
        plcs_backend = snap.get("plcs", {}) or {}
        hosts = self._hosts_fn() or {}
        salida, vistos = [], set()
        for maq in self.modelo.maquinas:
            if not maq.plc or maq.maquina_fuente:
                continue
            p = self.modelo.plc_logico(maq.plc)
            if p is None:
                continue
            pid = self._resolver_plc_id(p, plcs_backend, hosts) or p.id_backend()
            if not pid:          # PLC lógico sin host ni plc_id (p. ej. S7-300 sin pasarela todavía)
                continue
            entradas = {k: v for k, v in (snap.get("tags") or {}).items() if k.startswith(pid + "|")}
            indice = _IndiceTags(entradas, p.dbs)
            for var in maq.variables:
                if not var.tag:
                    continue
                e, _como = indice.buscar(var.tag)
                tag_backend = (e or {}).get("tag") or var.tag
                clave = (pid, tag_backend)
                if clave in vistos:
                    continue
                vistos.add(clave)
                salida.append({"plc_id": pid, "tag": tag_backend, "maquina": maq.codigo, "variable": var.codigo,
                               "unidad": var.unidad, "activo": True, "tipo_dato": var.tipo_dato,
                               "clase": clase_de_variable(var.codigo, var.unidad, var.tipo_dato)})
        return salida

    def catalogo_bd(self) -> Tuple[List[dict], List[dict]]:
        """Filas para las tablas Maquinas y Variables_maquina (ver app/db/esquema.sql)."""
        maquinas, variables = [], []
        for maq in sorted(self.modelo.maquinas, key=lambda z: (z.linea, z.orden)):
            p = self.modelo.plc_logico(maq.plc) if maq.plc else None
            maquinas.append({"codigo": maq.codigo, "nombre": maq.nombre, "familia": maq.familia, "linea": maq.linea,
                             "orden": maq.orden, "plc_origen": maq.plc, "plc_host": p.host if p else "",
                             "maquina_fuente": maq.maquina_fuente,
                             "estado": "activa" if maq.plc else "sin_origen", "observacion": maq.observacion})
            for i, var in enumerate(maq.variables, 1):
                variables.append({"codigo_maquina": maq.codigo, "variable": var.codigo, "nombre": var.nombre,
                                  "grupo": ",".join(var.grupos)[:100], "orden": var.orden or i, "unidad": var.unidad,
                                  "tag_plc": var.tag, "plc": var.plc or maq.plc, "tipo": var.tipo_dato,
                                  "factor": var.factor, "activo": 1})
        return maquinas, variables

    def plcs_para_alta(self) -> List[dict]:
        """Cuerpos de POST /plcs para los PLC lógicos (los que tengan lista de tags S7comm, u OPC UA)."""
        salida = []
        for p in self.modelo.plcs:
            if not p.host:
                continue
            cuerpo = {"host": p.host, "transporte": p.transporte or "s7comm", "nombre": p.nombre,
                      "plc_id": p.id_backend()}
            if (p.transporte or "s7comm") == "s7comm":
                cuerpo.update({"rack": p.rack, "slot": p.slot or (2 if "300" in p.modelo else 1), "s7_tags": p.s7_tags})
            elif p.transporte == "ethernetip":
                cuerpo.update({"enip_tags": p.enip_tags, "enip": dict(p.enip or {})})
            salida.append(cuerpo)
        return salida


# ====================================================================== #
# Alta en el backend de los PLC del modelo
# ====================================================================== #
async def alta_desde_modelo(planta: "Planta", manager: Any, solo: Optional[list] = None,
                            automatica: bool = False) -> List[dict]:
    """
    Da de alta en el PlcManager los PLC lógicos del modelo que tengan `host`
    y lista de tags y aún no estén gestionados. No hace falta que el PLC
    esté en la red: queda dado de alta y reintentando la conexión.

    `solo` limita a unos nombres. `automatica` (arranque del servicio) respeta
    el `autoalta: false` de cada PLC lógico. Devuelve un resultado por PLC:
    {plc, ok, mensaje, plc_id}.
    """
    resultados: List[dict] = []
    gestionados = set(manager.list_plc_ids())
    hosts = manager.hosts()
    logicos = {p.nombre: p for p in planta.modelo.plcs}
    for cuerpo in planta.plcs_para_alta():
        nombre = cuerpo["nombre"]
        logico = logicos[nombre]
        if solo and nombre not in solo:
            continue
        if automatica and not logico.autoalta:
            continue
        pid = cuerpo["plc_id"]
        if pid in gestionados or cuerpo["host"] in hosts.values():
            resultados.append({"plc": nombre, "ok": True, "mensaje": "ya estaba dado de alta", "plc_id": pid})
            continue
        if not logico.tiene_lista():
            falta = ("sin lista de tags EtherNet/IP: complétala en PUT /planta/plcs/{nombre} (enip_tags y enip)"
                     if cuerpo["transporte"] == "ethernetip" else
                     "sin lista de tags S7comm con offsets: complétala en PUT /planta/plcs/{nombre} (s7_tags)")
            resultados.append({"plc": nombre, "ok": False, "mensaje": falta})
            continue
        r = await manager.add_plc(**cuerpo)
        resultados.append({"plc": nombre, "ok": bool(r.get("ok")), "mensaje": r.get("mensaje", ""),
                           "plc_id": r.get("plc_id")})
        if r.get("ok"):
            gestionados.add(r.get("plc_id"))
            hosts = manager.hosts()
    return resultados
