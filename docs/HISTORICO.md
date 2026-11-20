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
     -d '{"host":"192.168.1.50","port":1435,"database":"psi_top","usuario":"sa","password":"…"}'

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
| GET | `/historico` | estado, configuración, lista de tags y contadores |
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
variable: ~5,7 GB/año por variable en modo muestreo a 1 s. Con Express (10
GB por base) hay que elegir periodos razonables y purgar
(`DELETE /plc-vr?hasta=…`) o programar una purga.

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
