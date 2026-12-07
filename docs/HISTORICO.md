# Historizador, grabaciones, Excel e intervalos por variable

## 1. Historizador: del WebSocket a `Plc_VR`

El historizador es un **observador** del mismo flujo que alimenta el
WebSocket: no abre otra sesión con el PLC. Por cada mensaje de valor de un
tag que esté en su lista, prepara una fila de `Plc_VR` (+ una de
`VR_maquina`) y la encola; un escritor las inserta en lotes (cada `lote_s`
segundos o al juntar `lote_max`) en una transacción.

### Puesta en marcha (3 llamadas)

```bash
# 1) Conexión a la base (una vez; queda guardada)
curl -X POST http://NAS:8000/db/conexion -H "X-API-Key: K" -H "Content-Type: application/json" \
     -d '{"host":"psi_top_pg","port":5432,"database":"psi_top","usuario":"psi_top","password":"…"}'

# 2) Qué tags guardar y con qué nombre (consulta GET /historico/candidatos para elegir)
curl -X PUT http://NAS:8000/historico/tags -H "X-API-Key: K" -H "Content-Type: application/json" -d '{"tags":[
  {"plc_id":"192.168.0.1","tag":"DB_Datos.temperatura","maquina":"Linea 1","variable":"temperatura","unidad":"°C"},
  {"plc_id":"192.168.0.1","tag":"DB_Datos.presion","maquina":"Linea 1","variable":"presion","unidad":"bar"}]}'

# 3) Empezar. Usuario y turno son OPCIONALES: sin ellos las lecturas se guardan
#    con id_usuario e id_turnos NULL (útil mientras no se usen usuarios).
curl -X POST http://NAS:8000/historico/iniciar -H "X-API-Key: K" -H "Content-Type: application/json" -d '{}'

#    Con usuario y turno (si el usuario no tiene turno abierto, se abre "Mañana"):
curl -X POST http://NAS:8000/historico/iniciar -H "X-API-Key: K" -H "Content-Type: application/json" \
     -d '{"id_usuario":1,"turno":"Mañana"}'
```

Comprobar: `GET /historico` (contadores `encoladas`, `insertadas`, `cola`,
`ultimo_error`) y `GET /plc-vr/ultimos`.

**Con el modelo de planta** (`docs/PLANTA.md`) el paso 2 es una sola llamada:
`POST /planta/historizar` genera la lista con `maquina` = código de máquina
(`I1A`), `variable` = nombre canónico (`vel_salida`, `produccion_t2`,
`horas_marcha_t1`…) y la unidad, **una sola vez por tag** aunque varias
pantallas compartan PLC (I3A/I3B/I4A leen de I1A-PLC: se guarda bajo `I1A`).
`POST /planta/sincronizar-bd` deja en `Maquinas` / `Variables_maquina` el
orden y los rótulos para consultar y exportar como en la planta.

### Endpoints

| Método | Ruta | Para qué |
|---|---|---|
| GET | `/historico` | estado, configuración, lista de tags y contadores; y además `automatico`, `retencion` y `almacenamiento` (secciones 6 y 7) |
| GET | `/historico/candidatos?plc=` | tags de los PLCs con sugerencia de `maquina`/`variable` y si ya se guardan |
| PUT | `/historico/tags` | **reemplaza** la lista: `{"tags":[{plc_id, tag, maquina?, variable?, unidad?, activo?}]}` |
| POST | `/historico/tags` | añade o modifica sin tocar los demás |
| DELETE | `/historico/tags/{plc_id}/{tag}` | quita uno |
| PUT | `/historico/config` | `{"modo": "cambios"|"muestreo", "intervalo_ms", "lote_max", "lote_s"}` |
| POST | `/historico/iniciar` | `{"id_usuario"?, "id_turnos"?, "turno"?, "modo"?, "intervalo_ms"?}` — todo opcional. Con `id_usuario` o `turno` y sin `id_turnos`: usa el turno abierto o abre uno (sin usuario si no se dio) |
| POST | `/historico/detener` | `{"cerrar_turno": false}` |

### Modos

* **`cambios`** (defecto): una fila cada vez que el PLC notifica un cambio
  de valor. Si el mismo valor llega repetido (la reconciliación del
  handler puede hacerlo) no se guarda dos veces (contador `repetidas`).
  Es lo más fiel y lo más compacto para variables que cambian poco.
* **`muestreo`**: una fila por tag cada `intervalo_ms`, cambie o no. Tabla
  regular, ideal para gráficos y Excel; ocupa más. Arranca con los últimos
  valores conocidos, así que un tag que no cambie también se guarda.

El periodo con el que el PLC **entrega** cada variable se controla aparte
(sección 4): en modo `cambios` eso marca directamente cuántas filas se
escriben por variable.

### Qué pasa si…

| Situación | Comportamiento |
|---|---|
| La BD se cae | Las filas se acumulan en memoria (hasta 50 000); al volver se vuelcan en orden. Si se supera el tope se descartan las más antiguas (`descartadas`) |
| El backend se reinicia | La configuración (tags, usuario, turno, modo, `activo`) está en `datos/historizador.json`: sigue grabando solo. Lo que estuviera en cola se intenta volcar al apagar |
| El PLC se desconecta | No llegan mensajes; no se inventan filas. En `muestreo` se sigue repitiendo el último valor conocido (es lo que ve la pantalla) |
| Un tag no es numérico (texto) | No se guarda (`Plc_VR.valor` es FLOAT); se cuenta en `no_numericas` |
| Se cierra el turno desde `/turnos/{id}/cerrar` | Las lecturas siguen entrando con ese `id_turnos` (es solo una FK). Para cambiar de turno: `POST /historico/iniciar` con el nuevo |

### Tamaño

