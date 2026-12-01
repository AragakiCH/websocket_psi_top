# -*- coding: utf-8 -*-
"""Cálculo de offsets a partir de las fuentes de TIA Portal (drivers/s7_fuentes.py)."""
import re
from pathlib import Path

import pytest

from app.drivers.s7_fuentes import es_impresion, numero_en_nombre, numero_explicito, parsear_fuentes

FUENTE_DB = '''
DATA_BLOCK "Data_block_1"
{ S7_Optimized_Access := 'FALSE' }
VERSION : 0.1
NON_RETAIN
   STRUCT
      marcha : Bool;
      paro : Bool;
      temperatura : Real := 20.0;
      contador : DInt;
      nombre : String[10];
      entradas : Array[1..10] of Bool;
      motor : Struct
         velocidad : Real;
         activo : Bool;
      END_STRUCT;
      medida : "UDT_Analog";
   END_STRUCT;
BEGIN
END_DATA_BLOCK
'''

FUENTE_UDT = '''
TYPE "UDT_Analog"
VERSION : 0.1
   STRUCT
      valor : Real;
      alarma : Bool;
   END_STRUCT;
END_TYPE
'''


def test_offsets_db_estandar():
    bloques, avisos = parsear_fuentes([("Data_block_1.db", FUENTE_DB), ("UDT_Analog.udt", FUENTE_UDT)])
    assert not avisos
    assert len(bloques) == 1
    b = bloques[0]
    assert b.nombre == "Data_block_1" and not b.optimizado
    por_nombre = {t.nombre: t for t in b.tags}

    # Dos BOOL consecutivos comparten el byte 0.
    assert (por_nombre["marcha"].offset, por_nombre["marcha"].bit) == (0, 0)
    assert (por_nombre["paro"].offset, por_nombre["paro"].bit) == (0, 1)
    # Un Real empieza en byte par: el 2.
    assert por_nombre["temperatura"].offset == 2 and por_nombre["temperatura"].tipo == "REAL"
    assert por_nombre["contador"].offset == 6
    # STRING[10] en byte par, ocupa 12.
    assert por_nombre["nombre"].offset == 10 and por_nombre["nombre"].longitud == 10
    # Array of Bool empieza en byte par (22) y empaqueta bits.
    assert (por_nombre["entradas[1]"].offset, por_nombre["entradas[1]"].bit) == (22, 0)
    assert (por_nombre["entradas[9]"].offset, por_nombre["entradas[9]"].bit) == (23, 0)
    # Struct anidado alineado a par tras el array (24).
    assert por_nombre["motor.velocidad"].offset == 24
    assert (por_nombre["motor.activo"].offset, por_nombre["motor.activo"].bit) == (28, 0)
    # UDT resuelto desde el otro fichero, en byte par (30).
    assert por_nombre["medida.valor"].offset == 30
    assert (por_nombre["medida.alarma"].offset, por_nombre["medida.alarma"].bit) == (34, 0)
    assert b.tamano == 36
    assert por_nombre["marcha"].linea(1) == "marcha;DB1;0.0;BOOL"
    assert por_nombre["nombre"].linea(1) == "nombre;DB1;10;STRING[10]"


def test_db_optimizado_queda_marcado():
    fuente = FUENTE_DB.replace("'FALSE'", "'TRUE'")
    bloques, _ = parsear_fuentes([("x.db", fuente), ("u.udt", FUENTE_UDT)])
    assert bloques[0].optimizado
    assert any("optimizado" in a.lower() for a in bloques[0].avisos)


def test_udt_ausente_avisa():
    bloques, _ = parsear_fuentes([("x.db", FUENTE_DB)])
    assert any("UDT_Analog" in a for a in bloques[0].avisos)


def test_tabla_pegada_del_editor():
    tabla = ("Name\tData type\tOffset\tStart value\n"
             "Static\n"
             "marcha\tBool\t0.0\tfalse\n"
             "temperatura\tReal\t2.0\t0.0\n"
             "contador\tDInt\t6.0\t0\n")
    bloques, _ = parsear_fuentes([("DB7", tabla)])
    b = bloques[0]
    assert b.clase == "pegado"
    por_nombre = {t.nombre: t for t in b.tags}
    assert por_nombre["temperatura"].offset == 2
    assert por_nombre["contador"].offset == 6


