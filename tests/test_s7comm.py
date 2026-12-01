# -*- coding: utf-8 -*-
"""Driver S7comm: parseo de la lista de tags, direcciones, endpoints y codificación."""
import pytest

from app.core.endpoint import EndpointPlc, host_de, plc_id_desde, puerto_de
from app.drivers.s7comm_driver import (
    TIPO_IEC,
    codificar,
    decodificar,
    endpoint_s7,
    familia_de,
    parsear_endpoint_s7,
    parsear_tags,
)


def test_parsear_tags_formatos():
    lista = parsear_tags(
        "temperatura;DB1;0;REAL\n"
        "marcha;DB1;4.0;BOOL\n"
        "# comentario\n"
        "texto;DB1;6;STRING[20]\n"
        "contador;DB1.DBD30;DINT\n"
        "nivel, DB 2, 10, INT\n")
    assert [t.nombre for t in lista] == ["temperatura", "marcha", "texto", "contador", "nivel"]
    assert lista[0].direccion == "DB1.DBD0"
    assert lista[1].direccion == "DB1.DBX4.0" and lista[1].bit == 0
    assert lista[2].tamano == 22
    assert lista[3].db == 1 and lista[3].offset == 30
    assert lista[4].db == 2 and lista[4].direccion == "DB2.DBW10"
    assert TIPO_IEC[lista[0].tipo] == "REAL"


@pytest.mark.parametrize("texto", [
    "sin_tipo;DB1;0",
    "raro;DB1;0;FLOAT",
    "cadena;DB1;0;STRING",          # sin longitud
    "entero;DB1;4.3;INT",           # bit en no-BOOL
    "dup;DB1;0;INT\ndup;DB1;2;INT",  # repetido
])
def test_parsear_tags_errores(texto):
    with pytest.raises(ValueError):
        parsear_tags(texto)


def test_endpoint_s7():
    assert endpoint_s7("192.168.0.20", 0, 1) == "s7://192.168.0.20:102/0/1"
    assert parsear_endpoint_s7("s7://192.168.0.20:102/0/2") == ("192.168.0.20", 0, 2)
    assert parsear_endpoint_s7("192.168.0.20") == ("192.168.0.20", 0, 1)
    assert host_de("opc.tcp://10.0.0.5:4840") == "10.0.0.5"
    assert puerto_de("opc.tcp://10.0.0.5:4841", 4840) == 4841
    assert puerto_de("10.0.0.5", 4840) == 4840


def test_familia():
    assert familia_de("CPU 1214C DC/DC/Rly") == "S7-1200"
    assert familia_de("CPU 1516-3 PN/DP") == "S7-1500"
    assert familia_de("CPU 315-2 PN/DP") == "S7-300"
    assert familia_de("") == "S7"


def test_plc_id_unico():
    usados = set()
    # El nombre (ApplicationName del servidor) NO es el id: por defecto, la IP.
    a = plc_id_desde(EndpointPlc(endpoint="x", host="192.168.0.10", port=4840, nombre="SIMATIC:PLC_1"), usados)
    b = plc_id_desde(EndpointPlc(endpoint="y", host="192.168.0.11", port=4840, plc_id="Linea 1"), usados)
    c = plc_id_desde(EndpointPlc(endpoint="z", host="192.168.0.12", port=4840, plc_id="Linea 1"), usados)
    assert a == "192.168.0.10" and b == "Linea_1" and c == "Linea_1_2"


def test_codificar_decodificar_roundtrip():
    lista = parsear_tags("r;DB1;0;REAL\nb;DB1;4.1;BOOL\nd;DB1;6;DINT\ns;DB1;10;STRING[8]\nl;DB1;20;LINT\nx;DB1;28;LREAL")
    buf = bytearray(40)
    for t, v in zip(lista, [12.5, True, -77, "hola", -5_000_000_000, 2.5]):
        datos = codificar(t, v, bytearray(buf[t.offset:t.offset + 1]))
        buf[t.offset:t.offset + len(datos)] = datos
    assert decodificar(buf, 0, lista[0]) == 12.5
    assert decodificar(buf, 0, lista[1]) is True
    assert decodificar(buf, 0, lista[2]) == -77
    assert decodificar(buf, 0, lista[3]) == "hola"
    assert decodificar(buf, 0, lista[4]) == -5_000_000_000
    assert decodificar(buf, 0, lista[5]) == 2.5
    # Compatible con el formato que produce snap7.util.
    from snap7 import util as u
    assert u.get_real(buf, 0) == 12.5 and u.get_string(buf, 10) == "hola" and u.get_dint(buf, 6) == -77
    # El BOOL respeta los bits vecinos: bit 1 puesto, bit 0 intacto.
    assert buf[4] == 0b00000010


