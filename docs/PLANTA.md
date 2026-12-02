# Modelo de planta: máquinas, widgets y estado (`/planta`)

El backend organiza por **PLC → tag**. La aplicación PSI TOPS se organiza por
**línea → máquina → widget → campo**, con reglas que no están en el PLC: un
PLC alimenta cuatro pantallas, un campo elige entre tres tags según el turno,
otro se divide entre 60, el estado combina el valor del PLC con la salud de la
conexión. El **modelo de planta** es esa capa. Se configura una vez
(`datos/planta.json`, generado desde el Excel de equivalencias) y la web
consume `GET /planta/estado` o el mensaje WebSocket `planta`, que ya traen todo
resuelto y **en el orden de la planta**.

```
Excel de equivalencias ──importar──► datos/planta.json ──┐
                                                          ├──► GET /planta/estado  (REST, ordenado)
PLCs (OPC UA / S7comm) ──snapshot──► PlcManager ──────────┤
                                                          ├──► WS  {"type":"planta", …} cada 1 s
                                                          ├──► POST /planta/historizar  → tags del historizador
                                                          └──► POST /planta/sincronizar-bd → Maquinas / Variables_maquina
```

## 1. De dónde sale el modelo

`docs/planta/Equivalencias_TIA_PSI_TOPS_Final.xlsx` (hojas `Resumen`, `Vista de
Planta` y una por máquina) se convierte con:

```bash
python tools/importar_planta.py docs/planta/Equivalencias_TIA_PSI_TOPS_Final.xlsx          # → datos/planta.json
python tools/importar_planta.py <xlsx> app/config/planta_psi_tops.json                      # regenerar el inicial
```

o en caliente: `POST /planta/importar-excel` (multipart `fichero`). El backend
carga `app/config/planta_psi_tops.json` (ya importado: **25 máquinas, 12 PLC,
6 líneas, 1 288 campos, 296 variables**) la primera vez que no existe
`datos/planta.json` (`PLC_PLANTA_INICIAL`; vacío = arrancar sin planta).

Lo que el importador deduce de cada fila del Excel:

| Columna «Asignación en PSI TOPS» | Campo del modelo |
|---|---|
| Asignar tag (una fuente) | `tipo: tag` |
| Asignar tag, varias filas del mismo elemento con fuentes T1/T2/T3 | `tipo: turno` (se muestra la del turno activo; `por_turno` trae las tres) |
| Asignar tag, `_INI` + `_FIN` | `tipo: rango_horario` ("06:00 – 14:00") |
| Estado de máquina (+ Comprobación interna) | `tipo: estado` → EN MARCHA / DETENIDA / SIN COMUNICACIÓN / SIN ORIGEN |
| Turno actual (TURNO1/2/3_ACT) | `tipo: turno_indicador` ("T2") |
| Calcular en PSI | `tipo: calculado` con `calculo` (ver §4) |
| Comprobación interna / Interfaz / No necesario | `interno` / `interfaz` / `no_necesario` (se conservan, sin valor) |

Y las reglas de conversión del propio Excel: `Bloque de datos_2`.TRABAJO_n /
PAUSA_n / *_TOTAL en minutos → `factor 1/60`; TOT_HORAS[0,2,4] = horas ON de
T1/T2/T3 y [1,3,5] horas OFF; TIME_OF_DAY → `formato hh:mm`; unidad `%` →
porcentaje. Las máquinas cuyo PLC es el de otra (I3A/I3B/I4A ← I1A-PLC, R3B ←
R3A-PLC) llevan `maquina_fuente`, y las nueve sin PLC quedan como
configuración con estado SIN ORIGEN.

## 2. El modelo (`datos/planta.json`)