Cada lectura ≈ 100 bytes en `Plc_VR` + 80 en `VR_maquina`. A 1 fila/s por
variable: ~5,7 GB/año por variable en modo muestreo a 1 s. Con SQL Server Express (10
GB por base) hay que elegir periodos razonables. Desde la v1.6.0 el backend
informa de cuántas filas hay y cuánto ocupan, y purga solo lo más antiguo
(sección 7); para borrar un rango a mano sigue estando
`DELETE /plc-vr?hasta=…`.

---

## 2. Grabaciones en vivo → Excel

Para un ensayo o un arranque: eliges tags, grabas, paras, y te llevas un
`.xlsx`. No pasa por la base de datos.

```bash
curl -X POST http://NAS:8000/export/grabaciones -H "X-API-Key: K" -H "Content-Type: application/json" -d '{
  "nombre": "arranque_linea1", "intervalo_ms": 500, "modo": "muestreo",
  "tags": [{"plc_id":"192.168.0.1","tag":"DB_Datos.temperatura","maquina":"Linea 1","unidad":"°C"},
           {"plc_id":"192.168.0.1","tag":"DB_Datos.presion","unidad":"bar"}]}'
# → {"id": "a1b2c3d4e5", "estado": "grabando", ...}

curl -X POST http://NAS:8000/export/grabaciones/a1b2c3d4e5/detener -H "X-API-Key: K"
# → {"estado": "detenida", "muestras": 240, "fichero": "grabacion_20261102_153000_arranque_linea1.xlsx"}
```

| Método | Ruta | Para qué |
|---|---|---|
| GET | `/export/grabaciones` | en curso, detenidas y archivadas (ficheros de antes de un reinicio) |
| POST | `/export/grabaciones` | empezar: `nombre`, `tags`, `intervalo_ms`, `modo` (`muestreo`/`cambios`), `max_muestras` |
| GET | `/export/grabaciones/{id}` | estado y nº de muestras |
| POST | `/export/grabaciones/{id}/detener` | parar y generar el .xlsx en la carpeta de exportaciones |
| GET | `/export/grabaciones/{id}/excel?guardar_en=` | descargar (si sigue grabando, instantánea de lo que lleva) |
| DELETE | `/export/grabaciones/{id}` | borrar grabación y fichero |
| GET | `/export/ficheros` · `/export/ficheros/{nombre}` | los .xlsx de la carpeta de exportaciones |

Máximo 5 grabaciones a la vez; tope de 200 000 muestras por grabación
(configurable). La carpeta de exportaciones es `PLC_EXPORT_DIR` o
`<datos>/exportaciones` (en el contenedor del NAS, `/data/exportaciones`).

---

## 3. Excel del histórico (desde la base de datos)

Se puede exportar **todo de golpe** o **elegir exactamente qué variables**.
Primero, el catálogo para montar el selector:

```
GET /export/variables            → máquinas y variables guardadas, con unidad, nº de lecturas y fechas
GET /export/variables?maquina=Linea%201
```

Y el Excel, de tres formas (combinables):

| Qué quiero | Cómo |
|---|---|
| **Todo** el rango, todas las máquinas y variables | `GET /export/excel?desde=…&hasta=…` (sin más filtros) |
| Algunas **variables de una máquina** | `GET /export/excel?maquina=Linea%201&variable=temperatura&variable=presion` (`variable` se repite) o `POST` con `"maquina": "Linea 1", "variables": ["temperatura", "presion"]` |
| Una variable de **todas** las máquinas | `GET /export/excel?variable=temperatura` |
| Varias máquinas enteras | `GET /export/excel?maquina=Linea%201&maquina=Linea%202` o `POST` con `"maquinas": [...]` |
| **Pares concretos** mezclando máquinas (comparativas) | `GET /export/excel?serie=Linea%201|temperatura&serie=Linea%202|temperatura` o `POST` con `"series": [{"maquina": "Linea 1", "variable": "temperatura"}, {"maquina": "Linea 2", "variable": "temperatura"}]` |

```
GET  /export/excel?maquina=Linea%201&variable=temperatura&desde=2026-11-02T06:00:00&hasta=2026-11-02T14:00:00
POST /export/excel   {"titulo":"Línea 1 · mañana","maquina":"Linea 1","variables":["temperatura","presion"],
                      "desde":"…","hasta":"…","guardar_en":"/data/exportaciones","nombre_fichero":"linea1_manana"}
POST /export/excel   {"titulo":"Comparativa","series":[{"maquina":"Linea 1","variable":"temperatura"},
                                                        {"maquina":"Linea 2","variable":"temperatura"}]}
```

Cada variable elegida es una columna en la hoja *Datos* y una serie en
*Tendencia*; la hoja *Información* indica la selección. Si dos selecciones
se solapan, las filas no se repiten.

Responde el `.xlsx` como **descarga** (`Content-Disposition: attachment`):
desde el navegador, el usuario elige dónde guardarlo (según su
configuración de descargas). `guardar_en` escribe **además** una copia en
esa carpeta del servidor (p. ej. un share del NAS montado en el contenedor)
y devuelve la ruta en la cabecera `X-Guardado-En`. Tope: 500 000 filas por
exportación (acota el rango).

Desde una página web:
```js
// Descarga directa (el navegador pregunta dónde guardar si así está configurado)
window.location = `/export/excel?maquina=${encodeURIComponent(maquina)}&desde=${desde}&hasta=${hasta}`;

// O con fetch (permite cabeceras) + showSaveFilePicker donde esté disponible
const r = await fetch("/export/excel", {method: "POST", headers: {"Content-Type": "application/json", "X-API-Key": K},
                                        body: JSON.stringify({maquina, variables, desde, hasta})});
const blob = await r.blob();
const nombre = /filename="([^"]+)"/.exec(r.headers.get("content-disposition"))?.[1] ?? "historico.xlsx";
if (window.showSaveFilePicker) {
  const h = await showSaveFilePicker({suggestedName: nombre, types: [{description: "Excel", accept: {[blob.type]: [".xlsx"]}}]});
  const w = await h.createWritable(); await w.write(blob); await w.close();
} else {
  const a = Object.assign(document.createElement("a"), {href: URL.createObjectURL(blob), download: nombre}); a.click();
}
```