# Tal cual lo pega TIA de un DB con acceso optimizado: sin columna Offset,
# y detrás del tipo viene el Start value (0, 20, 50, 1.15…), no una dirección.
TABLA_OPTIMIZADA = (
    "Static\t\t\t\t\t\t\t\t\n"
    "\tVELOCIDAD_POSIZ\tInt\t0\tTrue\tTrue\tTrue\tTrue\tFalse\t\n"
    "\tBAJA_VELOCIDAD\tInt\t0\tTrue\tTrue\tTrue\tTrue\tFalse\t\n"
    "\tPRIMERA_VELOCIDAD\tInt\t20\tTrue\tTrue\tTrue\tTrue\tFalse\t\n"
    "\tSP_VELOCIDAD_2\tInt\t0\tFalse\tTrue\tTrue\tTrue\tFalse\t\n"
    "\tSP_VELOCIDAD\tInt\t50\tTrue\tTrue\tTrue\tTrue\tFalse\t\n"
    "\tPV_VEL_HSC2\tReal\t0.0\tFalse\tTrue\tTrue\tTrue\tFalse\t\n"
    "\tSP_VEL_COR\tReal\t1.15\tFalse\tTrue\tTrue\tTrue\tFalse\t\n"
    "\tSP_CONTADOR2\tDInt\t0\tTrue\tTrue\tTrue\tTrue\tFalse\t\n"
    "\tPREAVISO_HMI\tInt\t0\tTrue\tTrue\tTrue\tTrue\tFalse\t\n")


def test_tabla_pegada_de_db_optimizado_no_confunde_start_value_con_offset():
    b = parsear_fuentes([("Bloque de datos_1 [DB1]", TABLA_OPTIMIZADA)])[0][0]
    offsets = [(t.nombre, t.offset) for t in b.tags]
    assert offsets == [("VELOCIDAD_POSIZ", 0), ("BAJA_VELOCIDAD", 2), ("PRIMERA_VELOCIDAD", 4),
                       ("SP_VELOCIDAD_2", 6), ("SP_VELOCIDAD", 8), ("PV_VEL_HSC2", 10),
                       ("SP_VEL_COR", 14), ("SP_CONTADOR2", 18), ("PREAVISO_HMI", 22)]
    assert b.tamano == 24
    assert any("ACCESO OPTIMIZADO" in a for a in b.avisos)


def test_tabla_pegada_sin_tabuladores_ni_cabecera_tampoco_se_confunde():
    # Pasó por un sitio que cambió los tabuladores por espacios: solo queda
    # la prueba de coherencia (0, 0, 20… no pueden ser offsets).
    texto = TABLA_OPTIMIZADA.replace("\t", "    ")
    b = parsear_fuentes([("DB1", texto)])[0][0]
    assert [t.offset for t in b.tags][:5] == [0, 2, 4, 6, 8]


def test_tabla_pegada_estandar_con_columnas_de_tia_respeta_el_offset():
    tabla = ("Static\t\t\t\t\t\t\t\t\t\n"
             "\tmarcha\tBool\t0.0\tfalse\tFalse\tTrue\tTrue\tTrue\tFalse\t\n"
             "\tparo\tBool\t0.1\tfalse\tFalse\tTrue\tTrue\tTrue\tFalse\t\n"
             "\tconsigna\tInt\t2.0\t50\tFalse\tTrue\tTrue\tTrue\tFalse\t\n"
             "\thueco\tReal\t8.0\t0.0\tFalse\tTrue\tTrue\tTrue\tFalse\t\n")
    b = parsear_fuentes([("DB7", tabla)])[0][0]
    por_nombre = {t.nombre: (t.offset, t.bit) for t in b.tags}
    assert por_nombre == {"marcha": (0, 0), "paro": (0, 1), "consigna": (2, 0), "hueco": (8, 0)}
    assert not any("OPTIMIZADO" in a for a in b.avisos)


def test_tabla_pegada_optimizada_solo_de_bool():
    tabla = ("Static\t\t\t\t\t\t\t\t\n"
             "\tmarcha\tBool\tfalse\tFalse\tTrue\tTrue\tTrue\tFalse\t\n"
             "\tparo\tBool\ttrue\tFalse\tTrue\tTrue\tTrue\tFalse\t\n")
    b = parsear_fuentes([("DB9", tabla)])[0][0]
    assert [(t.offset, t.bit) for t in b.tags] == [(0, 0), (0, 1)]
    assert any("OPTIMIZADO" in a for a in b.avisos)