```jsonc
{
  "nombre": "PSI TOPS",
  "parametros": {
    "antiguedad_max_s": 15,        // dato más viejo → SIN COMUNICACIÓN
    "estado_marcha_valor": 1,      // valor de ESTADO_MAQUINA que es EN MARCHA (polaridad por confirmar)
    "turno_planta_plc": "I1A-PLC", // cuyos TURNOn_ACT valen como turno de planta (respaldo)
    "intervalo_ws_ms": 1000,       // mensaje `planta` por WebSocket; 0 = no
    "ws_detalle": "resumen"        // resumen (sin `grupos`) | completo
  },
  "plcs": [{"nombre": "I1A-PLC", "modelo": "S7-1200", "protocolo": "S7 / PROFINET", "host": "172.16.50.12",
            "plc_id": "172.16.50.12", "transporte": "s7comm", "rack": 0, "slot": 1,
            "dbs": {"DB_DATA": 5, "Bloque de datos_1": 1},          // DB simbólico → número (ver §3)
            "s7_tags": "TAG_29;%MD202;REAL\n# ESTADO_MAQUINA;DB_DATA.ESTADO_MAQUINA;<offset pendiente>;INT…"}],
  "lineas": [{"codigo": "1", "nombre": "Línea 1", "orden": 1}],
  "maquinas": [{
    "codigo": "I1A", "nombre": "Integrado 1A", "familia": "Integrados", "linea": "1", "orden": 4,
    "plc": "I1A-PLC", "maquina_fuente": "",
    "variables": [{"codigo": "vel_salida", "tag": "\"Bloque de datos_1\".PV_VEL_HSC2", "unidad": "m/min", "grupos": ["D07","D13","D18"]}, "…"],
    "grupos": [{"codigo": "D10", "nombre": "Producción del turno activo", "orden": 9, "campos": [
      {"codigo": "recuadro_4_produccion_del_turno_activo", "tipo": "turno", "rol": "produccion_turno",
       "variable": "produccion_turno", "unidad": "m",
       "fuentes": [{"plc": "I1A-PLC", "tag": "\"Bloque de datos_2\".PRODUCCION_TURNO1", "turno": 1}, "… T2, T3"]},
      {"codigo": "recuadro_4_subtexto_horas_en_marcha", "tipo": "turno", "rol": "horas_marcha_turno",
       "unidad": "h", "factor": 0.016667, "conversion": "min→h (÷60)", "fuentes": ["TRABAJO_1/2/3"]}]}]
  }],
  "vista_planta": {"indicadores": ["fecha_hora", "turno_actual", "contador_en_marcha", "…"],
                   "tarjetas": {"R1A": ["estado", "vel_maquina", "horometro"]}}
}
```

Todo es editable con `PUT /planta` (valida códigos únicos, PLC existentes y
tipos) o campo a campo con `PUT /planta/plcs/{nombre}`.

## 3. Cómo se enlaza con los PLC reales

* **PLC lógico → PLC del backend**: por `plc_id`, y si no por `host` (IP). Como
  el `plc_id` por defecto del backend es la IP, basta dar de alta
  `172.16.50.12` para que `I1A-PLC` quede enlazado. `GET /planta/resumen` dice
  qué PLC están dados de alta y conectados; `POST /planta/plcs/alta` los da de
  alta en bloque con el `s7_tags` de cada PLC lógico (los que no tengan lista
  con offsets se informan y se saltan).
* **Tag del Excel → tag del backend** (`fuente.resuelto` lo cuenta): exacto →
  normalizado (sin comillas, espacios ni mayúsculas) → **DB simbólico →
  número** con `plcs[].dbs` (`DB_DATA.ESTADO_MAQUINA` ⇒ `DB5.ESTADO_MAQUINA`)
  → sufijo único → último tramo único (`ESTADO_MAQUINA`). Si hay dos tags con
  el mismo nombre en DB distintos (PORCENTAJE_ON en DB_TOT_TURNO1/2/3) hace
  falta `dbs`, o `tag_backend` explícito en la fuente.
* **S7-1200 por S7comm**: los nombres de la lista `s7_tags` deben ser el último
  tramo del tag (`ESTADO_MAQUINA;DB5;10;INT`) y los DB no optimizados; el
  importador deja en `s7_tags` las líneas con dirección conocida y, comentadas,
  las pendientes de offset. Con OPC UA los nombres coinciden directamente.