### Qué trae el libro

| Hoja | Contenido |
|---|---|
| **Información** | título, origen, nº de lecturas y variables, rango, duración, filtros, quién exportó; tabla de variables (máquina, variable, unidad, tag PLC, tipo, PLC) |
| **Datos** | tabla pivotada: una fila por instante, una columna por `máquina · variable (unidad)`; cabecera fija, filtro, filas alternas |
| **Registros** | todas las lecturas en formato largo (fecha, máquina, variable, valor, unidad, estado, tag, tipo, PLC, turno, usuario, id) con autofiltro |
| **Estadísticas** | por variable: nº, mínimo, máximo, media, desviación, primera y última |
| **Tendencia** | gráfico de líneas de las variables de *Datos* (hasta 10 series) |

---

## 4. Periodo de muestreo por variable

Por defecto todas las variables de un PLC se muestrean a
`PLC_SAMPLING_INTERVAL_MS` (OPC UA, 1000 ms) o `PLC_S7_POLL_INTERVAL_MS`
(S7comm, 250 ms). Se puede fijar **por variable**:

```bash
curl -X PUT http://NAS:8000/plcs/192.168.0.1/intervalos -H "X-API-Key: K" -H "Content-Type: application/json" \
     -d '{"intervalos": {"DB_Datos.temperatura": 1000, "DB_Datos.presion": 4000, "*": 2000}}'
```

* Clave = `full_name` del tag (como en `GET /tags`); `"*"` = valor por
  defecto de ese PLC. `null` devuelve un tag al valor por defecto.
  `"reemplazar": true` descarta lo anterior.
* Se aplica **en caliente**, sin reconectar: en OPC UA se recrea la
  subscription con un MonitoredItem por tag y el `sampling_interval` de su
  grupo; en S7comm el polling se reorganiza por grupos y cada grupo lee
  cuando le toca (una lectura por DB).
* Se persiste en `datos/intervalos.json` y se reaplica en cada reconexión.
* `GET /plcs/{id}/intervalos` → `intervalos` (configurado), `aplicados`
  (lo que usa el driver ahora para cada tag) y `por_defecto_ms`.
  `GET /health` muestra `intervalos_personalizados` por PLC.
* Mínimos reales: S7-1500 OPC UA 100 ms; S7-1200 OPC UA 1000 ms; S7comm
  50 ms (en la práctica ≥ 100). El backend admite desde 50 ms.
* Un servidor OPC UA que ignore el `sampling_interval` (el simulador de
  asyncua lo hace; un S7 real no) no engaña al backend: un regulador por
  variable retiene las notificaciones que llegan antes de tiempo y entrega
  la última al vencer el periodo.
* El historizador en modo `cambios` hereda este ritmo: una variable a
  4000 ms produce como mucho una fila cada 4 s.

---

## 5. `plc_id` = IP

El identificador de cada PLC en la API y en el WebSocket es su **IP**
(`192.168.0.1`), salvo que al darlo de alta indiques `plc_id` explícito
(`{"host": "192.168.0.1", "plc_id": "Linea 1"}` → `Linea_1`). El nombre del
servidor OPC UA (`SIMATIC.S7-1500.OPC-UAServer:PLC_1`) se conserva en
`nombre`, solo informativo. Los PLCs ya guardados sin `plc_id` pasan a
identificarse por su IP al reiniciar el servicio.

---

## 6. Historización automática del modelo de planta (v1.6.0)

Las variables del **modelo de planta** se guardan **siempre y solas**: no hay
que elegir tags ni pulsar «iniciar». Basta con que haya base de datos
configurada (`POST /db/conexion`) y PLC en línea. Es una **segunda capa** del
historizador, independiente de la lista manual de la sección 1:

| | Capa manual (sección 1) | Capa automática |
|---|---|---|
| Qué guarda | la lista de `PUT /historico/tags` | las variables numéricas del modelo de planta |
| Cuándo | entre `POST /historico/iniciar` y `/detener` | siempre que `automatico.activo` |
| Con qué ritmo | `modo` + `intervalo_ms`, igual para todos | por **clase** de variable (tabla siguiente) |
| Usuario / turno | los de `iniciar` | `NULL` |
| `VR_maquina` | sí | no por defecto (`vr_maquina: false`): ocupa la mitad |

`PUT /historico/tags` y `POST /planta/historizar` siguen reemplazando **solo la
lista manual**: ya no se pisan con lo que guarda el modelo.

### Cadencia por clase

| Clase | Variables | Cómo se guarda (por defecto) |
|---|---|---|
| `estado` | `estado_maquina` | al cambiar (con la hora del PLC) + un **latido** cada 60 s |
| `turno` | banderas BOOL (`turno1_activo`…) | al cambiar + latido cada hora |
| `velocidad` | `vel_salida`, `vel_alimentacion`, `vel_maquina` | cada 10 s |
| `contador` | producción, horas, horómetro, metros, % | cada 60 s **solo si cambió** + latido cada 15 min |

* Las horas del día (`turnoN_inicio` / `_fin`, TIME_OF_DAY) no son un número
  y no se guardan: el horario se lee del PLC y se recuerda (ver `PLANTA.md`).
* Las muestras van **alineadas al reloj** (segundos :00, :10, :20…), así las
  series de varias máquinas coinciden en el tiempo.