def test_numero_explicito():
    assert numero_explicito("Bloque de datos_2 [DB11]") == 11
    assert numero_explicito("DB_DATA2 [DB106]") == 106
    assert numero_explicito("DB1") == 1
    assert numero_explicito("Bloque de datos_2") is None      # ese 2 no es el número del DB
    assert numero_explicito("DB_DATA2") is None


def test_numero_en_nombre():
    assert numero_en_nombre("Data_block_1") == 1
    assert numero_en_nombre("DB7_Recetas") == 7
    assert numero_en_nombre("Datos") is None


# ---------------------------------------------------------------------- #
# Impresión de TIA (PDF pasado a texto) con varios DB
# ---------------------------------------------------------------------- #
IMPRESION = """
  Totally Integrated
  Automation Portal

Bloque de datos_3 [DB23]
Bloque de datos_3 Properties
General
Name            Bloque de datos_3          Number            23            Type           DB            Language       DB
Numbering       Automatic

Name                                Data type     Start value     Retain    Accessible Writ‐ Visible in Setpoint   Supervi‐    Comment
                                                                            from       able HMI engi‐              sion
                                                                            HMI/OPC from neering
   Static
       METRAJE_LUBRICACION_TC       Int           0               True      True       True True       False
       METRAJE_LUBRICA‐             Int           0               True      True       True True       False
       CION_TC_HMI
       STOP_ASPIRACION_HMI          Time          T#0ms           True      True       True True       False
       MANUAL_SEMI_AUTO             Int           0               False     True       True True       False
  Totally Integrated
  Automation Portal

SECUENCIA [FC1]
SECUENCIA Properties
Name            Data type     Default value
   Input
       ARRANQUE     Bool      false

DB_DATA [DB100]
DB_DATA Properties
General
Name           DB_DATA            Number            100            Type           DB           Language        DB
Numbering      Manual
Name                     Data type        Start value               Retain    Accessible Writ‐ Visible in Setpoint   Supervi‐    Comment
   Static
       TURNO1_INI        Time_Of_Day      TOD#00:00:00              True      True       True True       False
       FEC_HOR_PLC       DTL              DTL#1970-01-01-00:00:00   True      True       True True       False
         YEAR            UInt             1970                      True      True       True True       False
         MONTH           USInt            1                         True      True       True True       False
         DAY             USInt            1                         True      True       True True       False
         WEEKDAY         USInt            5                         True      True       True True       False
         HOUR            USInt            0                         True      True       True True       False
         MINUTE          USInt            0                         True      True       True True       False
         SECOND          USInt            0                         True      True       True True       False
         NANOSECOND      UDInt            0                         True      True       True True       False
       TURNO1            Bool             false                     True      True       True True       False
       ESTADO_MAQUINA    Int              0                         False     True       True True       False                   ESTADO DE ENCENDIDO O
                                                                                                                                 DE MAQUINA
       FP                Array[0..9] of                             False     True       True True       False
                         Bool
         FP[0]           Bool             false                     False     True       True True       False
         FP[1]           Bool             false                     False     True       True True       False
 Totally Integrated
 Automation Portal
Name                  Data type   Start value   Retain   Accessible Writ‐ Visible in   Setpoint   Supervi‐   Comment
                                                         from       able HMI engi‐                sion
       FP[2]          Bool        false         False    True       True True          False
       FP[9]          Bool        false         False    True       True True          False
       CONTADOR       DInt        0             True     True       True True          False
"""