* Los dos S7-300 por PROFIBUS no tienen `host`. Con un **gateway PROFIBUS DP ↔
  EtherNet/IP** se enlazan con `transporte: "ethernetip"`, `enip_tags` y `enip`
  en `PUT /planta/plcs/R3A-PLC` (ver `docs/ETHERNETIP.md`, §6). Con una pasarela
  S7 (NETLink…), con `host` y `slot` = dirección del bus (ver `docs/S7COMM.md`).

### Los 12 PLC de PSI TOPS, ya enlazados

Las listas de tags y los mapas `dbs` de todos los PLC lógicos salen de los
PDF que imprime TIA con sus DB (`tools/plcs_tia.py generar`) y están en
`docs/planta/<PLC>_planta.json` (ver `docs/planta/README.md`). El modelo
inicial ya los trae.

**No hay que dar de alta nada.** Al arrancar, el backend da de alta por su
cuenta los PLC del modelo que tienen IP y lista de tags (los diez S7-1200) y
aparecen en `GET /plcs`. No hace falta que estén en la red: cada uno queda
en `estado_conexion: "reconectando"`, con el motivo en `ultimo_error`, y
vuelve a intentarlo solo (cada 2 s al principio, luego cada 30 s) hasta que
el PLC responde; entonces conecta y empieza a publicar. Quedan guardados en
`datos/plcs.json`, así que sobreviven a reinicios y a reconstruir la imagen.

* Los PLC sin `host` (los S7-300 por PROFIBUS) no se dan de alta hasta que
  se les ponga: `PUT /planta/plcs/R3A-PLC {"host": "…"}` y
  `POST /planta/plcs/alta`.
* Un PLC quitado con `DELETE /plcs/{id}` vuelve en el siguiente arranque
  (el modelo dice que existe). Para que no vuelva:
  `PUT /planta/plcs/<PLC> {"autoalta": false}`. Para desactivar todo el
  mecanismo: `PLC_PLANTA_AUTOALTA=false`.
* Una instalación que ya tenía su `datos/planta.json` de una versión anterior
  (con los tags «pendientes de offset») se completa sola al arrancar con las
  listas del modelo inicial; lo que se hubiera configurado a mano no se toca.
* Para cambiar las listas de un backend en marcha (p. ej. tras regenerarlas
  desde nuevos PDF): `python tools/plcs_tia.py cargar --url http://SERVIDOR:8000 --api-key CLAVE --alta`
  (hace `PUT /planta/plcs/<PLC>` con cada fichero y actualiza la lista de los
  PLC ya dados de alta).

Con `dbs`, `DB_DATA.ESTADO_MAQUINA` del modelo casa con el `DB100.ESTADO_MAQUINA`
que publica el driver, y `DB_TOT_TURNO2.PORCENTAJE_ON` con `DB102.PORCENTAJE_ON`.
Requisito en TIA para los S7-1200: los DB con acceso estándar (no optimizado)
y PUT/GET permitido; si no, el PLC queda dado de alta pero sin poder leer, y
su estado dice qué DB no se deja leer.

El id de un PLC lógico en el backend es su `plc_id`; si no se indica, su IP.
Si el `host` es una dirección completa (`s7://10.0.0.5:1102/0/2`: puerto
propio, pasarela), el id es el nombre del PLC lógico (`R3A-PLC`).

## 4. Lo que calcula `GET /planta/estado`