* Solo se escribe con el PLC **en línea**. Un PLC caído deja un **hueco**, y
  las consultas lo enseñan como «sin datos» en vez de inventarse marcha o
  parada. El latido es lo que distingue «no cambió» de «no se sabía».
* Las máquinas que leen de otra (I3A, I3B, I4A → I1A; R3B → R3A) no duplican
  filas: el dato se guarda una vez, bajo la máquina fuente.

Con el modelo actual son **152 variables**
(10 de `estado`, 15 de `velocidad`, 103 de `contador`, 24 de `turno`) y, como mucho,
**292 896 filas al día** con la cadencia por defecto (todas cambiando sin parar),
frente a los 17 millones de guardarlo todo a 1 s. El dato real de ocupación sale en
`GET /historico → almacenamiento` (`bytes_por_fila`, `mb_dia_max`).

### Sin filas repetidas entre las dos capas

Si un tag está en la lista manual **con la misma máquina y variable** que en el
modelo (es lo que hace la app: toma los nombres de `GET /planta/historizar`),
es **una sola serie**. Se apunta la última escritura de cada serie y la capa
automática **cede**:

* un cambio que la manual ya ha escrito no se escribe otra vez;
* una muestra periódica no se escribe si esa serie ya tiene una fila dentro
  del mismo intervalo (la escribió la manual);
* si la manual calla (el valor no cambia, o se detiene el grabado), la
  automática sigue con su muestreo y su latido.

Las filas que escribe la manual llevan su usuario y su turno; las de la
automática, `NULL`. `automatico.cedidas_a_manual` cuenta las que se cedieron.
Si en la lista manual se le da a un tag **otro** nombre de máquina o variable,
es otra serie y se guardan las dos.

### `GET /historico`

Lo de siempre más tres secciones. Ejemplo real (2 PLC simulados en línea, 8 sin
conectar):

```
GET /historico
```
```json
{
 "activo": false,
 "id_usuario": null,
 "id_turnos": null,
 "modo": "cambios",
 "intervalo_ms": 1000,
 "lote_max": 500,
 "lote_s": 2.0,
 "num_tags": 0,
 "cola": 0,
 "encoladas": 41,
 "insertadas": 41,
 "descartadas": 0,
 "no_numericas": 0,
 "repetidas": 0,
 "ultimo_insert": "2026-12-02T17:57:00.173396+00:00",
 "ultimo_error": "",
 "fichero": "/tmp/tmpv73_v6x9/historizador.json",
 "automatico": {
  "activo": true,
  "grabando": true,
  "motivo": "",
  "vr_maquina": false,
  "clases": {
   "estado": {"modo": "cambios", "intervalo_s": 0, "latido_s": 60, "solo_si_cambia": true},
   "turno": {"modo": "cambios", "intervalo_s": 0, "latido_s": 3600, "solo_si_cambia": true},
   "velocidad": {"modo": "muestreo", "intervalo_s": 10, "latido_s": 0, "solo_si_cambia": false},
   "contador": {"modo": "muestreo", "intervalo_s": 60, "latido_s": 900, "solo_si_cambia": true}
  },
  "variables": {"horometro": {"intervalo_s": 300}},
  "num_tags": 152,
  "por_clase": {"estado": 10, "velocidad": 15, "contador": 103, "turno": 24},
  "filas_dia_max": 281376,
  "encoladas": 41,
  "cedidas_a_manual": 0,
  "plcs_sin_comunicacion": ["172.16.50.14", "172.16.50.16", "172.16.50.20", …],
  "lista_actualizada": "2026-12-02T17:57:01.306323+00:00"
 },
 "retencion": {
  "dias": 180,
  "tamano_max_mb": 7000,
  "cada_min": 60,
  "ultima_revision": "2026-12-02T12:57:01",
  "ultima_purga": {},
  "error": ""
 },
 "almacenamiento": {
  "filas": 75869,
  "filas_vr_maquina": 0,
  "mb": 12.3,
  "bd_mb": 20.3,
  "edicion": "PostgreSQL 16.15",
  "limite_mb": null,
  "primera": "2026-11-30T00:00:00",
  "ultima": "2026-12-02T12:57:00",
  "actualizado": "2026-12-02T12:57:01",
  "bytes_por_fila": 170,
  "pct_limite": null,
  "mb_dia_max": 45.6
 }
}
```

| Campo de `automatico` | Significado |
|---|---|
| `grabando` / `motivo` | si está escribiendo ahora y, si no, por qué (sin BD, desactivado, sin modelo) |
| `clases` / `variables` | la cadencia de cada clase y los ajustes por variable |
| `num_tags`, `por_clase`, `filas_dia_max` | cuántas variables guarda y el techo de filas al día |
| `plcs_sin_comunicacion` | PLC del modelo de los que ahora no se guarda nada |

### `PUT /historico/automatico`  · [API key o sesión]

Todo es opcional y se **mezcla** con lo que hay:

```json
{"activo": true,
 "vr_maquina": false,
 "clases": {"velocidad": {"intervalo_s": 10},
            "contador": {"intervalo_s": 60, "solo_si_cambia": true, "latido_s": 900},
            "estado": {"modo": "cambios", "latido_s": 60}},
 "variables": {"horometro": {"intervalo_s": 300},
               "I1A.vel_salida": {"intervalo_s": 2},
               "disponibilidad_t1": {"guardar": false}}}
```

* `modo`: `cambios` (al cambiar + `latido_s`) o `muestreo` (cada `intervalo_s`;
  con `solo_si_cambia` se salta la muestra si vale lo mismo que la última
  escrita, salvo que venza `latido_s`).
* `variables`: por código de variable (todas las máquinas) o `MAQUINA.variable`
  (manda sobre la otra). `{"clase": "velocidad"}` la cambia de clase,
  `{"guardar": false}` la excluye y `null` quita el ajuste.
