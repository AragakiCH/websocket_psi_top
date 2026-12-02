# -*- coding: utf-8 -*-
"""
generar_ejemplos.py
===================
Saca una respuesta REAL de cada endpoint nuevo de la v1.6.0 y la deja en
`docs/ejemplos/` para conectar la aplicación contra eso:

    python -m tests.generar_ejemplos

Levanta el backend entero (como en las pruebas) con:
  * dos PLC SIMULADOS (snap7) con las listas de tags reales de I1A y R1A;
  * una base de datos DuckDB que ejecuta el T-SQL de los repositorios, con
    tres días de lecturas simuladas de I1A y R1A (tests/datos_simulados.py).

Son respuestas del código real, pero los DATOS son simulados y la base no es
SQL Server: valen para ver la forma exacta de cada respuesta, no como medida
de la planta.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
SALIDA = RAIZ / "docs" / "ejemplos"
CLAVE = "clave-de-ejemplo"


def _guardar(nombre: str, peticion: str, respuesta) -> None:
    SALIDA.mkdir(parents=True, exist_ok=True)
    cuerpo = respuesta.json() if hasattr(respuesta, "json") else respuesta
    (SALIDA / f"{nombre}.json").write_text(
        json.dumps({"peticion": peticion, "status": getattr(respuesta, "status_code", 200), "respuesta": cuerpo},
                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"  {nombre}.json  ←  {peticion}")


def main() -> None:
    os.environ.update({"PLC_DATOS_DIR": tempfile.mkdtemp(), "PLC_API_KEY": CLAVE, "PLC_AUTOSTART_PLCS": "false",
                       "PLC_PLANTA_AUTOALTA": "false", "PLC_LOG_LEVEL": "ERROR"})
    sys.path.insert(0, str(RAIZ))
    from fastapi.testclient import TestClient

    from app.main import app
    from tests.bd_duck import BdDuck
    from tests.datos_simulados import dia_de_maquina
    from tests.plc_simulado import PlcSimulado

    ahora = datetime.now().replace(microsecond=0)
    hoy = ahora.replace(hour=0, minute=0, second=0)
    ayer, anteayer = hoy - timedelta(days=1), hoy - timedelta(days=2)
    bd = BdDuck()
    bd.cargar(sorted(
        dia_de_maquina("I1A", dia=anteayer, hasta=ahora - timedelta(seconds=90))
        + dia_de_maquina("R1A", dia=anteayer, hasta=ahora - timedelta(seconds=90), velocidad="vel_maquina",
                         con_produccion=False, huecos=(),
                         paradas=((timedelta(hours=7), timedelta(hours=7, minutes=40)),
                                  (timedelta(hours=15), timedelta(hours=15, minutes=10)))),
        key=lambda f: f[3]))
    turno = 1 if 6 <= ahora.hour < 14 else (2 if 14 <= ahora.hour < 22 else 3)
    iso = lambda d: d.isoformat(timespec="seconds")                                     # noqa: E731

    with TestClient(app) as c, PlcSimulado("I1A-PLC") as i1a, PlcSimulado("R1A-PLC") as r1a:
        c.headers.update({"X-API-Key": CLAVE})
        st = c.app.state
        st.repos.plc_vr.db = bd
        st.repos.historico.db = bd
        st.historizador._bd_lista_fn = lambda: True

        # ---- los dos PLC, en marcha ----
        i1a.turnos(activo=turno)
        for nombre, valor in (("ESTADO_MAQUINA", 1), ("PV_VEL_HSC2", 12.4), ("TAG_29", 9.9), ("PV_CONTADOR2", 48_210),
                              ("PRODUCCION_TURNO1", 3120), ("PRODUCCION_TURNO2", 5208), ("PRODUCCION_TURNO3", 5376),
                              ("TRABAJO_1", 260), ("TRABAJO_2", 435), ("TRABAJO_3", 450), ("PAUSA_1", 25),
                              ("PAUSA_2", 45), ("PAUSA_3", 30), ("HOROMETRO_ON", 18_432.5),
                              ("DB101.PORCENTAJE_ON", 91.2), ("DB102.PORCENTAJE_ON", 90.6), ("DB103.PORCENTAJE_ON", 93.8)):
            i1a.poner(nombre, valor)
        r1a.turnos(activo=turno)
        for nombre, valor in (("ESTADO_MAQUINA", 1), ("VELOCIDAD_1", 33.2), ("TOT_HORAS[0]", 4.4), ("TOT_HORAS[1]", 0.7),
                              ("TOT_HORAS[2]", 7.8), ("TOT_HORAS[3]", 0.2), ("TOT_HORAS[4]", 7.5), ("TOT_HORAS[5]", 0.5),
                              ("HOROMETRO_ON", 9_120.0), ("DB20.PORCENTAJE_ON", 86.3), ("DB21.PORCENTAJE_ON", 97.5),
                              ("DB22.PORCENTAJE_ON", 93.7)):
            r1a.poner(nombre, valor)
        for plc, sim in (("I1A-PLC", i1a), ("R1A-PLC", r1a)):
            assert c.put(f"/planta/plcs/{plc}", json={**sim.cuerpo, "host": sim.host}).status_code == 200
        assert all(x["ok"] for x in c.post("/planta/plcs/alta", json={"solo": ["I1A-PLC", "R1A-PLC"]}).json()["items"])
        limite = time.time() + 20
        while time.time() < limite:
            if all(c.get(f"/planta/estado/{m}").json()["maquina"]["estado"] == "EN MARCHA" for m in ("I1A", "R1A")):
                break
            time.sleep(0.3)
        time.sleep(12)                    # que la capa automática guarde unas cuantas muestras en vivo

        # Totales del mes: en el servicio los refresca una tarea cada 5 min; aquí, ahora.
        async def _totales():
            st.planta.fijar_totales_mes(await st.consultas.totales_mes())
        c.portal.call(_totales)

        print("Ejemplos en", SALIDA)
        d_ayer, h_ayer = iso(ayer), iso(hoy)
        t1 = (iso(ayer + timedelta(hours=6)), iso(ayer + timedelta(hours=14)))

        def get(nombre, ruta, **params):
            r = c.get(ruta, params=params)
            consulta = "&".join(f"{k}={x}" for k, v in params.items() for x in (v if isinstance(v, list) else [v]))
            _guardar(nombre, f"GET {ruta}" + (f"?{consulta}" if consulta else ""), r)
            return r

        # 1) Series
        get("historico_serie_promedio", "/historico/serie", maquina=["I1A", "I3A"], variable="vel_salida",
            desde=t1[0], hasta=t1[1], puntos=48)
        get("historico_serie_ultimo", "/historico/serie", maquina="R1A", variable="vel_maquina",
            desde=iso(ayer + timedelta(hours=7)), hasta=iso(ayer + timedelta(hours=8)), puntos=12, agregacion="ultimo")
        get("historico_serie_cambios", "/historico/serie", maquina="I1A", variable="estado_maquina",
            desde=iso(ayer + timedelta(hours=8)), hasta=iso(ayer + timedelta(hours=20)), agregacion="cambios")
        get("historico_serie_cambios_con_huecos", "/historico/serie", maquina="I1A", variable="estado_maquina",
            desde=d_ayer, hasta=iso(ayer + timedelta(hours=10)), agregacion="cambios", hueco_s=180)
        # 2) Resumen
        get("historico_resumen", "/historico/resumen", maquina=["I1A", "I3A", "R1A", "I2A"], desde=d_ayer, hasta=h_ayer)
        get("historico_produccion_diaria", "/historico/produccion-diaria", maquina=["I1A", "R1A"],
            desde=iso(anteayer), hasta=iso(ahora))
        get("historico_horas_turno", "/historico/horas-turno", maquina=["I1A", "R1A", "I2A"], desde=d_ayer, hasta=h_ayer)
        get("historico_paradas", "/historico/paradas", maquina=["I1A", "R1A"], desde=d_ayer, hasta=h_ayer)
        # 3) Historización automática, retención, almacenamiento
        _guardar("historico_automatico_put", 'PUT /historico/automatico  {"clases": {"velocidad": {"intervalo_s": 10}}, '
                 '"variables": {"horometro": {"intervalo_s": 300}}}',
                 c.put("/historico/automatico", json={"clases": {"velocidad": {"intervalo_s": 10}},
                                                      "variables": {"horometro": {"intervalo_s": 300}}}))
        _guardar("historico_retencion_put", 'PUT /historico/retencion  {"dias": 180, "tamano_max_mb": 7000}',
                 c.put("/historico/retencion", json={"dias": 180, "tamano_max_mb": 7000}))
        _guardar("historico_purgar", "POST /historico/purgar", c.post("/historico/purgar"))
        get("historico_almacenamiento", "/historico/almacenamiento")
        get("historico", "/historico")
        get("historico_automatico_tags", "/historico/automatico/tags")
        # 4) Cómo nombra el modelo cada tag
        get("planta_historizar", "/planta/historizar")
        # 5) Detalle de máquina
        get("planta_estado_I1A", "/planta/estado/I1A")
        get("planta_estado_R1A", "/planta/estado/R1A")
        # 6) Login
        class Usuarios:
            async def verificar(self, correo, contrasena):
                return {"id": 3, "nombre": "Ana Torres", "correo": correo, "rol": "supervisor",
                        "fecha_creacion": "2026-11-20T09:15:00", "ultimo_acceso": iso(ahora), "estado": True}
        st.repos.usuarios = Usuarios()
        r = c.post("/usuarios/verificar", json={"correo": "ana.torres@psi-tops.example", "contrasena": "••••••"})
        token = r.json()["token"]
        # En el ejemplo el token va acortado (el de verdad mide unos 250 caracteres).
        _guardar("usuarios_verificar", 'POST /usuarios/verificar  {"correo": "ana.torres@psi-tops.example", "contrasena": "…"}',
                 {**r.json(), "token": token[:44] + "…"})
        _guardar("usuarios_yo", "GET /usuarios/yo   (Authorization: Bearer <token>)",
                 c.get("/usuarios/yo", headers={"X-API-Key": "", "Authorization": f"Bearer {token}"}))
        for plc in ("172.16.50.12", "172.16.50.10"):
            c.delete(f"/plcs/{plc}")
        print("filas en la base simulada:", bd.contar(), "| consultas T-SQL ejecutadas:", len(bd.sql))


if __name__ == "__main__":
    main()