```jsonc
{"type": "planta", "timestamp": "…",
 "turno_planta": {"activo": 2, "flags": {"T1": false, "T2": true, "T3": false}, "fuente": "I1A-PLC"},
 "contadores": {"maquinas": 25, "con_origen": 16, "en_marcha": 4, "detenidas": 0, "sin_comunicacion": 12, "sin_origen": 9},
 "indicadores": [{"codigo": "produccion_turno_planta", "valor": 800, "texto": "800 m", "cobertura": "4/8"}, "…"],
 "lineas": [{"codigo": "1", "nombre": "Línea 1", "cabecera": {"texto": "3 rompedoras · 2 integrados", "produccion_turno": {"valor": 200, "cobertura": "1/2"}},
   "maquinas": [{
     "codigo": "I1A", "nombre": "Integrado 1A", "familia": "Integrados", "orden": 4, "plc": "I1A-PLC", "plc_id": "172.16.50.12",
     "estado": "EN MARCHA", "estado_desde": "2026-11-20T06:12:03-05:00", "motivo": "",
     "turno_activo": 2, "turno": {"origen": "maquina", "flags": {"T1": false, "T2": true, "T3": false}},
     "comunicacion": {"conectado": true, "valida": true, "sin_actividad_s": 0.4, "motivo": ""},
     "resumen": {"velocidad_principal": {"valor": 12.5, "texto": "12.5 m/min"}, "produccion_turno": {"valor": 200}},
     "tarjeta": ["…campos de la vista de planta…"],
     "grupos": [{"codigo": "D10", "nombre": "Producción del turno activo", "campos": [
        {"codigo": "recuadro_4_produccion_del_turno_activo", "tipo": "turno", "valor": 200, "texto": "200 m", "turno": 2,
         "por_turno": {"T1": 100, "T2": 200, "T3": 300}, "calidad": "ok",
         "fuentes": {"T2": {"tag": "\"Bloque de datos_2\".PRODUCCION_TURNO2", "resuelto": "db_simbolico"}}}]}]}]}]}
```

| Qué | Regla |
|---|---|
| **Comunicación válida** | PLC dado de alta, conectado y con actividad (dato, ciclo de lectura S7comm o `check_alive`) hace ≤ `antiguedad_max_s`. `sin_actividad_s` también sale en `GET /health`. |
| **Estado de máquina** | SIN ORIGEN si la máquina no tiene PLC; SIN COMUNICACIÓN si la comunicación no es válida o el tag no se resuelve (prioridad sobre el valor); si no, EN MARCHA cuando `ESTADO_MAQUINA == estado_marcha_valor` (por máquina con `estado_marcha_valor`, por defecto el de `parametros`; **polaridad por confirmar**), DETENIDA en otro caso. `estado_desde` se recuerda en `datos/planta_estado.json`. |
| **Turno activo** | `TURNO1/2/3_ACT` del PLC de la máquina (`origen: maquina`); si no los tiene (R3A, R6A…), el de `turno_planta_plc` (`origen: planta`). Varios a la vez → el primero y `ambiguo: true`. |
| **Campo `turno`** | `valor` = fuente del turno activo; `por_turno` siempre con T1/T2/T3; sin turno → `calidad: sin_turno`. |
| **Conversión y texto** | `valor × factor`, `decimales` por unidad (m/min 1, h 2, % 1, m 0), `texto` listo para pintar ("1.50 h", "91.5 %", "06:00"). |
| **`calidad`** | `ok`, `sin_comunicacion`, `sin_tag` (el PLC no publica ese nombre, o es ambiguo), `sin_origen`, `sin_dato`, `sin_turno`, `no_necesario`, `interfaz`, `interno`, `calculado`, `pendiente`. |
| **Cálculos implementados** | `fecha_hora`, `contador_en_marcha/detenidas/sin_comunicacion`, `produccion_turno_planta` (suma de Integrados con dato, con `cobertura n/m`), `horas_planta`, `cabecera_linea`, `inicio_estado`, `relacion_salida_alimentacion`, `promedio_turno` y `resumen_actual_max_min` (en memoria desde el inicio del turno o del servicio), `horas_turno_detalle`. |
| **Totales del mes** | `totales_mes` (horas y metros): los calcula el histórico cada 5 min y aquí se enseñan (sección 7). Sin base de datos o sin lecturas: `calidad: sin_dato` con su motivo. |

## 5. Endpoints