* Si se cambia el latido de `estado`, las consultas ajustan solas lo que
  consideran un hueco (3 latidos).

Devuelve lo mismo que `GET /historico`:

```
PUT /historico/automatico  {"clases": {"velocidad": {"intervalo_s": 10}}, "variables": {"horometro": {"intervalo_s": 300}}}
```
```json
{
 "automatico": {
  "activo": true,
  "grabando": true,
  "clases": {
   "estado": {"modo": "cambios", "intervalo_s": 0, "latido_s": 60, "solo_si_cambia": true},
   "turno": {"modo": "cambios", "intervalo_s": 0, "latido_s": 3600, "solo_si_cambia": true},
   "velocidad": {"modo": "muestreo", "intervalo_s": 10, "latido_s": 0, "solo_si_cambia": false},
   "contador": {"modo": "muestreo", "intervalo_s": 60, "latido_s": 900, "solo_si_cambia": true}
  },
  "variables": {"horometro": {"intervalo_s": 300}},
  "num_tags": 152,
  "por_clase": {"estado": 10, "velocidad": 15, "contador": 103, "turno": 24},
  "filas_dia_max": 281376
 }
}
```

### `GET /historico/automatico/tags`

Qué guarda sola y cada cuánto (también sin base de datos: es lo que guardaría):

```
GET /historico/automatico/tags
```
```json
{
 "num": 152,
 "tags": [
  {
   "plc_id": "172.16.50.12",
   "tag": "DB101.PORCENTAJE_ON",
   "maquina": "I1A",
   "variable": "disponibilidad_t1",
   "unidad": "%",
   "clase": "contador",
   "modo": "muestreo",
   "intervalo_s": 60,
   "latido_s": 900,
   "solo_si_cambia": true
  },
  {
   "plc_id": "172.16.50.12",
   "tag": "DB102.PORCENTAJE_ON",
   "maquina": "I1A",
   "variable": "disponibilidad_t2",
   "unidad": "%",
   "clase": "contador",
   "modo": "muestreo",
   "intervalo_s": 60,
   "latido_s": 900,
   "solo_si_cambia": true
  },
  {
   "plc_id": "172.16.50.12",
   "tag": "DB103.PORCENTAJE_ON",
   "maquina": "I1A",
   "variable": "disponibilidad_t3",
   "unidad": "%",
   "clase": "contador",
   "modo": "muestreo",
   "intervalo_s": 60,
   "latido_s": 900,
   "solo_si_cambia": true
  },
  …
 ]
}
```

---

## 7. Retención y almacenamiento (v1.6.0)

Una tarea revisa cada `retencion.cada_min` (60) cuántas filas hay y cuánto
ocupan, y purga **lo más antiguo** en lotes de 5 000 filas (transacciones
cortas, sin bloquear las inserciones; `VR_maquina` cae en cascada):

| `retencion` | Por defecto | Qué hace |
|---|---|---|
| `dias` | `0` (no purga por edad) | borra lo anterior a N días |
| `tamano_max_mb` | `7000` | si `Plc_VR` + `VR_maquina` pasan de ese tamaño, borra lo más antiguo hasta dejarlo al 90 % |
| `cada_min` | `60` | cada cuánto se revisa |

> **Por defecto hay purga por tamaño a 7 000 MB.** Nació como red de seguridad
> para SQL Server Express (tope de 10 GB). Con PostgreSQL (v1.7.0) no hay tope
> del motor: el límite es el disco del servidor. Súbela a lo que dé el disco
> (`{"tamano_max_mb": 40000}`) o quítala con `0`.
>
> El tope se aplica **contando filas**: en PostgreSQL el fichero no encoge al
> borrar (el hueco se reutiliza), así que `mb` es el máximo alcanzado. El
> backend mide lo que ocupa una lectura con la tabla sin huecos
> (`retencion.bytes_por_fila`) y purga cuando hay más filas de las que caben.

`almacenamiento` (en `GET /historico`, refrescado como mucho una vez por minuto;
al momento en `GET /historico/almacenamiento`):

```
GET /historico/almacenamiento
```
```json
{
 "filas": 75869,
 "filas_vr_maquina": 0,
 "mb": 12.3,
 "bd_mb": 20.3,
 "edicion": "PostgreSQL 16.15",
 "limite_mb": null,
 "primera": "2026-11-30T00:00:00",
 "ultima": "2026-12-02T12:57:00",
 "actualizado": "2026-12-02T12:57:01",
 "bytes_por_fila": 170,
 "pct_limite": null,
 "mb_dia_max": 45.6
}
```

| Campo | Significado |
|---|---|
| `filas`, `filas_vr_maquina` | filas de `Plc_VR` y de `VR_maquina`: exactas hasta 2 millones; por encima se estiman (`filas_estimadas: true`) para no recorrer la tabla |
| `mb` | lo que ocupan las dos tablas con sus índices: es lo que compara `tamano_max_mb` |
| `bd_mb`, `limite_mb`, `pct_limite` | lo que ocupa la base entera; `limite_mb` y `pct_limite` son `null` (PostgreSQL no tiene tope por edición) |
| `primera`, `ultima` | fecha de la lectura más antigua y de la más reciente |
| `bytes_por_fila`, `mb_dia_max` | ocupación media por lectura y lo que crecería al día la capa automática en el peor caso |

Las cifras de ese ejemplo son de la base simulada de las pruebas; en la planta
saldrán las de su PostgreSQL.

### `PUT /historico/retencion`  · [API key o sesión]

```
PUT /historico/retencion  {"dias": 180, "tamano_max_mb": 7000}
```
```json
{
 "retencion": {"dias": 180, "tamano_max_mb": 7000, "cada_min": 60, "ultima_revision": "", "ultima_purga": {}, "error": ""}
}
```