def test_impresion_de_tia_con_varios_db():
    assert es_impresion(IMPRESION)
    bloques, avisos = parsear_fuentes([("dbs.pdf", IMPRESION)])
    assert not avisos
    # Solo los DB (el FC del documento se salta), cada uno con su número.
    assert [(b.nombre, b.numero) for b in bloques] == [("Bloque de datos_3", 23), ("DB_DATA", 100)]
    db23 = {t.nombre: t.linea(23) for t in bloques[0].tags}
    # El nombre partido en dos líneas se recompone.
    assert list(db23) == ["METRAJE_LUBRICACION_TC", "METRAJE_LUBRICACION_TC_HMI", "STOP_ASPIRACION_HMI",
                          "MANUAL_SEMI_AUTO"]
    assert db23["STOP_ASPIRACION_HMI"] == "STOP_ASPIRACION_HMI;DB23;4;TIME"
    assert db23["MANUAL_SEMI_AUTO"] == "MANUAL_SEMI_AUTO;DB23;8;INT"

    db100 = [t.linea(100) for t in bloques[1].tags]
    assert db100[0] == "TURNO1_INI;DB100;0;TIME_OF_DAY"
    # El DTL se publica desplegado (12 bytes) y sus filas hijas no se duplican.
    assert db100[1:9] == ["FEC_HOR_PLC.YEAR;DB100;4;UINT", "FEC_HOR_PLC.MONTH;DB100;6;USINT",
                          "FEC_HOR_PLC.DAY;DB100;7;USINT", "FEC_HOR_PLC.WEEKDAY;DB100;8;USINT",
                          "FEC_HOR_PLC.HOUR;DB100;9;USINT", "FEC_HOR_PLC.MINUTE;DB100;10;USINT",
                          "FEC_HOR_PLC.SECOND;DB100;11;USINT", "FEC_HOR_PLC.NANOSECOND;DB100;12;UDINT"]
    assert db100[9:11] == ["TURNO1;DB100;16.0;BOOL", "ESTADO_MAQUINA;DB100;18;INT"]
    # Array con el tipo partido en dos líneas, desplegado y cortado por un salto de página:
    # 10 bits desde un byte par, y lo siguiente vuelve a byte par.
    assert db100[11] == "FP[0];DB100;20.0;BOOL" and db100[20] == "FP[9];DB100;21.1;BOOL"
    assert db100[21] == "CONTADOR;DB100;22;DINT" and len(db100) == 22
    assert bloques[1].tamano == 26
    assert all(any("OPTIMIZADO" in a for a in b.avisos) for b in bloques)


PDF_I1A = Path(__file__).resolve().parent.parent / "docs" / "planta" / "I1A-PLC_DBs_TIA.pdf"


def test_pdf_real_de_tia_del_i1a():
    """El PDF que imprimió TIA con los 13 DB del I1A-PLC (CPU 1214C)."""
    pypdf = pytest.importorskip("pypdf")
    if not PDF_I1A.exists():
        pytest.skip("sin el PDF de ejemplo")
    texto = "\n".join(p.extract_text(extraction_mode="layout") or "" for p in pypdf.PdfReader(str(PDF_I1A)).pages)
    bloques, avisos = parsear_fuentes([(PDF_I1A.name, texto)])
    assert not avisos
    assert {b.nombre: (b.numero, b.tamano, len(b.tags)) for b in bloques} == {
        "Bloque de datos_1": (1, 58, 23), "Bloque de datos_2": (11, 136, 35), "Bloque de datos_3": (23, 36, 11),
        "DB_DATA": (100, 76, 59), "DB_DATA2": (106, 12, 3), "DB_DATA3": (110, 26, 22),
        "DB_TOT_TURNO1": (101, 92, 74), "DB_TOT_TURNO2": (102, 92, 74), "DB_TOT_TURNO3": (103, 92, 74),
        "FECHA_HORA_ACTUAL": (24, 12, 8), "FECHA_HORA_NUEVA": (25, 12, 8), "SUMAS": (105, 48, 12),
        "TOT_HORAS": (107, 34, 9)}
    lineas = {t.linea(b.numero) for b in bloques for t in b.tags}
    assert {"ESTADO_MAQUINA;DB100;44;INT", "PORCENTAJE_ON;DB101;88;REAL", "PORCENTAJE_ON;DB103;88;REAL",
            "HOROMETRO_ON;DB107;24;REAL", "PRODUCCION_TURNO1;DB11;0;DINT", "TURNO1_ACT;DB100;42.3;BOOL"} <= lineas