| Método | Ruta | Para qué |
|---|---|---|
| GET | `/planta` | el modelo entero (≈1 MB) |
| PUT | `/planta` | reemplazarlo (validado) |
| GET | `/planta/resumen` | cifras y enlace PLC lógico ↔ backend |
| GET | `/planta/estado` · `/planta/estado/{maquina}` | estado vivo ordenado |
| GET | `/planta/maquinas` | lista corta con estado y resumen por máquina |
| GET | `/planta/plcs` · PUT `/planta/plcs/{nombre}` | PLC lógicos: `host`, `plc_id`, `rack`, `slot`, `transporte`, `s7_tags`, `dbs` |
| POST | `/planta/plcs/alta` | dar de alta en el backend los PLC del modelo (`{"solo": ["I1A-PLC"]}` opcional) |
| POST | `/planta/importar-excel` | subir el Excel (`?aplicar=false` para solo revisar; `conservar_plcs` mantiene host/dbs/s7_tags) |
| GET | `/planta/historizar` | **solo lectura**: con qué `maquina` / `variable` / `unidad` guarda el modelo cada tag (y su `clase`). No toca el historizador |
| POST | `/planta/historizar` | pone esa lista en el historizador **manual**: `maquina` = código, `variable` = canónica, una sola vez por tag compartido |
| POST | `/planta/sincronizar-bd` | tablas `Maquinas` y `Variables_maquina` (upsert; lo retirado se marca, no se borra) |

Todo lo que modifica exige `X-API-Key`. El mensaje WebSocket `planta` se
emite cada `parametros.intervalo_ws_ms` solo si hay clientes conectados. Por
defecto va en modo `resumen` (`parametros.ws_detalle`): máquinas con estado,
turno, tarjeta de planta y `resumen` por rol, **sin `grupos`** (≈60 KB con 25
máquinas); la pantalla de detalle de una máquina pide
`GET /planta/estado/{maquina}` (≈25 KB) al abrirse y luego se actualiza con
los cambios de tag del propio WebSocket, o con `ws_detalle: "completo"`
(≈600 KB por segundo, solo para pruebas). `GET /planta/estado?detalle=false`
devuelve lo mismo que el mensaje.

## 6. Orden en la base de datos

`Plc_VR.maquina` guarda el **código** (`I1A`) y `Plc_VR.variable` el nombre
canónico (`produccion_t2`, `horas_marcha_t1`, `vel_salida`…), igual que el
modelo; `VR_maquina.tag_plc` conserva el tag real y `registro` el `plc_id`.
Las tablas `Maquinas` (línea, familia, **orden**, PLC de origen,
`maquina_fuente`) y `Variables_maquina` (variable, nombre, widgets, unidad,
tag, factor) permiten ordenar y rotular cualquier consulta o Excel como la
planta, sin tocar `Plc_VR`. Una lectura compartida (I1A-PLC) se guarda **una
vez**, bajo `I1A`; I3A/I3B/I4A la encuentran por `maquina_fuente`.

---

## 7. Novedades de la v1.6.0

Nada de lo que ya devolvía `GET /planta/estado` cambia de nombre ni de forma.
Se **añade**:

### Inicio y fin del turno activo

En cada máquina, `turno` trae ahora `inicio` y `fin` como **fecha-hora local sin
zona** (para el rango «Turno» de las gráficas), el horario completo y de dónde
sale:

```
GET /planta/estado/I1A   →  maquina.turno
```
```json
{
 "turno_activo": 1,
 "turno": {
  "activo": 1,
  "flags": {"T1": true, "T2": false, "T3": false},
  "ambiguo": false,
  "origen": "maquina",
  "inicio": "2026-12-02T06:00:00",
  "fin": "2026-12-02T14:00:00",
  "horario": {
   "T1": {"inicio": "06:00", "fin": "14:00"},
   "T2": {"inicio": "14:00", "fin": "22:00"},
   "T3": {"inicio": "22:00", "fin": "06:00"}
  },
  "horario_origen": "plc"
 }
}
```

* El horario se lee de `TURNOn_INI` / `TURNOn_FIN` del PLC de la máquina
  (`horario_origen: "plc"`) y **se recuerda** en `datos/planta_estado.json`: con
  el PLC caído sigue habiendo horario. Si esa máquina no lo tiene se usa el del
  PLC de planta (`"planta"`) y, si no, `parametros.turnos`
  (`{"1": ["06:00", "14:00"], "2": ["14:00", "22:00"], "3": ["22:00", "06:00"]}`).
* Un turno de noche cruza la medianoche: a las 02:00, `inicio` es las 22:00 de
  ayer.