### `POST /historico/purgar`  · [API key o sesión]

Aplica la retención en el momento (lo mismo que hace la tarea):

```
POST /historico/purgar
```
```json
{
 "borradas_por_edad": 0,
 "borradas_por_tamano": 0,
 "motivo": "",
 "corte": "2026-06-05T12:57:01",
 "almacenamiento": {
  "filas": 75869,
  "filas_vr_maquina": 0,
  "mb": 12.3,
  "bd_mb": 20.3,
  "edicion": "PostgreSQL 16.15",
  "limite_mb": null,
  "primera": "2026-11-30T00:00:00",
  "ultima": "2026-12-02T12:57:00",
  "actualizado": "2026-12-02T12:57:01",
  "bytes_por_fila": 170,
  "pct_limite": null,
  "mb_dia_max": 45.6
 }
}
```

### Índice recomendado

Las consultas de la sección 8 van por `(maquina, variable, fecha_hora)` con
`valor` incluido en el índice, así que se resuelven sin tocar la tabla. En
PostgreSQL lo crea el backend al conectar (`app/db/esquema.sql`): no hay que
hacer nada.

---

## 8. Consultas del histórico: series y resumen (v1.6.0)

Para las gráficas y la pantalla Histórico. Todas:

* reciben y devuelven **hora local sin zona** (`2026-12-02T06:00:00`); `hasta`
  vacío = ahora;
* aceptan `maquina` repetido (`?maquina=I1A&maquina=I3A`) o separado por comas;
* resuelven `maquina_fuente` en el servidor: se pide **I3A** y llegan sus datos
  (que están guardados bajo I1A); `maquina_datos` dice de cuál salieron;
* entregan el valor ya con el `factor` del modelo (minutos → horas) y su unidad;
* devuelven `null` + `motivo` donde un dato no se puede calcular. **Nunca cero.**
* sin base de datos responden `503` con el motivo.

Los ejemplos son respuestas reales del backend sobre lecturas **simuladas** (un
día con paradas a las 09:00, 13:00 y 18:30 y media hora sin comunicación a las
02:00); están completos en `docs/ejemplos/`.

### `GET /historico/serie` — puntos ya reducidos

| Parámetro | |
|---|---|
| `maquina`, `variable` | repetibles; una serie por cada combinación (máx. 40) |
| `desde`, `hasta` | rango |
| `puntos` | máximo de puntos por serie: 600 por defecto, hasta 2000 |
| `agregacion` | `promedio` (defecto) · `ultimo` · `cambios` |
| `hueco_s` | solo con `cambios`: marca también las interrupciones (ver abajo) |

`promedio` / `ultimo`: el rango se parte en intervalos iguales y «redondos»
(1, 2, 5, 10, 15, 20, 30 s; 1, 2, 5, 10, 15, 30 min; 1, 2, 3, 6, 12, 24 h), el
menor que no pasa de `puntos`. Cada punto: `t` (inicio del intervalo), `valor`
(promedio, o último valor del intervalo), `min`, `max` y `n` (lecturas que
entraron). Un intervalo sin lecturas **no trae punto**: es un hueco en la
gráfica, no un cero. `total` = lecturas de la serie en el rango.

```
GET /historico/serie?maquina=I1A&maquina=I3A&variable=vel_salida&desde=2026-12-01T06:00:00&hasta=2026-12-01T14:00:00&puntos=48
```
```json
{
 "desde": "2026-12-01T06:00:00",
 "hasta": "2026-12-01T14:00:00",
 "agregacion": "promedio",
 "intervalo_s": 600,
 "series": [
  {
   "maquina": "I1A",
   "maquina_datos": "I1A",
   "variable": "vel_salida",
   "unidad": "m/min",
   "total": 2881,
   "puntos": [
    {"t": "2026-12-01T06:00:00", "valor": 11.2426, "min": 11.0, "max": 11.755, "n": 60},
    {"t": "2026-12-01T06:10:00", "valor": 11.4454, "min": 11.016, "max": 12.081, "n": 60},
    …
   ],
   "motivo": null
  },
  {
   "maquina": "I3A",
   "maquina_datos": "I1A",
   "variable": "vel_salida",
   "unidad": "m/min",
   "total": 2881,
   "puntos": [
    {"t": "2026-12-01T06:00:00", "valor": 11.2426, "min": 11.0, "max": 11.755, "n": 60},
    {"t": "2026-12-01T06:10:00", "valor": 11.4454, "min": 11.016, "max": 12.081, "n": 60},
    …
   ],
   "motivo": null
  }
 ]
}
```

`ultimo` (misma forma; `valor` es la última lectura de cada intervalo):

```
GET /historico/serie?maquina=R1A&variable=vel_maquina&desde=2026-12-01T07:00:00&hasta=2026-12-01T08:00:00&puntos=12&agregacion=ultimo
```
```json
{
 "desde": "2026-12-01T07:00:00",
 "hasta": "2026-12-01T08:00:00",
 "agregacion": "ultimo",
 "intervalo_s": 300,
 "series": [
  {
   "maquina": "R1A",
   "maquina_datos": "R1A",
   "variable": "vel_maquina",
   "unidad": "m/min",
   "total": 361,
   "puntos": [
    {"t": "2026-12-01T07:00:00", "valor": 0.0, "min": 0.0, "max": 0.0, "n": 30},
    {"t": "2026-12-01T07:05:00", "valor": 0.0, "min": 0.0, "max": 0.0, "n": 30},
    …
   ],
   "motivo": null
  }
 ]
}
```