def test_parsear_tags_areas_y_tipos_nuevos():
    from app.drivers.s7comm_driver import ALIAS_TIPO  # noqa: F401
    lista = parsear_tags(
        "vel_alim;%MD202;REAL\n"
        "marcha_m;M10.1;BOOL\n"
        "contador_m;M;20;DINT\n"
        "entrada;IW64;INT\n"
        "entrada_de;E0.0;BOOL\n"
        "salida;Q0.0;BOOL\n"
        "salida_a;%AW80;WORD\n"
        "estado;%DB6.DBW10;INT\n"
        "turno1_ini;DB5;8;TIME_OF_DAY\n"
        "turno1_fin;DB5;12;TOD\n"
        "fecha;DB5;16;DATE\n")
    por_nombre = {t.nombre: t for t in lista}
    assert (por_nombre["vel_alim"].area, por_nombre["vel_alim"].offset, por_nombre["vel_alim"].tipo) == ("M", 202, "REAL")
    assert por_nombre["vel_alim"].direccion == "MD202" and por_nombre["vel_alim"].bloque == "M"
    assert (por_nombre["marcha_m"].area, por_nombre["marcha_m"].offset, por_nombre["marcha_m"].bit) == ("M", 10, 1)
    assert por_nombre["marcha_m"].direccion == "M10.1"
    assert por_nombre["contador_m"].direccion == "MD20"
    assert por_nombre["entrada"].area == "I" and por_nombre["entrada"].direccion == "IW64"
    assert por_nombre["entrada_de"].area == "I" and por_nombre["entrada_de"].direccion == "I0.0"
    assert por_nombre["salida"].area == "Q" and por_nombre["salida_a"].area == "Q"
    assert por_nombre["salida_a"].direccion == "QW80"
    assert por_nombre["estado"].area == "DB" and por_nombre["estado"].db == 6 and por_nombre["estado"].offset == 10
    assert por_nombre["estado"].direccion == "DB6.DBW10"
    assert por_nombre["turno1_ini"].tipo == "TIME_OF_DAY" and por_nombre["turno1_ini"].tamano == 4
    assert por_nombre["turno1_fin"].tipo == "TIME_OF_DAY"            # alias TOD
    assert por_nombre["fecha"].tipo == "DATE" and por_nombre["fecha"].tamano == 2
    assert TIPO_IEC["TIME_OF_DAY"] == "TIME_OF_DAY"
    with pytest.raises(ValueError):
        parsear_tags("x;Z10;INT")          # área desconocida


def test_codec_time_of_day_y_date():
    from app.drivers.escritura import convertir, es_escribible
    from app.drivers.s7comm_driver import fecha_s7_a_texto, tod_a_texto
    lista = parsear_tags("ini;DB5;0;TIME_OF_DAY\nfecha;DB5;4;DATE")
    tod, fecha = lista
    buf = bytearray(8)
    buf[0:4] = codificar(tod, convertir("06:30", "TIME_OF_DAY"), bytearray())
    buf[4:6] = codificar(fecha, convertir("2026-11-20", "DATE"), bytearray())
    assert decodificar(buf, 0, tod) == "06:30:00"
    assert decodificar(buf, 0, fecha) == "2026-11-20"
    assert tod_a_texto(14 * 3600 * 1000 + 1500) == "14:00:01.500"
    assert fecha_s7_a_texto(0) == "1990-01-01"
    assert convertir("TOD#23:59:59.999", "TOD") == 86_399_999
    assert convertir(3_600_000, "TIME_OF_DAY") == 3_600_000
    assert es_escribible("TIME_OF_DAY") and es_escribible("DATE")
    with pytest.raises(ValueError):
        convertir("25:00", "TIME_OF_DAY")
    with pytest.raises(ValueError):
        convertir("1989-12-31", "DATE")


def test_endpoint_s7_con_puerto_y_tsap():
    from app.drivers.s7comm_driver import parsear_tsap, puerto_endpoint_s7
    assert endpoint_s7("10.0.0.5", 0, 2) == "s7://10.0.0.5:102/0/2"
    assert endpoint_s7("10.0.0.5", 0, 2, 1102) == "s7://10.0.0.5:1102/0/2"
    assert parsear_endpoint_s7("s7://10.0.0.5:1102/0/2") == ("10.0.0.5", 0, 2)
    assert puerto_endpoint_s7("s7://10.0.0.5:1102/0/2") == 1102
    assert puerto_endpoint_s7("s7://10.0.0.5/0/2") == 102 and puerto_endpoint_s7("10.0.0.5") == 102
    assert parsear_tsap("") == 0 and parsear_tsap(None) == 0
    assert parsear_tsap("0302") == 0x0302 and parsear_tsap("0x0100") == 0x0100 and parsear_tsap("03.02") == 0x0302
    assert parsear_tsap(0x0201) == 0x0201
    for malo in ("xyz", "12345", "-1"):
        with pytest.raises(ValueError):
            parsear_tsap(malo)