* Sin turno activo o sin horario conocido, `inicio` y `fin` son `null`.

### Cálculos del detalle que salían «pendiente»

| Campo | `calculo` | Qué devuelve |
|---|---|---|
| Rompedoras · «Texto de estado «En marcha desde hh:mm»» | `texto_estado` | `texto`: `En marcha desde 12:50` / `Detenida desde …`; `valor`: la fecha de inicio del estado |
| Rompedoras · «Pie del gráfico · Máx. ventana» | `max_ventana` | máximo de la velocidad desde el inicio del turno (o del servicio) |
| Rompedoras · «Pie del gráfico · Mín. en marcha» | `min_en_marcha` | mínimo de la velocidad **mientras estuvo EN MARCHA** en esa ventana |
| Rompedoras · «Turno total · TRABAJO / PAUSA» | `suma_turnos` | suma de `horas_marcha_t1..3` / `horas_detenida_t1..3`; el desglose va en `detalle` |
| Rompedoras · «Totales acumulados (mes) · trabajo (h)» | `totales_mes` | horas en marcha del mes en curso |
| Integrados · «Totales del mes · Horas EN MARCHA / DETENIDA» | `totales_mes` | `valor: {"en_marcha", "detenida"}` |
| Integrados · «Totales del mes · Metros producidos» | `totales_mes` | metros del mes |

En los modelos ya guardados esos campos de las rompedoras tienen `calculo` vacío:
el backend lo **deduce del nombre**, así que no hay que tocar `planta.json`.

* Máx. / mín. de la ventana salen de la memoria del backend (una muestra por
  segundo desde que empezó el turno o arrancó el servicio). Para otra ventana,
  `GET /historico/resumen` (`velocidad.max`, `velocidad.min_en_marcha`).
* Los totales del mes salen del histórico (`estado_maquina` y los contadores de
  producción, con sus reinicios). Se recalculan cada 5 minutos; `detalle.desde`
  y `detalle.hasta` dicen qué periodo cubren.

Ejemplo real — campos calculados de una rompedora (`GET /planta/estado/R1A`):

```json
[
 {
  "nombre": "Texto de estado «En marcha desde hh:mm»",
  "calculo": "texto_estado",
  "valor": "2026-12-02T12:56:48-05:00",
  "texto": "En marcha desde 12:56",
  "unidad": "",
  "calidad": "ok"
 },
 {
  "nombre": "RECUADRO 1 · VELOCIDAD DE MÁQUINA · Promedio del turno",
  "calculo": "promedio_turno",
  "valor": 33.2,
  "texto": "33.20 m/min",
  "unidad": "m/min",
  "calidad": "ok",
  "detalle": {"muestras": 13, "promedio": 33.2, "minimo": 33.2, "maximo": 33.2, "desde": "2026-12-02T12:56:48-05:00", "turno": 1}
 },
 {
  "nombre": "Pie del gráfico · Máx. ventana",
  "calculo": "max_ventana",
  "valor": 33.2,
  "texto": "33.2 m/min",
  "unidad": "m/min",
  "calidad": "ok",
  "detalle": {"desde": "2026-12-02T12:56:48-05:00", "muestras": 13, "turno": 1}
 },
 {
  "nombre": "Pie del gráfico · Mín. en marcha",
  "calculo": "min_en_marcha",
  "valor": 33.2,
  "texto": "33.2 m/min",
  "unidad": "m/min",
  "calidad": "ok",
  "detalle": {"desde": "2026-12-02T12:56:48-05:00", "muestras": 13, "turno": 1}
 },
 {
  "nombre": "Turnos de hoy · Turno total · TRABAJO",
  "calculo": "suma_turnos",
  "valor": 19.7,
  "texto": "19.70 h",
  "unidad": "h",
  "calidad": "ok",
  "detalle": {"T1": 4.4, "T2": 7.8, "T3": 7.5}
 },
 {
  "nombre": "Turnos de hoy · Turno total · PAUSA",
  "calculo": "suma_turnos",
  "valor": 1.4,
  "texto": "1.40 h",
  "unidad": "h",
  "calidad": "ok",
  "detalle": {"T1": 0.7, "T2": 0.2, "T3": 0.5}
 },
 {
  "nombre": "Turnos de hoy · «Totales acumulados (mes)» · trabajo (h)",
  "calculo": "totales_mes",
  "valor": 35.45,
  "texto": "35.45 h",
  "unidad": "h",
  "calidad": "ok",
  "detalle": {"desde": "2026-12-01T00:00:00", "hasta": "2026-12-02T12:57:00", "detenida": 1.5}
 }
]
```

