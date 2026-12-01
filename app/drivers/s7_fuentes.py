# -*- coding: utf-8 -*-
"""
s7_fuentes.py
=============
De un fichero fuente de TIA Portal (`Generate source from blocks` → `.db`,
`.udt`, `.scl`) a la lista de tags con OFFSETS para el driver S7comm.

POR QUÉ EXISTE
--------------
S7comm no lleva nombres ni tipos: lee bytes de un DB por dirección absoluta.
Pedirle al usuario que copie offsets de TIA es inaceptable. Pero TIA exporta
la declaración del DB en un clic, y con ella se puede calcular dónde cae cada
variable con las reglas de un DB de "acceso estándar" (no optimizado):

  * BOOL ocupa un bit; los BOOL consecutivos se empaquetan en un byte.
  * Los tipos de 1 byte (BYTE, CHAR, SINT, USINT) van al siguiente byte.
  * Los de 2 o más bytes (INT, REAL, LREAL...) empiezan en byte PAR.
  * STRING[n] ocupa n+2 bytes y empieza en byte par.
  * ARRAY y STRUCT empiezan en byte par y se rellenan hasta byte par al
    terminar. Un ARRAY of BOOL empaqueta bits.
  * Un DB entero termina en byte par.

Es la misma regla que aplica TIA al rellenar la columna "Offset".

LO QUE ENTIENDE
---------------
    DATA_BLOCK "Data_block_1"
    { S7_Optimized_Access := 'FALSE' }
    VERSION : 0.1
    NON_RETAIN
       STRUCT
          prueba_variable : Bool;
          real_prueba : LReal := 1.0;
          entradas : Array[1..20] of Bool;
          nombre { ExternalAccessible := 'True' } : String[20];
          motor : Struct
             velocidad : Real;
             marcha : Bool;
          END_STRUCT;
          medida : "UDT_Analog";
       END_STRUCT;
    BEGIN
    END_DATA_BLOCK

    TYPE "UDT_Analog"
    VERSION : 0.1
       STRUCT
          valor : Real;
          alarma : Bool;
       END_STRUCT;
    END_TYPE

Un DB de instancia (`DATA_BLOCK "X" "FB_Motor"`) o un DB "de tipo"
(`DATA_BLOCK "X" "UDT_y"`) se resuelve si el FB/UDT viene en los ficheros;
si no, se avisa y se salta. Un DB con `S7_Optimized_Access := 'TRUE'` se
devuelve marcado: TIA no le da offsets y S7comm no lo puede leer.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

#: Tipos elementales: nombre TIA (en mayúsculas) -> (tipo del driver, bytes)
ELEMENTALES: Dict[str, Tuple[str, int]] = {
    "BOOL": ("BOOL", 0),
    "BYTE": ("BYTE", 1), "CHAR": ("CHAR", 1), "SINT": ("SINT", 1), "USINT": ("USINT", 1),
    "WORD": ("WORD", 2), "INT": ("INT", 2), "UINT": ("UINT", 2),
    "DATE": ("DATE", 2), "S5TIME": ("WORD", 2),
    "DWORD": ("DWORD", 4), "DINT": ("DINT", 4), "UDINT": ("UDINT", 4),
    "REAL": ("REAL", 4), "TIME": ("TIME", 4), "TIME_OF_DAY": ("TIME_OF_DAY", 4), "TOD": ("TIME_OF_DAY", 4),
    "LWORD": ("LWORD", 8), "LINT": ("LINT", 8), "ULINT": ("ULINT", 8), "LREAL": ("LREAL", 8),
}

#: Tipos que ocupan sitio pero no se pueden enseñar como un valor simple.
#: Se saltan (reservando su espacio) y se avisa.
OPACOS: Dict[str, int] = {"DTL": 12, "DATE_AND_TIME": 8, "DT": 8, "LTIME": 8,
                          "LDT": 8, "LTOD": 8, "WCHAR": 2}


#: Un DTL (12 bytes) no es un valor simple, pero sus campos sí: se publica
#: desplegado, igual que lo enseña el editor de TIA.
DTL_MIEMBROS: List[Tuple[str, str]] = [
    ("YEAR", "UINT"), ("MONTH", "USINT"), ("DAY", "USINT"), ("WEEKDAY", "USINT"),
    ("HOUR", "USINT"), ("MINUTE", "USINT"), ("SECOND", "USINT"), ("NANOSECOND", "UDINT")]


@dataclass
class TagCalculado:
    nombre: str
    offset: int
    bit: int
    tipo: str
    longitud: int = 0     # STRING[n]

    def linea(self, db: int) -> str:
        off = f"{self.offset}.{self.bit}" if self.tipo == "BOOL" else str(self.offset)
        t = f"STRING[{self.longitud}]" if self.tipo == "STRING" else self.tipo
        return f"{self.nombre};DB{db};{off};{t}"


@dataclass
class BloqueCalculado:
    nombre: str
    optimizado: bool
    tamano: int
    tags: List[TagCalculado] = field(default_factory=list)
    avisos: List[str] = field(default_factory=list)
    # "instancia": DATA_BLOCK "X" "FB"; "tipo": DATA_BLOCK "X" "UDT"; "global"
    clase: str = "global"
    base: str = ""
    # Número de DB si la propia fuente lo dice ("DB_DATA [DB100]", impresión de TIA).
    numero: Optional[int] = None


class ErrorFuente(ValueError):
    pass


# ====================================================================== #
# Tokenizador
# ====================================================================== #
_RE_COMENTARIO_BLOQUE = re.compile(r"\(\*.*?\*\)", re.S)
_RE_COMENTARIO_LINEA = re.compile(r"//[^\n]*")
_RE_ATRIBUTOS = re.compile(r"\{[^{}]*\}")
_RE_TOKEN = re.compile(r'"[^"]*"|\'[^\']*\'|[A-Za-z_][A-Za-z_0-9]*|\d+(?:\.\d+)?|:=|\.\.|[:;,\[\]()=+\-*/<>#.]')


def _tokens(texto: str) -> List[str]:
    texto = _RE_COMENTARIO_BLOQUE.sub(" ", texto)
    texto = _RE_COMENTARIO_LINEA.sub(" ", texto)
    return _RE_TOKEN.findall(texto)


_RE_CABECERA = re.compile(r"\b(DATA_BLOCK|TYPE|FUNCTION_BLOCK|FUNCTION|ORGANIZATION_BLOCK)\s+\"([^\"]+)\"", re.I)


def _optimizados(texto: str) -> Dict[str, Optional[bool]]:
    """
    {nombre_de_bloque: True/False/None} leyendo el atributo de CADA bloque.
    Un fichero puede traer varios DB y cada uno lleva el suyo; mirar el
    primero del fichero para todos marcaría mal a los demás.
    """
    salida: Dict[str, Optional[bool]] = {}
    cabeceras = list(_RE_CABECERA.finditer(texto))
    for i, m in enumerate(cabeceras):
        fin = cabeceras[i + 1].start() if i + 1 < len(cabeceras) else len(texto)
        trozo = texto[m.start():fin]
        a = re.search(r"S7_Optimized_Access\s*:=\s*'(TRUE|FALSE)'", trozo, re.I)
        salida[m.group(2)] = (a.group(1).upper() == "TRUE") if a else None
    return salida


# ====================================================================== #
# Parser de declaraciones
# ====================================================================== #
class _Parser:
    """Recorre los tokens de un STRUCT y devuelve un árbol de miembros."""

    def __init__(self, toks: List[str]) -> None:
        self.t = toks
        self.i = 0

    def ver(self, k: int = 0) -> str:
        j = self.i + k
        return self.t[j] if j < len(self.t) else ""

    def coger(self) -> str:
        tok = self.ver()
        self.i += 1
        return tok

    def esperar(self, tok: str) -> None:
        if self.ver().upper() != tok.upper():
            raise ErrorFuente(f"Se esperaba '{tok}' y llegó '{self.ver()}' (token {self.i}).")
        self.i += 1

    def saltar_hasta(self, *fines: str) -> None:
        fines_u = {f.upper() for f in fines}
        while self.ver() and self.ver().upper() not in fines_u:
            self.i += 1

    # ---- gramática ------------------------------------------------------ #
    def miembros(self) -> List[dict]:
        """Lee `nombre : tipo [:= init];` hasta END_STRUCT (que consume)."""
        salida: List[dict] = []
        while True:
            tok = self.ver()
            if not tok:
                raise ErrorFuente("STRUCT sin END_STRUCT.")
            if tok.upper() == "END_STRUCT":
                self.coger()
                if self.ver() == ";":
                    self.coger()
                return salida
            nombre = self.coger().strip('"')
            # Atributos de miembro ya se quitaron con _RE_ATRIBUTOS.
            self.esperar(":")
            tipo = self.tipo()
            # Valor inicial: se salta hasta el ';' de cierre (puede llevar
            # expresiones, arrays [1, 2, 3], strings con ';' dentro no).
            if self.ver() == ":=":
                self.saltar_hasta(";")
            if self.ver() == ";":
                self.coger()
            salida.append({"nombre": nombre, **tipo})

    def tipo(self) -> dict:
        tok = self.coger()
        u = tok.upper()
        if u == "ARRAY":
            self.esperar("[")
            dims: List[Tuple[int, int]] = []
            while True:
                a = int(self.coger())
                self.esperar("..")
                b = int(self.coger())
                dims.append((a, b))
                if self.ver() == ",":
                    self.coger()
                    continue
                break
            self.esperar("]")
            self.esperar("OF")
            return {"clase": "array", "dims": dims, "de": self.tipo()}
        if u == "STRUCT":
            return {"clase": "struct", "miembros": self.miembros()}
        if u in ("STRING", "WSTRING"):
            n = 254
            if self.ver() == "[":
                self.coger()
                n = int(self.coger())
                self.esperar("]")
            return {"clase": "string", "longitud": n, "ancho": 2 if u == "WSTRING" else 1}
        if tok.startswith('"'):
            # OJO: la clave es `udt`, no `nombre`: `nombre` es el del MIEMBRO
            # y se sobreescribe al expandir arrays.
            return {"clase": "udt", "udt": tok.strip('"')}
        if u in ELEMENTALES:
            return {"clase": "elemental", "tipo": u}
        if u in OPACOS:
            return {"clase": "opaco", "tipo": u, "bytes": OPACOS[u]}
        # Tipo desconocido: ocupa 0 y se avisa al colocar.
        return {"clase": "desconocido", "tipo": tok}


def _extraer_bloques(texto: str) -> Tuple[List[dict], Dict[str, dict]]:
    """
    Devuelve ([{nombre, base, optimizado, miembros}], {udt_nombre: miembros}).
    Un fichero puede traer varios bloques (TIA los concatena).
    """
    optimizados = _optimizados(texto)
    limpio = _RE_ATRIBUTOS.sub(" ", texto)
    toks = _tokens(limpio)
    p = _Parser(toks)
    bloques: List[dict] = []
    udts: Dict[str, dict] = {}
    while p.ver():
        tok = p.coger().upper()
        if tok == "DATA_BLOCK":
            nombre = p.coger().strip('"')
            base = ""
            if p.ver().startswith('"'):
                base = p.coger().strip('"')
            # Hasta STRUCT (DB global) o hasta BEGIN (DB de instancia/tipo,
            # sin declaración propia).
            miembros: Optional[List[dict]] = None
            while p.ver():
                u = p.ver().upper()
                if u == "STRUCT":
                    p.coger()
                    miembros = p.miembros()
                    break
                if u in ("BEGIN", "END_DATA_BLOCK"):
                    break
                p.coger()
            p.saltar_hasta("END_DATA_BLOCK")
            if p.ver():
                p.coger()
            bloques.append({"nombre": nombre, "base": base,
                            "optimizado": optimizados.get(nombre),
                            "miembros": miembros})
        elif tok == "TYPE":
            nombre = p.coger().strip('"')
            p.saltar_hasta("STRUCT")
            p.coger()
            udts[nombre] = {"miembros": p.miembros()}
            p.saltar_hasta("END_TYPE")
            if p.ver():
                p.coger()
        elif tok == "FUNCTION_BLOCK":
            # Su interfaz (VAR_INPUT/OUTPUT/IN_OUT/STATIC) es el layout del
            # DB de instancia. Se recoge en ese orden, que es el que usa TIA.
            nombre = p.coger().strip('"')
            miembros: List[dict] = []
            while p.ver() and p.ver().upper() not in ("BEGIN", "END_FUNCTION_BLOCK"):
                u = p.coger().upper()
                if u in ("VAR_INPUT", "VAR_OUTPUT", "VAR_IN_OUT", "VAR", "VAR_STAT", "VAR_STATIC"):
                    seccion = _Parser(p.t)
                    seccion.i = p.i
                    # Los miembros terminan en END_VAR, no END_STRUCT.
                    while seccion.ver() and seccion.ver().upper() != "END_VAR":
                        nom = seccion.coger().strip('"')
                        seccion.esperar(":")
                        tipo = seccion.tipo()
                        if seccion.ver() == ":=":
                            seccion.saltar_hasta(";")
                        if seccion.ver() == ";":
                            seccion.coger()
                        miembros.append({"nombre": nom, **tipo})
                    if seccion.ver():
                        seccion.coger()
                    p.i = seccion.i
                elif u == "VAR_TEMP":
                    p.saltar_hasta("END_VAR")
                    p.coger()
            p.saltar_hasta("END_FUNCTION_BLOCK")
            if p.ver():
                p.coger()
            udts[nombre] = {"miembros": miembros, "fb": True}
        # cualquier otro token de cabecera se ignora
    return bloques, udts


# ====================================================================== #
# Colocación (offsets)
# ====================================================================== #
class _Layout:
    def __init__(self) -> None:
        self.byte = 0
        self.bit = 0

    def a_byte(self) -> None:
        if self.bit:
            self.byte += 1
            self.bit = 0

    def a_palabra(self) -> None:
        self.a_byte()
        if self.byte % 2:
            self.byte += 1

    def colocar(self, prefijo: str, m: dict, udts: Dict[str, dict],
                salida: List[TagCalculado], avisos: List[str], pila: Tuple[str, ...] = ()) -> None:
        clase = m["clase"]
        nombre = f"{prefijo}{m.get('nombre', '')}" if m.get("nombre") else prefijo

        if clase == "elemental":
            tipo, tam = ELEMENTALES[m["tipo"]]
            if tipo == "BOOL":
                salida.append(TagCalculado(nombre, self.byte, self.bit, "BOOL"))
                self.bit += 1
                if self.bit == 8:
                    self.byte += 1
                    self.bit = 0
                return
            if tam == 1:
                self.a_byte()
            else:
                self.a_palabra()
            salida.append(TagCalculado(nombre, self.byte, 0, tipo))
            self.byte += tam
            return

        if clase == "string":
            self.a_palabra()
            if m.get("ancho", 1) == 1:
                salida.append(TagCalculado(nombre, self.byte, 0, "STRING", m["longitud"]))
            else:
                avisos.append(f"'{nombre}': WSTRING no se puede mostrar; se reserva su sitio.")
            self.byte += (m["longitud"] + 2) * m.get("ancho", 1)
            return

        if clase == "opaco" and m["tipo"] == "DTL":
            self.a_palabra()
            for campo, tipo in DTL_MIEMBROS:
                self.colocar(f"{nombre}.", {"clase": "elemental", "tipo": tipo, "nombre": campo},
                             udts, salida, avisos, pila)
            self.a_palabra()
            return

        if clase == "opaco":
            self.a_palabra()
            avisos.append(f"'{nombre}' ({m['tipo']}) no se puede mostrar como valor; se salta.")
            self.byte += m["bytes"]
            return

        if clase == "desconocido":
            avisos.append(f"'{nombre}': tipo '{m['tipo']}' desconocido; se salta y "
                          f"los offsets posteriores pueden estar mal.")
            return

        if clase == "array":
            self.a_palabra()
            de = m["de"]
            indices = [range(a, b + 1) for a, b in m["dims"]]
            # Un índice: nombre[i]. Varios: nombre[i,j], en orden de fila
            # (el mismo que TIA).
            if len(indices) == 1:
                for i in indices[0]:
                    self.colocar(f"{nombre}[{i}]", {**de, "nombre": ""}, udts, salida, avisos, pila)
            else:
                import itertools
                for combo in itertools.product(*indices):
                    idx = ",".join(str(c) for c in combo)
                    self.colocar(f"{nombre}[{idx}]", {**de, "nombre": ""}, udts, salida, avisos, pila)
            self.a_palabra()
            return

        if clase in ("struct", "udt"):
            if clase == "udt":
                u = udts.get(m["udt"])
                if u is None:
                    avisos.append(f"'{nombre}': el tipo \"{m['udt']}\" no viene en los "
                                  f"ficheros; exporta también su fuente (PLC data types). "
                                  f"Se salta y los offsets posteriores pueden estar mal.")
                    return
                if m["udt"] in pila:
                    avisos.append(f"'{nombre}': tipo recursivo \"{m['udt']}\"; se salta.")
                    return
                miembros = u["miembros"]
                pila = pila + (m["udt"],)
            else:
                miembros = m["miembros"]
            self.a_palabra()
            for hijo in miembros:
                self.colocar(f"{nombre}." if nombre else "", hijo, udts, salida, avisos, pila)
            self.a_palabra()
            return


def _colocar_bloque(b: dict, udts: Dict[str, dict]) -> BloqueCalculado:
    salida = BloqueCalculado(nombre=b["nombre"], optimizado=bool(b.get("optimizado")),
                             tamano=0, base=b.get("base", ""))
    miembros = b.get("miembros")
    if miembros is None and b.get("base"):
        u = udts.get(b["base"])
        if u is None:
            salida.clase = "instancia"
            salida.avisos.append(
                f"«{b['nombre']}» es un DB basado en \"{b['base']}\" y ese bloque no "
                f"viene en los ficheros: exporta también su fuente.")
            return salida
        salida.clase = "instancia" if u.get("fb") else "tipo"
        miembros = u["miembros"]
    if miembros is None:
        salida.avisos.append(f"«{b['nombre']}» no tiene declaración STRUCT.")
        return salida
    if salida.optimizado:
        salida.avisos.append(
            f"«{b['nombre']}» tiene 'Acceso optimizado al bloque': S7comm no puede "
            f"leerlo. En TIA: Propiedades → Atributos → desmarcar, compilar y cargar.")
    lay = _Layout()
    for m in miembros:
        lay.colocar("", m, udts, salida.tags, salida.avisos)
    lay.a_palabra()
    salida.tamano = lay.byte
    return salida


# ====================================================================== #
# Tabla pegada desde el editor del DB (Ctrl+A, Ctrl+C en TIA → Ctrl+V)
# ====================================================================== #
#
# TIA copia las filas del DB como texto tabulado con las columnas del editor:
#     Name  Data type  Offset  Start value  Retain  Accessible from HMI ...
# (con o sin cabecera; el Offset puede ser "..." si no se ha compilado, y
# las filas "Static" / "Struct" son contenedores). Es la forma que menos le
# pide a quien no sabe qué es un offset: seleccionar, copiar, pegar.
#
# Si la columna Offset trae números se USAN tal cual (es lo que dice TIA);
# si no, se calculan con el mismo motor que para las fuentes.
#
# OJO: un DB con ACCESO OPTIMIZADO no tiene columna Offset, y lo que viene
# detrás del tipo es el "Start value":
#     Name  Data type  Start value  Retain  Accessible from HMI ...
# Tomar ese número por un offset daría direcciones absurdas (0, 20, 50…).
# Se distingue de tres formas, por orden: la cabecera (si se pegó), la
# posición de la primera celda True/False (Retain) respecto al tipo, y que
# los supuestos offsets sean coherentes (crecientes y sin solaparse).

_TIPOS_TABLA = {t.lower(): t for t in list(ELEMENTALES) + list(OPACOS) + ["STRING", "WSTRING"]}
_RE_ARRAY_TABLA = re.compile(r"^array\s*\[(.+)\]\s*of\s+(.+)$", re.I)
_RE_STRING_TABLA = re.compile(r"^(w?string)\s*(?:\[\s*(\d+)\s*\])?$", re.I)
_BOOL_TABLA = {"true", "false", "verdadero", "falso", "wahr", "falsch"}
_RE_OFFSET_TABLA = re.compile(r"^(\d+)(?:\.(\d))?$")


def _offsets_coherentes(filas: List[tuple]) -> bool:
    """
    ¿Pueden ser offsets de verdad? Tienen que crecer y un tipo elemental no
    puede solaparse con el siguiente (un INT en el byte 0 obliga a que el
    siguiente empiece en el 2 o después). Los "Start value" de un DB
    optimizado (0, 0, 20, 0, 50…) no pasan esta prueba.
    """
    previo: Optional[float] = None
    tam_previo = 0.0
    for fila in filas:
        tipo, off = fila[1], fila[2]
        if off is None:
            continue
        if previo is not None and off < previo + tam_previo - 1e-9:
            return False
        nodo = _tipo_tabla(tipo)
        if nodo["clase"] == "elemental":
            tam = ELEMENTALES[nodo["tipo"]][1]
            tam_previo = float(tam) if tam else 0.1      # BOOL: un bit
        elif nodo["clase"] == "opaco":
            tam_previo = float(nodo["bytes"])
        else:
            tam_previo = 0.0    # struct / array / string: sus filas hijas pueden repetir el offset
        previo = off
    return True


def es_tabla(texto: str) -> bool:
    """¿Parece una tabla pegada del editor (y no una fuente .db)?"""
    if re.search(r"\b(DATA_BLOCK|TYPE|FUNCTION_BLOCK)\b", texto):
        return False
    lineas = [l for l in texto.splitlines() if l.strip()]
    if not lineas:
        return False
    # Tabuladores (lo normal al pegar de TIA) o columnas separadas por dos o
    # más espacios (si el texto pasó por algún sitio que convirtió los tabs).
    con_cols = sum(1 for l in lineas if "\t" in l or re.search(r"\S\s{2,}\S", l))
    return con_cols >= max(1, len(lineas) // 2)


def _tipo_tabla(txt: str) -> dict:
    """'Array[1..20] of Bool' / 'String[20]' / '"UDT_x"' / 'LReal' -> nodo de tipo."""
    t = (txt or "").strip()
    m = _RE_ARRAY_TABLA.match(t)
    if m:
        de = _tipo_tabla(m.group(2))
        try:
            dims = []
            for parte in m.group(1).split(","):
                a, _, b = parte.partition("..")
                dims.append((int(a.strip()), int(b.strip())))
        except ValueError:
            de = {"clase": "desconocido"}       # límites con constantes, o el tipo viene partido
        if de["clase"] == "desconocido":
            return {"clase": "desconocido", "tipo": t}
        return {"clase": "array", "dims": dims, "de": de}
    m = _RE_STRING_TABLA.match(t)
    if m:
        return {"clase": "string", "longitud": int(m.group(2) or 254),
                "ancho": 2 if m.group(1).lower().startswith("w") else 1}
    if t.startswith('"'):
        return {"clase": "udt", "udt": t.strip('"')}
    if t.lower() == "struct":
        return {"clase": "struct_tabla"}
    u = _TIPOS_TABLA.get(t.lower())
    if u in ELEMENTALES:
        return {"clase": "elemental", "tipo": u}
    if u in OPACOS:
        return {"clase": "opaco", "tipo": u, "bytes": OPACOS[u]}
    return {"clase": "desconocido", "tipo": t}


def parsear_tabla(nombre_fichero: str, texto: str) -> BloqueCalculado:
    """
    Filas del editor del DB → bloque con offsets.

    Anidamiento (`Struct`): si las filas traen su nivel —las celdas vacías
    que TIA deja delante del nombre al copiar, o la sangría de la impresión,
    que `partir_impresion` convierte en tabuladores— el Struct se cierra en
    cuanto llega una fila de su mismo nivel. Si no lo traen (texto sin
    tabuladores), se cierra cuando una fila cae antes de su inicio y, si no
    hay forma de saberlo, se deja abierto y se avisa.
    """
    salida = BloqueCalculado(nombre=nombre_fichero, optimizado=False, tamano=0,
                             clase="pegado", numero=numero_explicito(nombre_fichero))
    filas: List[tuple] = []                         # (nombre, tipo, offset, nivel)
    cabecera_con_offset: Optional[bool] = None      # None = no se pegó la cabecera
    huecos: List[int] = []                          # celdas entre el tipo y la 1.ª True/False
    retains: set = set()
    for linea in texto.splitlines():
        if not linea.strip():
            continue
        crudas = [c.strip() for c in linea.split("\t")]
        con_tabs = len(crudas) >= 2
        if not con_tabs:
            crudas = re.split(r"\s{2,}", linea.strip())
        # TIA pega columnas VACÍAS delante (la del icono, la de la sangría):
        # el nombre es la primera celda con texto, no la celda 0.
        pos = [i for i, c in enumerate(crudas) if c != ""]
        cols = [crudas[i] for i in pos]
        if not cols:
            continue
        nombre = cols[0].strip('"')
        if nombre.lower() in ("name", "nombre"):
            cabecera_con_offset = any("offset" in c.lower() or "desplaz" in c.lower() for c in cols[1:])
            continue  # cabecera
        if len(cols) < 2:
            continue  # "Static", "Input"...: fila de sección, sin tipo
        # El tipo es la PRIMERA celda posterior que parezca un tipo.
        tipo = ""
        idx_tipo = -1
        for i, c in enumerate(cols[1:], 1):
            if _tipo_tabla(c)["clase"] != "desconocido":
                tipo, idx_tipo = c, i
                break
        if not tipo:
            salida.avisos.append(f"Fila «{nombre}»: no se reconoció su tipo ({cols[1]}); se salta.")
            continue
        # El offset es la celda que sigue al tipo (con tabuladores se conoce
        # la posición exacta; sin ellos, el primer "n" o "n.b" posterior).
        j_tipo = pos[idx_tipo]
        if con_tabs:
            candidatas = crudas[j_tipo + 1:j_tipo + 2]
            # En una fila BOOL el propio Start value es "false"/"true": la
            # primera celda booleana llega una posición antes y no es el Retain.
            es_bool = _tipo_tabla(tipo).get("tipo") == "BOOL"
            for k in range(j_tipo + 1, len(crudas)):
                if crudas[k].lower() in _BOOL_TABLA:
                    huecos.append(k - j_tipo - 1 + (1 if es_bool else 0))
                    if not es_bool:
                        retains.add(crudas[k].lower())
                    break
        elif cabecera_con_offset:
            candidatas = cols[idx_tipo + 1:idx_tipo + 2]
        else:
            candidatas = cols[idx_tipo + 1:]
        off: Optional[float] = None
        for c in candidatas:
            m = _RE_OFFSET_TABLA.match(c)
            if m:
                off = float(m.group(1)) + (int(m.group(2)) / 10.0 if m.group(2) else 0.0)
                break
            if c == "...":
                break  # sin compilar: no hay offset
        filas.append((nombre, tipo, off, pos[0] if con_tabs else None))

    if not filas:
        salida.avisos.append("No se reconoció ninguna fila 'nombre / tipo'. Copia las "
                             "filas del editor del DB (Ctrl+A, Ctrl+C) y pégalas.")
        return salida

    # Si el DB se copió (o imprimió) con los Array y los DTL desplegados,
    # vienen también sus filas hijas (FP[0], FP[1]… / YEAR, MONTH…). El Array
    # y el DTL ya generan esos tags: las filas hijas se descartan.
    limpias: List[tuple] = []
    array_abierto = ""
    dtl_pendiente: List[str] = []
    for fila in filas:
        nombre, tipo = fila[0], fila[1]
        nodo = _tipo_tabla(tipo)
        if dtl_pendiente and nombre.upper() == dtl_pendiente[0]:
            dtl_pendiente.pop(0)
            continue
        dtl_pendiente = []
        if array_abierto and nombre.startswith(array_abierto + "["):
            continue
        array_abierto = nombre if nodo["clase"] == "array" else ""
        if nodo["clase"] == "opaco" and nodo["tipo"] == "DTL":
            dtl_pendiente = [c for c, _ in DTL_MIEMBROS]
        limpias.append(fila)
    filas = limpias

    # ¿La tabla trae de verdad una columna Offset?
    sin_columna = False
    if cabecera_con_offset is not None:
        sin_columna = not cabecera_con_offset
    elif huecos:
        # Estándar: tipo, Offset, Start value, Retain → 2 celdas en medio.
        # Optimizado: tipo, Start value, Retain → 1 celda.
        sin_columna = max(set(huecos), key=huecos.count) < 2
    if not sin_columna and not _offsets_coherentes(filas):
        sin_columna = True
    if sin_columna:
        filas = [(n, t, None, niv) for n, t, _, niv in filas]

    hay_offsets = any(f[2] is not None for f in filas)
    if sin_columna:
        seguro = len(retains) > 1     # Retain distinto por variable: solo existe en DB optimizados
        salida.avisos.append(
            ("Este DB tiene ACCESO OPTIMIZADO (no trae columna Offset y el Retain cambia de una "
             "variable a otra): " if seguro else
             "La tabla no trae columna Offset, así que el DB casi seguro tiene ACCESO OPTIMIZADO: ")
            + "S7comm no puede leerlo así. En TIA: Propiedades del DB → Atributos → desmarcar "
              "«Acceso optimizado al bloque», compilar y cargar. Los offsets de aquí están "
              "calculados para cuando el DB sea de acceso estándar; compáralos entonces con la "
              "columna Offset.")
    elif not hay_offsets:
        salida.avisos.append("Las filas no traen Offset (el DB no está compilado): se han "
                             "calculado. Compila y carga el DB en TIA para estar seguro.")

    # ¿Sirve el nivel de las filas para saber dónde acaba cada Struct? Solo si
    # la fila que sigue a algún Struct está más adentro que él; si todas
    # vienen al mismo nivel, el texto no conserva la sangría.
    con_niveles = any(_tipo_tabla(f[1])["clase"] == "struct_tabla" and f[3] is not None
                      and filas[i + 1][3] is not None and filas[i + 1][3] > f[3]
                      for i, f in enumerate(filas[:-1]))

    lay = _Layout()
    pila: List[Tuple[str, Optional[float], Optional[int]]] = []   # (nombre, offset_ini, nivel)
    dudoso = ""
    for nombre, tipo, off, nivel in filas:
        nodo = _tipo_tabla(tipo)
        if con_niveles and nivel is not None:
            while pila and pila[-1][2] is not None and nivel <= pila[-1][2]:
                pila.pop()
                lay.a_palabra()          # un Struct acaba en byte par
        elif off is not None:
            # Sin niveles: el Struct se cierra si una fila cae ANTES de su inicio
            # (no puede ser suya); si no, se mantiene abierto y se avisa al final.
            while pila and pila[-1][1] is not None and off < pila[-1][1]:
                pila.pop()
        prefijo = ".".join(p[0] for p in pila)
        prefijo = f"{prefijo}." if prefijo else ""
        if off is not None:
            lay.byte = int(off)
            lay.bit = int(round((off - int(off)) * 10))
        if nodo["clase"] == "struct_tabla":
            lay.a_palabra()
            pila.append((nombre, off, nivel))
            if not con_niveles:
                dudoso = nombre
            continue
        lay.colocar(prefijo, {**nodo, "nombre": nombre}, {}, salida.tags, salida.avisos)
        if nodo["clase"] == "udt":
            salida.avisos.append(f"'{prefijo}{nombre}' es un tipo \"{nodo['udt']}\": pega "
                                 f"también sus filas desplegadas, o usa la fuente .udt.")
    lay.a_palabra()
    salida.tamano = lay.byte
    if pila and dudoso:
        salida.avisos.append(
            f"Las filas posteriores a «{dudoso}» (Struct) se han tomado como "
            f"miembros suyos; si no lo son, sube la fuente .db (conserva la estructura) "
            f"o pega ese Struct por separado.")
    return salida


# ====================================================================== #
# Impresión de TIA (Proyecto → Imprimir → PDF) con varios DB
# ====================================================================== #
#
# El documento que imprime TIA trae, para cada bloque, un título
# "DB_DATA [DB100]", sus propiedades y la misma tabla del editor (con los
# Array y DTL desplegados). Pasado a texto conservando las columnas (pypdf
# en modo "layout", pdftotext -layout) queda:
#
#     DB_DATA [DB100]
#     DB_DATA Properties
#     ...
#     Name            Data type      Start value    Retain   Accessible ...
#        Static
#            TURNO1_INI   Time_Of_Day    TOD#00:00:00   True     True ...
#            FP           Array[0..9] of                False    True ...
#                         Bool
#
# Es la forma más cómoda de traer TODOS los DB de un PLC de una vez, con su
# número incluido. Los nombres y tipos largos vienen partidos en dos líneas.

_RE_TITULO_BLOQUE = re.compile(r"^\s*(\S.*?)\s*\[\s*(DB|FB|FC|OB)\s*(\d+)\s*\]\s*$", re.I)
_RE_CABECERA_IMPRESA = re.compile(r"^\s*(Name|Nombre)\s{2,}(Data type|Tipo de datos)\b(.*)$", re.I)
_RE_TROZO_NOMBRE = re.compile(r"^[\w\[\]\.]+$")
_RE_TIPO_CON_OFFSET = re.compile(r"^(.*\S)\s+(\d+\.\d)$")
_SECCIONES_IMPRESAS = {"static", "input", "output", "inout", "temp", "constant", "estático", "estatico"}


def _tipo_incompleto(txt: str) -> bool:
    """
    ¿Es el principio de un tipo que sigue en la línea de abajo? La impresión
    parte las celdas largas por donde caiga: "Array[0..9] of" / "Bool",
    "Array[1..3," / "1..8] of Int", "Date_And_Tim" / "e".
    """
    t = txt.strip().lower()
    if t.startswith("array"):
        # Solo los límites y, como mucho, el "of": lo que falta es el resto.
        return bool(re.match(r"^array\s*(\[[\d\.,\s\-]*(\]\s*(of?)?)?)?$", t))
    return len(t) >= 3 and any(n.startswith(t) and n != t for n in _TIPOS_TABLA)


def es_impresion(texto: str) -> bool:
    """¿Es el texto de una impresión de TIA con bloques 'Nombre [DBn]'?"""
    if not re.search(r"^\s*\S.*\[\s*DB\s*\d+\s*\]\s*$", texto, re.M | re.I):
        return False
    return any(_RE_CABECERA_IMPRESA.match(l) for l in texto.splitlines())


def partir_impresion(texto: str) -> List[Tuple[str, int, str]]:
    """
    Texto de la impresión → [(nombre simbólico, número de DB, tabla)], con la
    tabla ya limpia y tabulada (una fila por variable) para `parsear_tabla`.
    Solo los DB: los FC/FB/OB del documento se saltan.

    La sangría del nombre (cuánto está metido respecto a los de primer nivel)
    se convierte en tabuladores delante de la fila: es lo que dice qué filas
    son miembros de un `Struct` y dónde acaba.
    """
    bloques: List[list] = []        # [nombre, numero, cabecera, filas]; fila = [sangría, celdas…]
    actual: Optional[list] = None
    en_tabla = False
    nombre_partido = tipo_partido = False
    sangrias_seccion: List[int] = []
    for linea in texto.splitlines():
        if not linea.strip():
            continue
        m = _RE_TITULO_BLOQUE.match(linea)
        if m:
            actual, en_tabla = None, False
            if m.group(2).upper() == "DB":
                actual = [m.group(1).strip(), int(m.group(3)), "", []]
                bloques.append(actual)
            continue
        if actual is None:
            continue
        m = _RE_CABECERA_IMPRESA.match(linea)
        if m:
            if not en_tabla:
                con_offset = bool(re.match(r"\s*(Offset|Desplaz)", m.group(3), re.I))
                actual[2] = "Name\tData type\t" + ("Offset\tStart value" if con_offset else "Start value")
            en_tabla = True
            nombre_partido = tipo_partido = False
            continue
        if not en_tabla:
            continue
        sangria = len(linea) - len(linea.lstrip())
        celdas = [c for c in re.split(r"\s{2,}", linea.strip()) if c]
        filas = actual[3]
        es_fila = len(celdas) > 1 and (_tipo_tabla(celdas[1])["clase"] != "desconocido"
                                       or _tipo_incompleto(_RE_TIPO_CON_OFFSET.sub(r"\1", celdas[1])))
        if tipo_partido and filas and not es_fila:
            # El tipo de la fila anterior sigue aquí: "Array[0..9] of" + "Bool"
            # (con espacio) · "Date_And_Tim" + "e" (sin él). La línea puede traer
            # además el resto de otra celda partida ("e      539").
            previo, trozo = filas[-1][2], celdas[0]
            formas = [previo + " " + trozo, previo + trozo]
            if not previo.lower().startswith("array"):
                formas.reverse()
            for forma in formas:
                if _tipo_tabla(forma)["clase"] != "desconocido":
                    filas[-1][2], tipo_partido = forma, False
                    break
                if _tipo_incompleto(forma):
                    filas[-1][2] = forma
                    break
            continue
        if len(celdas) == 1:
            trozo = celdas[0]
            if nombre_partido and filas and _RE_TROZO_NOMBRE.match(trozo):
                filas[-1][1] += trozo                       # "METRAJE_LUBRICA‐" + "CION_TC_HMI"
                nombre_partido = False
            elif trozo.lower() in _SECCIONES_IMPRESAS:
                sangrias_seccion.append(sangria)
            continue    # sección (Static, Input…), resto de un comentario o del pie de página
        # "Array[0..10] of 318.0", "Date_And_Tim 0.0": el tipo sigue en la línea
        # de abajo y el offset se le ha quedado pegado (un solo espacio).
        partido = False
        if _tipo_tabla(celdas[1])["clase"] == "desconocido":
            m = _RE_TIPO_CON_OFFSET.match(celdas[1])
            if m and (_tipo_tabla(m.group(1))["clase"] != "desconocido" or _tipo_incompleto(m.group(1))):
                celdas[1:2] = [m.group(1), m.group(2)]
            partido = _tipo_tabla(celdas[1])["clase"] == "desconocido" and _tipo_incompleto(celdas[1])
            if not partido and _tipo_tabla(celdas[1])["clase"] == "desconocido":
                continue    # resto de la cabecera ("from  able HMI engi‐  sion"), propiedades…
        fila = [sangria] + list(celdas)
        nombre_partido = fila[1].endswith(("\u2010", "-"))
        if nombre_partido:
            fila[1] = fila[1][:-1]
        tipo_partido = partido
        filas.append(fila)

    # Sangría → nivel. El texto baila ±1 columna de una línea a otra, así que
    # las sangrías se agrupan en escalones (valores seguidos); el más bajo es
    # el primer nivel y la distancia al siguiente, el paso entre niveles. Con
    # un solo escalón el paso da igual: se toma el que separa una sección
    # ("Static") de sus variables.
    todas = [f[0] for b in bloques for f in b[3]]
    base, paso = 0, 4
    if todas:
        escalones: List[List[int]] = []
        for x in sorted(set(todas)):
            if escalones and x - escalones[-1][-1] <= 1:
                escalones[-1].append(x)
            else:
                escalones.append([x])
        centros = [max(e, key=todas.count) for e in escalones]
        base = centros[0]
        if len(centros) > 1:
            paso = centros[1] - centros[0]
        elif sangrias_seccion:
            paso = base - max(set(sangrias_seccion), key=sangrias_seccion.count)
        if paso < 2:
            paso = 4
    salida = []
    for nombre, numero, cab, filas in bloques:
        lineas = [cab or "Name\tData type"]
        for f in filas:
            nivel = 1 + max(0, int(round((f[0] - base) / paso)))
            lineas.append("\t" * nivel + "\t".join(f[1:]))
        salida.append((nombre, numero, "\n".join(lineas)))
    return salida


def parsear_fuentes(ficheros: List[Tuple[str, str]]) -> Tuple[List[BloqueCalculado], List[str]]:
    """
    `ficheros`: [(nombre_fichero, contenido)]. Devuelve (bloques, avisos).
    Primero se recogen TODOS los UDT/FB de todos los ficheros, y después se
    colocan los DB, para que el orden de subida no importe.
    """
    todos_bloques: List[dict] = []
    todos_udts: Dict[str, dict] = {}
    avisos: List[str] = []
    tablas: List[BloqueCalculado] = []
    for nombre_f, contenido in ficheros:
        if es_impresion(contenido):
            partes = partir_impresion(contenido)
            if not partes:
                avisos.append(f"{nombre_f}: es una impresión de TIA pero no trae ningún DB.")
            for nombre_db, numero, tabla in partes:
                bloque = parsear_tabla(nombre_db, tabla)
                bloque.numero = numero
                tablas.append(bloque)
            continue
        if es_tabla(contenido):
            tablas.append(parsear_tabla(nombre_f, contenido))
            continue
        try:
            bloques, udts = _extraer_bloques(contenido)
        except ErrorFuente as exc:
            avisos.append(f"{nombre_f}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001
            avisos.append(f"{nombre_f}: no se pudo leer ({type(exc).__name__}: {exc}).")
            continue
        todos_udts.update(udts)
        for b in bloques:
            b["fichero"] = nombre_f
        todos_bloques.extend(bloques)
    if not todos_bloques and not tablas:
        avisos.append("No se reconoció ningún DB. Copia las filas del editor del DB en "
                      "TIA (Ctrl+A, Ctrl+C) y pégalas, o sube la fuente .db.")
    return [_colocar_bloque(b, todos_udts) for b in todos_bloques] + tablas, avisos


def numero_en_nombre(nombre: str) -> Optional[int]:
    """'Data_block_1' -> 1, 'DB7_Recetas' -> 7, 'Datos' -> None."""
    n = numero_explicito(nombre)
    if n is not None:
        return n
    m = re.search(r"(\d+)\s*$", nombre)
    return int(m.group(1)) if m else None


def numero_explicito(nombre: str) -> Optional[int]:
    """
    Solo si el nombre DICE el número de DB: 'DB7', 'Bloque de datos_2 [DB11]',
    'DB_DATA [DB100]' -> 7, 11, 100. 'Bloque de datos_2' -> None (ese 2 no es
    el número del DB: en TIA el nombre y el número no tienen por qué coincidir).
    """
    m = re.search(r"\[\s*DB\s*(\d+)\s*\]", nombre, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:^|[^A-Za-z0-9])DB\s*_?(\d+)(?![A-Za-z0-9])", nombre, re.I)
    return int(m.group(1)) if m else None