def test_mismo_nombre_en_dos_db_se_admite():
    # PORCENTAJE_ON existe en DB101, DB102 y DB103 del mismo PLC: se publican
    # como DB101.PORCENTAJE_ON… y no chocan. Dos veces en el mismo DB, sí.
    from app.drivers.s7comm_driver import parsear_tags
    tags = parsear_tags("PORCENTAJE_ON;DB101;88;REAL\nPORCENTAJE_ON;DB102;88;REAL\nTURNO;DB11;108;INT\nTURNO;%MW10;INT")
    assert [f"{t.bloque}.{t.nombre}" for t in tags] == ["DB101.PORCENTAJE_ON", "DB102.PORCENTAJE_ON",
                                                        "DB11.TURNO", "M.TURNO"]
    with pytest.raises(ValueError, match="repetido en DB101"):
        parsear_tags("PORCENTAJE_ON;DB101;88;REAL\nPORCENTAJE_ON;DB101;92;REAL")


def test_nombres_con_espacio_y_con_indices_de_matriz():
    # TIA admite espacios en el nombre ("HOROMETRO TOTAL") y los Array de dos
    # dimensiones llevan coma entre corchetes; la coma sigue valiendo como separador.
    from app.drivers.s7comm_driver import parsear_tags
    tags = parsear_tags("HOROMETRO TOTAL;DB100;40;REAL\nMATRIZ[1,2];DB8;2;INT\nMATRIZ[2,1], DB8, 16, INT\n"
                        "texto;DB1;6;STRING[20]\nvel alim;%MD202;REAL\nestado maq;%DB6.DBW10;INT")
    assert [(t.nombre, t.bloque, t.offset, t.tipo) for t in tags] == [
        ("HOROMETRO TOTAL", "DB100", 40, "REAL"), ("MATRIZ[1,2]", "DB8", 2, "INT"), ("MATRIZ[2,1]", "DB8", 16, "INT"),
        ("texto", "DB1", 6, "STRING"), ("vel alim", "M", 202, "REAL"), ("estado maq", "DB6", 10, "INT")]
    assert tags[1].linea() if hasattr(tags[1], "linea") else True


def test_un_db_que_no_se_deja_leer_no_tumba_a_los_demas():
    """
    Un S7-1200 con algunos DB aún en acceso optimizado: el PLC rechaza la
    lectura de ESOS DB. Los demás se leen, los rechazados quedan en `aviso`
    y se reintentan solos; si no se deja leer ninguno, el alta falla.
    """
    import asyncio
    import struct

    from snap7.error import S7ConnectionError, S7ProtocolError

    from app.config.settings import Settings
    from app.drivers import s7comm_driver as mod

    class Cli:
        def __init__(self):
            self.rechazados = {11, 23}
            self.caida = False
            self.pedidos = []

        def get_connected(self):
            return not self.caida

        def read_area(self, area, db, ini, tam):
            self.pedidos.append(db)
            if self.caida:
                raise S7ConnectionError("Not connected to PLC")
            if db in self.rechazados:
                raise S7ProtocolError("Read operation failed: Object does not exist (0x0a)")
            return bytearray(struct.pack(">h", 7) + bytes(tam))[:tam]

    async def prueba():
        ajustes = Settings().para_plc(endpoint="s7://10.0.0.9:102/0/1", transporte="s7comm", rack=0, slot=1,
                                      s7_tags="estado;DB100;0;INT\nprod;DB11;0;DINT\nmetros;DB23;0;INT")
        d = mod.S7CommDriver(ajustes)
        d._cli, d._connected = Cli(), True
        tags = await d.browse_tags()
        assert len(tags) == 3 and d.bloques_sin_lectura == ["DB11", "DB23"]
        assert "DB11, DB23" in d.aviso and "Acceso optimizado" in d.aviso
        leidos = await d._leer_todo(tags)
        assert leidos == {"DB100.DBW0": 7}                 # el DB bueno se lee…
        assert d._cli.pedidos[-1:] == [100]                # …y los malos ni se piden hasta el reintento
        # El compañero carga el DB11 corregido: al reintento se lee y sale del aviso.
        d._cli.rechazados = {23}
        d._bloques_malos = {k: (m, 0.0) for k, (m, _) in d._bloques_malos.items()}
        leidos = await d._leer_todo(tags)
        assert set(leidos) == {"DB100.DBW0", "DB11.DBD0"} and d.bloques_sin_lectura == ["DB23"]
        # La conexión caída sí es un error de todo el PLC.
        d._cli.caida = True
        with pytest.raises(S7ConnectionError):
            await d._leer_todo(tags)
        # Ningún DB legible en el alta -> mensaje con lo que hay que marcar en TIA.
        d._cli.caida, d._cli.rechazados = False, {100, 11, 23}
        with pytest.raises(RuntimeError, match="no se pueden leer los DB"):
            await d.browse_tags()

    asyncio.run(prueba())