Y los de un integrado (`GET /planta/estado/I1A`):

```json
[
 {
  "nombre": "Hora de inicio del estado (\"En marcha desde hh:mm\")",
  "calculo": "inicio_estado",
  "valor": "2026-12-02T12:56:48-05:00",
  "texto": "12:56",
  "unidad": "",
  "calidad": "ok"
 },
 {
  "nombre": "RECUADRO 1 · Subtexto: promedio del turno",
  "calculo": "promedio_turno",
  "valor": 12.4,
  "texto": "12.40 m/min",
  "unidad": "m/min",
  "calidad": "ok",
  "detalle": {"muestras": 13, "promedio": 12.4, "minimo": 12.4, "maximo": 12.4, "desde": "2026-12-02T12:56:48-05:00", "turno": 1}
 },
 {
  "nombre": "RECUADRO 2 · Subtexto: relación salida/alimentación",
  "calculo": "relacion_salida_alimentacion",
  "valor": 1.253,
  "texto": "1.253",
  "unidad": "",
  "calidad": "ok"
 },
 {
  "nombre": "Gráfico de velocidad · Resumen: actual / máximo / mínimo",
  "calculo": "resumen_actual_max_min",
  "valor": {"actual": 12.4, "maximo": 12.4, "minimo": 12.4},
  "texto": "12.4 / 12.4 / 12.4",
  "unidad": "m/min",
  "calidad": "ok"
 },
 {
  "nombre": "Totales del mes · Horas EN MARCHA / DETENIDA",
  "calculo": "totales_mes",
  "valor": {"en_marcha": 34.45, "detenida": 1.5},
  "texto": "34.45 h / 1.5 h",
  "unidad": "h",
  "calidad": "ok",
  "detalle": {"desde": "2026-12-01T00:00:00", "hasta": "2026-12-02T12:57:00"}
 },
 {
  "nombre": "Totales del mes · Metros producidos",
  "calculo": "totales_mes",
  "valor": 24732.0,
  "texto": "24 732 m",
  "unidad": "m",
  "calidad": "ok",
  "detalle": {"desde": "2026-12-01T00:00:00", "hasta": "2026-12-02T12:57:00"}
 }
]
```

### `GET /planta/historizar` — cómo nombra el modelo cada tag (solo lectura)

La misma lista que devuelve el `POST`, **sin modificar nada**. `configurados` es
cuántos tags hay ahora en la lista manual del historizador; `clase` es con qué
cadencia la guarda sola la capa automática (`null` = no es un número, no se
guarda):

```
GET /planta/historizar
```
```json
{
 "configurados": 0,
 "generados": 200,
 "tags": [
  {
   "plc_id": "172.16.50.10",
   "tag": "DB23.ESTADO_MAQUINA",
   "maquina": "R1A",
   "variable": "estado_maquina",
   "unidad": "",
   "activo": true,
   "clase": "estado"
  },
  {
   "plc_id": "172.16.50.10",
   "tag": "DB100.VELOCIDAD_1",
   "maquina": "R1A",
   "variable": "vel_maquina",
   "unidad": "m/min",
   "activo": true,
   "clase": "velocidad"
  },
  {
   "plc_id": "172.16.50.10",
   "tag": "DB107.TOT_HORAS[0]",
   "maquina": "R1A",
   "variable": "horas_marcha_t1",
   "unidad": "h",
   "activo": true,
   "clase": "contador"
  },
  …
 ]
}
```

### Historización automática

Las variables del modelo se guardan solas, sin `POST /planta/historizar` ni
`POST /historico/iniciar`. Ver `HISTORICO.md`, secciones 6 a 8.