`cambios` (para `estado_maquina`): un punto por cada cambio de valor. El primero
es el valor que **estaba vigente al empezar** el rango (`inicial: true`; sale de
la última lectura anterior a `desde`, cuya fecha va en `vigente_desde`).
`ultima_lectura` dice hasta cuándo hay datos; `intervalo_s` es `null`.

```
GET /historico/serie?maquina=I1A&variable=estado_maquina&desde=2026-12-01T08:00:00&hasta=2026-12-01T20:00:00&agregacion=cambios
```
```json
{
 "desde": "2026-12-01T08:00:00",
 "hasta": "2026-12-01T20:00:00",
 "agregacion": "cambios",
 "intervalo_s": null,
 "series": [
  {
   "maquina": "I1A",
   "maquina_datos": "I1A",
   "variable": "estado_maquina",
   "unidad": "",
   "total": 721,
   "puntos": [
    {"t": "2026-12-01T08:00:00", "valor": 1.0, "inicial": true, "vigente_desde": "2026-12-01T07:59:00"},
    {"t": "2026-12-01T09:00:00", "valor": 0.0},
    {"t": "2026-12-01T09:20:00", "valor": 1.0},
    {"t": "2026-12-01T13:00:00", "valor": 0.0},
    {"t": "2026-12-01T13:05:00", "valor": 1.0},
    {"t": "2026-12-01T18:30:00", "valor": 0.0},
    {"t": "2026-12-01T19:15:00", "valor": 1.0}
   ],
   "ultima_lectura": "2026-12-01T20:00:00",
   "truncado": false,
   "motivo": null
  }
 ]
}
```

Con `hueco_s` (180 = 3 latidos) se añaden puntos `{"valor": null, "sin_datos": true}`
donde las lecturas se interrumpen más de ese tiempo:

```
GET /historico/serie?maquina=I1A&variable=estado_maquina&desde=2026-12-01T00:00:00&hasta=2026-12-01T10:00:00&agregacion=cambios&hueco_s=180
```
```json
{
 "desde": "2026-12-01T00:00:00",
 "hasta": "2026-12-01T10:00:00",
 "agregacion": "cambios",
 "intervalo_s": null,
 "series": [
  {
   "maquina": "I1A",
   "maquina_datos": "I1A",
   "variable": "estado_maquina",
   "unidad": "",
   "total": 571,
   "puntos": [
    {"t": "2026-12-01T00:00:00", "valor": 1.0, "inicial": true, "vigente_desde": "2026-11-30T23:59:00"},
    {"t": "2026-12-01T02:00:00", "valor": null, "sin_datos": true},
    {"t": "2026-12-01T02:30:00", "valor": 1.0},
    {"t": "2026-12-01T09:00:00", "valor": 0.0},
    {"t": "2026-12-01T09:20:00", "valor": 1.0}
   ],
   "ultima_lectura": "2026-12-01T10:00:00",
   "truncado": false,
   "motivo": null
  }
 ]
}
```

### `GET /historico/resumen` — horas, disponibilidad, paradas, velocidad, producción

`?maquina=…&desde=&hasta=` (sin `maquina`: todas las del modelo con PLC).
Opcionales: `hueco_s` (por defecto 3 latidos de estado = 180 s; `0` = nunca hay
hueco) y `min_parada_s` (ignorar paradas más cortas).

```
GET /historico/resumen?maquina=I1A&maquina=I3A&maquina=R1A&maquina=I2A&desde=2026-12-01T00:00:00&hasta=2026-12-02T00:00:00
```
```json
{
 "desde": "2026-12-01T00:00:00",
 "hasta": "2026-12-02T00:00:00",
 "hueco_s": 180,
 "maquinas": [
  {
   "maquina": "I1A",
   "maquina_datos": "I1A",
   "lecturas": 19866,
   "velocidad": {
    "variable": "vel_salida",
    "unidad": "m/min",
    "promedio": 11.402,
    "max": 13.0,
    "min_en_marcha": 11.0,
    "promedio_en_marcha": 11.997
   },
   "horas": {"en_marcha": 22.33, "detenida": 1.17, "sin_datos": 0.5},
   "disponibilidad_pct": 95.04,
   "paradas": {"cantidad": 3, "mas_larga_s": 2700, "mas_larga_inicio": "2026-12-01T18:30:00"},
   "produccion_m": 16044.0,
   "motivo": null,
   "motivos": {}
  },
  {
   "maquina": "R1A",
   "maquina_datos": "R1A",
   "lecturas": 10082,
   "velocidad": {
    "variable": "vel_maquina",
    "unidad": "m/min",
    "promedio": 11.582,
    "max": 13.0,
    "min_en_marcha": 11.0,
    "promedio_en_marcha": 11.998
   },
   "horas": {"en_marcha": 23.17, "detenida": 0.83, "sin_datos": 0.0},
   "disponibilidad_pct": 96.53,
   "paradas": {"cantidad": 2, "mas_larga_s": 2400, "mas_larga_inicio": "2026-12-01T07:00:00"},
   "produccion_m": null,
   "motivo": "la máquina no tiene contadores de producción en el modelo",
   "motivos": {"produccion_m": "la máquina no tiene contadores de producción en el modelo"}
  },
  {
   "maquina": "I2A",
   "maquina_datos": "I2A",
   "lecturas": 0,
   "velocidad": {
    "variable": "vel_salida",
    "unidad": "m/min",
    "promedio": null,
    "max": null,
    "min_en_marcha": null,
    "promedio_en_marcha": null
   },
   "horas": {"en_marcha": null, "detenida": null, "sin_datos": 24.0},
   "disponibilidad_pct": null,
   "paradas": {"cantidad": null, "mas_larga_s": null, "mas_larga_inicio": null},
   "produccion_m": null,
   "motivo": "sin lecturas de estado_maquina en el rango; sin lecturas de vel_salida en el rango; la máquina no tiene contadores de producción en el modelo",
   "motivos": {
    "horas": "sin lecturas de estado_maquina en el rango",
    "disponibilidad_pct": "sin lecturas de estado_maquina en el rango",
    "paradas": "sin lecturas de estado_maquina en el rango",
    "velocidad": "sin lecturas de vel_salida en el rango",
    "produccion_m": "la máquina no tiene contadores de producción en el modelo"
   }
  }
 ]
}
```