# Un S7-300 (DB de acceso estándar): la impresión trae la columna Offset con
# las direcciones reales, Struct anidados, un Array de dos dimensiones y tipos
# partidos en dos líneas de las formas más raras.
IMPRESION_300 = """
DB100 [DB100]
DB100 Properties
General
Name            DB100                Number            100          Type              DB                        Language       DB

Name                     Data type       Offset    Start value            Retain    Accessi‐   Writ‐ Visible in Setpoint Supervi‐   Comment
                                                                                    ble from   able HMI engi‐            sion
   Static
       Static_0          Struct          0.0                              True      True       True True      False
          Static_0       Real            0.0       0.0                    True      True       True True      False
          Static_7       Bool            4.0       TRUE                   True      True       True True      False
          Static_8       Bool            4.1       FALSE                  True      True       True True      False
       Static_1          Struct          6.0                              True      True       True True      False
          Static_0       Real            6.0       160.0                  True      True       True True      False
 Totally Integrated
 Automation Portal

Name                  Data type   Offset   Start value   Retain   Accessi‐   Writ‐ Visible in Setpoint Supervi‐   Comment
          Static_7    Bool        10.0     TRUE          True     True       True True      False
       Static_2       Int         12.0     0             True     True       True True      False
       Static_3       Date_And_Tim 14.0    DT#2023-06-19-18:29:56. True      True       True True      False
                      e                    539
       Static_4       Array[0..2] of 22.0                True     True       True True      False
                      Byte
          Static_4[0] Byte        22.0     16#00         True     True       True True      False
          Static_4[1] Byte        23.0     16#00         True     True       True True      False
          Static_4[2] Byte        24.0     16#00         True     True       True True      False
       Static_5       Array[1..2,        26.0            True     True       True True      False
                      1..2] of Int
          Static_5[1,1]  Int      26.0     0             True     True       True True      False
          Static_5[1,2]  Int      28.0     0             True     True       True True      False
          Static_5[2,1]  Int      30.0     0             True     True       True True      False
          Static_5[2,2]  Int      32.0     0             True     True       True True      False
       HOROMETRO TOTAL   Real     34.0     0.0           True     True       True True      False
"""


def test_impresion_s7_300_con_offsets_struct_y_tipos_partidos():
    from app.drivers.s7comm_driver import parsear_tags
    bloques, avisos = parsear_fuentes([("r3a.pdf", IMPRESION_300)])
    assert not avisos and len(bloques) == 1
    b = bloques[0]
    lineas = [t.linea(b.numero) for t in b.tags]
    assert lineas == [
        # Cada Struct se cierra donde acaba su sangría, aunque lo corte un salto de página.
        "Static_0.Static_0;DB100;0;REAL", "Static_0.Static_7;DB100;4.0;BOOL", "Static_0.Static_8;DB100;4.1;BOOL",
        "Static_1.Static_0;DB100;6;REAL", "Static_1.Static_7;DB100;10.0;BOOL",
        "Static_2;DB100;12;INT",
        # (Static_3 es un Date_And_Time: 8 bytes que no se publican)
        "Static_4[0];DB100;22;BYTE", "Static_4[1];DB100;23;BYTE", "Static_4[2];DB100;24;BYTE",
        "Static_5[1,1];DB100;26;INT", "Static_5[1,2];DB100;28;INT",
        "Static_5[2,1];DB100;30;INT", "Static_5[2,2];DB100;32;INT",
        "HOROMETRO TOTAL;DB100;34;REAL"]
    assert b.tamano == 38
    assert not any("OPTIMIZADO" in a or "miembros suyos" in a for a in b.avisos)
    assert any("DATE_AND_TIME" in a for a in b.avisos)
    # La lista entera es válida para el driver (nombres con espacio y con coma entre corchetes).
    tags = parsear_tags("\n".join(lineas))
    assert tags[-1].nombre == "HOROMETRO TOTAL" and tags[9].nombre == "Static_5[1,1]"

    # Los offsets que calcula el motor coinciden con los que imprime TIA: se
    # quita la columna Offset y tiene que salir exactamente lo mismo.
    sin = "\n".join(re.sub(r"(?<=\S)\s+\d+\.\d(?=\s|$)", "    ", l, count=1) if "Offset" not in l else l.replace("Offset", "      ")
                    for l in IMPRESION_300.splitlines())
    calculado = parsear_fuentes([("r3a.pdf", sin)])[0][0]
    assert [t.linea(100) for t in calculado.tags] == lineas and calculado.tamano == 38


def test_tabla_pegada_con_niveles_cierra_el_struct():
    # Al copiar del editor, TIA deja una celda vacía más por cada nivel de anidamiento.
    tabla = ("Static\t\t\t\n"
             "\tcabecera\tStruct\t\tFalse\n"
             "\t\tid\tInt\t0\tFalse\n"
             "\t\tok\tBool\tfalse\tFalse\n"
             "\ttotal\tDInt\t0\tFalse\n")
    b = parsear_fuentes([("DB3", tabla)])[0][0]
    assert [t.linea(3) for t in b.tags] == ["cabecera.id;DB3;0;INT", "cabecera.ok;DB3;2.0;BOOL", "total;DB3;4;DINT"]
    assert not any("miembros suyos" in a for a in b.avisos)