| Campo | Cómo se calcula |
|---|---|
| `lecturas` | filas de las variables del modelo de esa máquina en el rango |
| `horas.en_marcha` / `detenida` | de `estado_maquina`: EN MARCHA = `parametros.estado_marcha_valor`; cualquier otro valor, detenida |
| `horas.sin_datos` | ratos sin lecturas de estado (PLC o backend caídos): no cuentan ni como marcha ni como parada |
| `disponibilidad_pct` | en marcha / (en marcha + detenida) |
| `paradas` | tramos detenida: cuántos, y la más larga con su inicio |
| `velocidad` | de la velocidad principal (`vel_salida` o `vel_maquina`): `promedio` y `max` del rango; `min_en_marcha` y `promedio_en_marcha` solo de los ratos EN MARCHA |
| `produccion_m` | suma de lo que suben `produccion_t1..3`. **Reinicios**: si un contador baja a menos de la mitad es un reinicio (cambio de turno) y lo que marca después cuenta desde cero; una bajada menor (un ajuste) no suma. Cada subida cuenta en el instante en que termina, en `(desde, hasta]`: dos rangos seguidos (dos turnos, dos días) no se pisan |
| `motivo` / `motivos` | por qué algo es `null`: en una frase y campo a campo |

### `GET /historico/produccion-diaria`

```
GET /historico/produccion-diaria?maquina=I1A&maquina=R1A&desde=2026-11-30T00:00:00&hasta=2026-12-02T12:56:42
```
```json
[
 {"fecha": "2026-11-30", "maquina": "I1A", "produccion_m": 16044.0, "motivo": null},
 {"fecha": "2026-12-01", "maquina": "I1A", "produccion_m": 16044.0, "motivo": null},
 {"fecha": "2026-12-02", "maquina": "I1A", "produccion_m": 8688.0, "motivo": null},
 {
  "fecha": null,
  "maquina": "R1A",
  "produccion_m": null,
  "motivo": "la máquina no tiene contadores de producción en el modelo"
 }
]
```

Un elemento por día y máquina. Si la máquina no tiene contadores (rompedoras,
I2A, I2B…) llega un solo elemento con `fecha: null` y el motivo.

### `GET /historico/horas-turno`

```
GET /historico/horas-turno?maquina=I1A&maquina=R1A&maquina=I2A&desde=2026-12-01T00:00:00&hasta=2026-12-02T00:00:00
```
```json
[
 {"maquina": "I1A", "turno": 1, "en_marcha_h": 7.58, "detenida_h": 0.42, "motivo": null},
 {"maquina": "I1A", "turno": 2, "en_marcha_h": 7.25, "detenida_h": 0.75, "motivo": null},
 {"maquina": "I1A", "turno": 3, "en_marcha_h": 7.5, "detenida_h": 0.0, "motivo": null},
 {"maquina": "R1A", "turno": 1, "en_marcha_h": 7.33, "detenida_h": 0.67, "motivo": null},
 {"maquina": "R1A", "turno": 2, "en_marcha_h": 7.83, "detenida_h": 0.17, "motivo": null},
 {"maquina": "R1A", "turno": 3, "en_marcha_h": 8.0, "detenida_h": 0.0, "motivo": null},
 {
  "maquina": "I2A",
  "turno": null,
  "en_marcha_h": null,
  "detenida_h": null,
  "motivo": "sin lecturas de estado_maquina en el rango"
 }
]
```

Los ratos en marcha / detenida del rango, repartidos entre los turnos según el
**horario** (el del PLC —`TURNOn_INI` / `TURNOn_FIN`, que el backend recuerda— o
`parametros.turnos`). Si no se conoce el horario llega un único elemento con
`turno: null` y el total sin repartir.

### `GET /historico/paradas`

```
GET /historico/paradas?maquina=I1A&maquina=R1A&desde=2026-12-01T00:00:00&hasta=2026-12-02T00:00:00
```
```json
[
 {
  "maquina": "R1A",
  "inicio": "2026-12-01T07:00:00",
  "fin": "2026-12-01T07:40:00",
  "duracion_s": 2400,
  "turno": 1,
  "en_curso": false,
  "motivo": null
 },
 {
  "maquina": "I1A",
  "inicio": "2026-12-01T09:00:00",
  "fin": "2026-12-01T09:20:00",
  "duracion_s": 1200,
  "turno": 1,
  "en_curso": false,
  "motivo": null
 },
 {
  "maquina": "I1A",
  "inicio": "2026-12-01T13:00:00",
  "fin": "2026-12-01T13:05:00",
  "duracion_s": 300,
  "turno": 1,
  "en_curso": false,
  "motivo": null
 },
 {
  "maquina": "R1A",
  "inicio": "2026-12-01T15:00:00",
  "fin": "2026-12-01T15:10:00",
  "duracion_s": 600,
  "turno": 2,
  "en_curso": false,
  "motivo": null
 },
 {
  "maquina": "I1A",
  "inicio": "2026-12-01T18:30:00",
  "fin": "2026-12-01T19:15:00",
  "duracion_s": 2700,
  "turno": 2,
  "en_curso": false,
  "motivo": null
 }
]
```

`?min_s=` filtra por duración. `turno` es el del momento en que empezó.
`en_curso: true` = la parada sigue abierta (su `fin` es «ahora»).
