# API REST y WebSocket

Base: `http://<host>:8000`. Swagger interactivo en `/docs`, OpenAPI en
`/openapi.json`. Todos los cuerpos y respuestas son JSON.

## Autenticación

| Tipo de endpoint | Requisito |
|---|---|
| Lectura (`GET`, `/siemens/*`) | Ninguno |
| Modificación (`POST/PUT/DELETE /plcs`, `/discover`, `/escritura*`) | Cabecera `X-API-Key: <PLC_API_KEY>` si está configurada |
| WebSocket comando `write` | `?api_key=<PLC_API_KEY>` en la URL |
| Cualquiera de los anteriores, con sesión de usuario (v1.6.0) | `Authorization: Bearer <token>` (REST) o `?token=<token>` (WebSocket) en lugar de la clave |

Cabecera opcional `X-Usuario: <nombre>` (o `?usuario=` en WS): identidad
que se graba en la auditoría. Con sesión, la identidad es el usuario del
token. Sin `PLC_API_KEY` configurada todo está abierto (desarrollo).

### Sesión de usuario (v1.6.0)

`POST /usuarios/verificar` devuelve el usuario, como antes, y además la sesión:

```
POST /usuarios/verificar  {"correo": "ana.torres@psi-tops.example", "contrasena": "…"}
```
```json
{
 "id": 3,
 "nombre": "Ana Torres",
 "correo": "ana.torres@psi-tops.example",
 "rol": "supervisor",
 "fecha_creacion": "2026-11-20T09:15:00",
 "ultimo_acceso": "2026-12-02T12:56:42",
 "estado": true,
 "token": "gAAAAABrEFvt_U0TVTlMFf-DiymtoQS-PXQ__-PtZegd…",
 "token_tipo": "Bearer",
 "expira": "2026-12-03T00:57:01",
 "expira_en_s": 43200
}
```

* El token se manda en `Authorization: Bearer <token>` (REST) o en
  `ws://…/ws?token=<token>`. Vale donde vale la clave de API, y la auditoría
  apunta el nombre del usuario.
* Con sesión y sin `id_usuario` en el cuerpo, `POST /historico/iniciar` graba a
  nombre de quien entró.
* Caduca a las `PLC_TOKEN_HORAS` (12). No se guarda en el servidor (va cifrado
  y firmado con `datos/.clave`): sobrevive a un reinicio y no se puede revocar
  uno suelto. Con el token caducado o inválido: `401`.
* `expira` es hora local sin zona.

`GET /usuarios/yo` (con el token) dice quién es; `401` si no vale. Para
comprobar al abrir la app si la sesión guardada sigue viva:

```
GET /usuarios/yo   (Authorization: Bearer <token>)
```
```json
{
 "id": 3,
 "nombre": "Ana Torres",
 "correo": "ana.torres@psi-tops.example",
 "rol": "supervisor",
 "expira": "2026-12-03T00:57:01"
}
```

Errores: `{"detail": "mensaje en castellano"}` con el código HTTP que
corresponda (400 datos inválidos · 401 clave · 403 no permitido · 404 no
existe · 409 PLC no conectado · 502 el PLC no responde).

---

## Sistema

### `GET /health`
```json
{"status":"ok","num_plcs":2,"plcs_conectados":2,"total_tags":14,"clientes_ws":1,
 "plcs":[{"plc":"Linea1","nombre":"Linea1","transporte":"s7comm","endpoint":"s7://192.168.0.20:102/0/1",
          "conectado":true,"estado_conexion":"conectado","conectado_desde":"2026-10-16T17:37:31+00:00",
          "num_tags":7,"modo_lectura":"polling","modelo":"CPU 1214C DC/DC/Rly","ultimo_error":"",
          "reconexiones":0,"mensajes_emitidos":1532,"sampling_interval_ms":250,"publishing_interval_ms":500}]}
```
`estado_conexion`: `desconectado` · `conectando` · `conectado` · `reconectando`.
`ultimo_error` explica POR QUÉ un PLC no conecta.

### `GET /sistema`
Versión, carpeta de datos (ruta, escribible, ficheros), si la clave de API
está activa y los intervalos configurados.

### `GET /auditoria?limite=200&usuario=&accion=`
Últimos eventos (más reciente primero). `accion` filtra por prefijo
(`plc.escritura` trae también `plc.escritura.denegada`…).

---

## PLCs

> Base de datos, CRUD, historizador, Excel e intervalos por variable:
> ver [`API_DB.md`](API_DB.md) y [`HISTORICO.md`](HISTORICO.md).

### `GET /plcs`
```json
{"ids":["Linea1"],
 "plcs":[{"plc_id":"Linea1","endpoint":"s7://192.168.0.20:102/0/1","host":"192.168.0.20","port":102,
          "nombre":"Linea1","origen":"manual","transporte":"s7comm","rack":0,"slot":1,
          "s7_tags":"temperatura;DB1;0;REAL\n…","usuario":"", …campos de /health… }]}
```

### `POST /plcs` — dar de alta
> Los PLC del modelo de planta que tienen IP y lista de tags **se dan de alta
> solos al arrancar** (`PLC_PLANTA_AUTOALTA`, ver `docs/PLANTA.md`): aparecen
> en `GET /plcs` aunque no estén en la red, con `estado_conexion:
> "reconectando"` y el motivo en `ultimo_error`, y conectan solos cuando el
> PLC responde. `aviso` avisa de algo a revisar con el PLC ya conectado (p. ej.
> DB que no se dejan leer). Este endpoint es para dar de alta otros PLC.

| Campo | Tipo | Notas |
|---|---|---|
| `host` | str | IP, hostname, `opc.tcp://ip:4840` o `s7://ip:102/rack/slot` |
| `puerto` | int | OPC UA (defecto 4840). En S7comm, 102 salvo que indiques otro (pasarela con puerto propio) |
| `transporte` | `opcua` \| `s7comm` \| `ethernetip` | Vacío = `PLC_SIEMENS_TRANSPORTE`. Se deduce del prefijo de `host` (`opc.tcp://`, `s7://`, `enip://`) |
| `nombre` | str | Nombre informativo (no es el id) |
| `plc_id` | str | Identificador en la API y el WebSocket. Vacío = la IP |
| `rack`, `slot` | int | S7comm. Slot 1 en S7-1200/1500, 2 en S7-300 |
| `s7_tags` | str | S7comm, obligatorio. Una línea por tag: `nombre;DB1;offset;TIPO`, `nombre;%DB6.DBW10;INT`, `nombre;%MD202;REAL` (área M), `nombre;DB5;8;TIME_OF_DAY` |
| `tsap_local`, `tsap_remoto` | str (hex) | S7comm con pasarela PROFIBUS/MPI→Ethernet o tipo de conexión propio, p. ej. `0100` / `0302`. Vacíos = de rack/slot |
| `usuario`, `password` | str | OPC UA con autenticación (opcional) |
| `enip_tags` | str | EtherNet/IP, obligatorio. Una línea por tag: `nombre;IN\|OUT;offset;TIPO[;factor]` |
| `enip` | objeto | EtherNet/IP: `modo` (`explicito`/`implicito`), `entrada`, `salida`, `config`, `latido`, `tam_entrada`, `tam_salida`, `rpi_ms`, `conexion`, `orden_bytes`… Ver [`ETHERNETIP.md`](ETHERNETIP.md) |

```json
→ {"ok":true,"plc_id":"Linea1","endpoint":"s7://192.168.0.20:102/0/1","transporte":"s7comm",
   "mensaje":"PLC Linea1 (s7comm) añadido; conectando..."}
```
Responde al instante; la conexión se intenta en segundo plano. Si el
endpoint ya existe: `{"ok":false,"plc_id":"…","mensaje":"Ese PLC ya está gestionado"}`
(200). Lista `s7_tags` mal formada → 400 con el número de línea.

### `PUT /plcs/{plc_id}` — cambiar configuración
Mismos campos que el alta, todos opcionales; solo se aplican los que lleguen.
Conserva el `plc_id` y reconecta. Uso típico: actualizar `s7_tags` tras
cambiar el programa del PLC.

### `POST /plcs/{plc_id}/reconectar`
Para y arranca el handler sin tocar la configuración.

### `DELETE /plcs/{plc_id}`
Cierra la conexión, olvida el catálogo de tags y los permisos de escritura.
Difunde `{"type":"plc_removed"}`.

### `POST /discover`
Escanea `PLC_DISCOVERY_SUBNET` (o la /24 del endpoint semilla) en el puerto
4840 y añade los servidores OPC UA nuevos. `{"ok":true,"encontrados":2,"nuevos":["PLC_1"]}`.

---

## Tags

### `GET /tags?plc=<id>`
```json
{"plc":"Linea1","tags":[{"plc":"Linea1","tag":"DB1.temperatura","name":"temperatura","db":"DB1",
  "node_id":"DB1.DBD0","type":"REAL","value":24.46,"timestamp":"…","source_ts":"…","delta_ms":1001.5}]}
```
Sin conexión, `value`, `timestamp` y `delta_ms` son `null`, pero el tag
sigue listado (catálogo persistido).

### `GET /browse?plc=<id>`
Árbol por PLC y Data Block: `{"plcs":[{"plc":"…","data_blocks":{"DB1":[{"name","full_name","node_id","type"}]}}]}`.

---

## Siemens (previo al alta)

### `POST /siemens/identificar`
`{"host":"192.168.0.10","rack":0,"slot":null,"timeout_ms":2500}` (slot vacío = prueba 1, 2 y 0).
```json
{"ok":true,"modelo":"CPU 1214C DC/DC/Rly","familia":"S7-1200","nombre":"PLC_1","serie":"S C-…",
 "estado":"Run","rack":0,"slot":1,"sin_identidad":false,"opcua":false,"s7comm":true,
 "transporte_sugerido":"s7comm","mensaje":"… es un S7-1200 y no responde en el 4840: …"}
```
Un S7-1200 responde por el 102 pero a menudo **no publica su modelo**
(`sin_identidad: true`); se asume familia S7-1200. 502 si no responde por
ninguno de los dos puertos.

### `POST /siemens/sondear-dbs`
`{"host":"…","rack":0,"slot":1,"dbs":[1,2,3]}` → `{"dbs":{"1":36,"3":120}}`.
Qué DB existen y de qué tamaño (los optimizados no aparecen). Vacío = 1..40.

### `POST /siemens/importar`
```json
{"host":"192.168.0.20","rack":0,"slot":1,
 "fuentes":[{"nombre":"Data_block_1.db","contenido":"DATA_BLOCK \"Data_block_1\" …"},
            {"nombre":"UDT_Analog.udt","contenido":"TYPE \"UDT_Analog\" …"}]}
```
```json
{"ok":true,
 "bloques":[{"nombre":"Data_block_1","clase":"global","optimizado":false,"tamano":36,"db":1,"db_como":"nombre",
             "tags":[{"nombre":"marcha","offset":0,"bit":0,"tipo":"BOOL","longitud":0,"linea":"marcha;DB1;0.0;BOOL"},…],
             "s7_tags":"marcha;DB1;0.0;BOOL\ntemperatura;DB1;2;REAL\n…","avisos":[]}],
 "dbs_plc":{"1":36},"avisos":[],
 "s7_tags":"marcha;DB1;0.0;BOOL\ntemperatura;DB1;2;REAL\n…"}
```
`s7_tags` (global, con todos los bloques emparejados y no optimizados) se
manda tal cual a `POST /plcs`. `db_como`: `nombre` (el nombre decía el
número y existe), `tamaño` (único DB con ese tamaño), `nombre (sin sondear)`
o vacío (elegir a mano). El `contenido` puede ser también las filas del
editor del DB copiadas de TIA (Ctrl+A, Ctrl+C); como no traen el número de
DB, se indica en `db` (`{"nombre":"Bloque de datos_2","db":11,"contenido":"…"}`)
o entre corchetes en el nombre (`"Bloque de datos_2 [DB11]"`) → `db_como`:
`indicado`. Si la tabla no trae columna *Offset* el DB es de acceso
optimizado: se avisa y los offsets son los que tendrá en acceso estándar.
La respuesta incluye además `dbs` (nombre simbólico → número de DB) y
`variables` (cuántas líneas lleva `s7_tags`).

### `POST /siemens/importar-archivo`
Lo mismo subiendo ficheros (multipart, campo `fichero`, uno o varios; campos
opcionales `host`, `rack`, `slot`): el **PDF que imprime TIA** con los DB de
un PLC —salen todos de una vez, cada uno con su número— o las fuentes
`.db` / `.udt` / `.scl`.
```bash
curl -X POST http://NAS:8000/siemens/importar-archivo -F "fichero=@dbs_PLC.pdf"
```
```json
{"ok":true,"variables":412,
 "dbs":{"Bloque de datos_1":1,"Bloque de datos_2":11,"DB_DATA":100,"DB_TOT_TURNO1":101,"…":0},
 "bloques":[{"nombre":"DB_DATA","db":100,"db_como":"indicado","tamano":76,"s7_tags":"…","avisos":["Este DB tiene ACCESO OPTIMIZADO…"]}],
 "s7_tags":"VELOCIDAD_POSIZ;DB1;0;INT\n…"}
```

### `POST /siemens/validar-tags`
`{"s7_tags":"…"}` → `{"ok":true,"num_tags":2,"dbs":[1],"tags":[{"nombre","db","direccion","tipo","tipo_iec","bytes"}]}`
o `{"ok":false,"error":"Línea 3: …"}`.

---

## EtherNet/IP (previo al alta)

Para un PLC detrás de un gateway PROFIBUS DP ↔ EtherNet/IP. Detalle y puesta
en marcha en [`ETHERNETIP.md`](ETHERNETIP.md).

| Método | Ruta | Para qué |
|---|---|---|
| POST | `/ethernetip/identificar` | `{"host"}` → producto, fabricante, revisión, serie |
| POST | `/ethernetip/leer-assembly` | `{"host","instancia","orden_bytes"?}` → bloque en hex, por byte y como UINT/INT |
| POST | `/ethernetip/probar-conexion` | `{"host","enip":{…implícito…}}` → abre la conexión de E/S, espera un paquete y cierra |
| POST | `/ethernetip/validar-tags` | `{"enip_tags","enip"?}` → tags interpretados y bytes necesarios |

## Escritura

Ver `docs/ESCRITURA.md` para el modelo de seguridad.

### `GET /escritura/candidatos?plc_id=<id>`
Tags del PLC cuyo tipo admite escritura, con `habilitado`, `minimo`, `maximo`.

### `GET /escritura/permitidos?plc_id=`
Lista blanca actual.

### `PUT /escritura/permitidos`
`{"plc_id":"Linea1","tag":"DB1.setpoint","minimo":0,"maximo":90,"descripcion":"Consigna"}`
→ `{"ok":true,"tag":{…,"habilitado_por":"hugo","habilitado_en":"…"}}`.
Se comprueba contra el PLC real (404 si el tag no existe, 400 si su tipo no
se puede escribir o `minimo > maximo`).

### `DELETE /escritura/permitidos/{plc_id}/{tag}`

### `POST /escritura`
```json
{"escrituras":[{"plc_id":"Linea1","tag":"DB1.setpoint","valor":65},
               {"plc_id":"Linea1","tag":"DB1.marcha","valor":true}]}
```
```json
{"ok":true,"escrituras":2,"usuario":"hugo","timestamp":"…",
 "resultados":[{"plc_id":"Linea1","tag":"DB1.setpoint","solicitado":65,"escrito":65.0,"confirmado":65.0,
                "data_type":"REAL","anterior":50.0,"coincide":true,"ok":true}, …]}
```
Si un tag del lote falla al escribir (200 con `ok:false`):
`{"ok":false,"fallo_en":"DB1.marcha","motivo":"…","revertidos":["DB1.setpoint"],"sin_revertir":[],"resultados":[…]}`.
Si falla la validación previa, no se escribe nada y responde 400/403/404/409.

---

## Planta y catálogo

El modelo de planta (líneas → máquinas → widgets → campos, estado EN MARCHA /
DETENIDA / SIN COMUNICACIÓN / SIN ORIGEN, turnos, conversiones) tiene su
propio documento: [`PLANTA.md`](PLANTA.md). Rutas: `GET/PUT /planta`,
`GET /planta/resumen`, `GET /planta/estado[/{maquina}]`, `GET /planta/maquinas`,
`GET /planta/plcs`, `PUT /planta/plcs/{nombre}`, `POST /planta/plcs/alta`,
`POST /planta/importar-excel`, `POST /planta/historizar`,
`POST /planta/sincronizar-bd`. El catálogo en la base de datos (`/maquinas`,
`/maquinas/{codigo}/variables`) está en [`API_DB.md`](API_DB.md).

## WebSocket `/ws`

`ws://host:8000/ws?plc=<id>&api_key=<k>&usuario=<nombre>` (todos opcionales).

**Servidor → cliente**

| Mensaje | Cuándo | Forma |
|---|---|---|
| `snapshot` | al conectar; al agregar/conectar/reconectar un PLC; al pedirlo | `{"type":"snapshot","timestamp","plcs":{id:{nombre,transporte,endpoint,estado,conectado,modelo,modo_lectura,sampling_interval_ms,publishing_interval_ms}},"tags":{"id\|tag":{plc,tag,value,type,timestamp,source_ts,server_ts,delta_ms}}}` |
| cambio de valor | cada cambio en el PLC | `{"timestamp","plc","tag","value","type","source_ts","server_ts","delta_ms"}` — **si trae `tag` es dato** |
| `status` | cambia el estado de un PLC | `{"type":"status","plc","status":"conectado"\|"reconectando","error"?}` |
| `plc_removed` | alguien quitó un PLC | `{"type":"plc_removed","plc_removed":"id"}` |
| `presence` | entra/sale un cliente | `{"type":"presence","usuarios":[{"usuario"}],"num_clientes"}` |
| `planta` | cada `parametros.intervalo_ws_ms` (1 s) mientras haya clientes | lo mismo que `GET /planta/estado`: `{"type":"planta","contadores","turno_planta","indicadores":[…],"lineas":[{"maquinas":[{"codigo","estado","grupos":[…]}]}]}` (ver `docs/PLANTA.md`) |
| `pong` | respuesta a `ping` | `{"tipo":"pong","id"}` |
| `write.result` | respuesta a `write` | `{"tipo":"write.result","id","ok",…igual que POST /escritura…}` o `{"ok":false,"codigo":"denegado"\|"invalido"\|"no_existe"\|"sin_conexion"\|"no_autorizado"\|"error","error":"…"}` |

Con `?plc=<id>` el cliente solo recibe los mensajes de ese PLC (los de
control sin campo `plc` llegan a todos). El cliente debe reemplazar su
lista entera de tags en cada `snapshot` y aplicar los cambios sueltos
sobre ella. `type` en un cambio de valor es el **tipo de dato**, no el
tipo de mensaje.

**Cliente → servidor** (JSON; cualquier otra cosa se ignora)

```json
{"tipo":"ping","id":1}
{"tipo":"snapshot"}
{"tipo":"write","id":"w1","plc_id":"Linea1","tag":"DB1.setpoint","valor":65}
{"tipo":"write","id":"w2","escrituras":[{"plc_id":"Linea1","tag":"DB1.setpoint","valor":65}, …]}
```

Ejemplo mínimo desde un navegador:
```js
const ws = new WebSocket("ws://localhost:8000/ws?usuario=ana");
ws.onmessage = (e) => { const m = JSON.parse(e.data); if (m.tag) console.log(m.plc, m.tag, m.value); };
```

---

## Novedades de la v1.7.0

La base de datos pasa de SQL Server a **PostgreSQL**. Ningún endpoint ni campo
cambia; lo único visible desde la API:

* `POST /db/conexion`: por defecto `port: 5432` y `usuario: "psi_top"`;
  `version_servidor` dice `PostgreSQL 16…`.
* `GET /historico → almacenamiento`: `limite_mb` y `pct_limite` son `null`
  (no hay tope de 10 GB) y aparecen `filas_estimadas` y `bytes`;
  `retencion.bytes_por_fila` es lo que ocupa una lectura.
* Los errores de datos (`409`, `400`) traen el mensaje de PostgreSQL.

Instalación, migración de los datos y operación: [`POSTGRES.md`](POSTGRES.md).

---

## Novedades de la v1.6.0

Todo lo anterior sigue igual (mismos nombres y campos). Endpoints nuevos, cada
uno con una respuesta real; la explicación de cada campo está en
[`HISTORICO.md`](HISTORICO.md) (secciones 6 a 8) y [`PLANTA.md`](PLANTA.md)
(sección 7), y las respuestas completas en `docs/ejemplos/*.json`.

Fechas: hora local sin zona (`2026-12-02T06:00:00`), en la entrada y en la
salida. Sin base de datos, las consultas responden `503`.

| Método | Ruta | Para qué |
|---|---|---|
| GET | `/historico/serie` | puntos ya reducidos para las gráficas (`promedio` · `ultimo` · `cambios`) |
| GET | `/historico/resumen` | horas, disponibilidad, paradas, velocidad y producción por máquina |
| GET | `/historico/produccion-diaria` | metros por día |
| GET | `/historico/horas-turno` | horas en marcha / detenida por turno |
| GET | `/historico/paradas` | cada parada con su duración y turno |
| GET | `/historico` | (ampliado) + `automatico`, `retencion`, `almacenamiento` |
| PUT | `/historico/automatico` | historización automática del modelo: activar y cadencia por clase |
| GET | `/historico/automatico/tags` | qué guarda sola y cada cuánto |
| PUT | `/historico/retencion` | días que se conservan y tope de tamaño |
| POST | `/historico/purgar` | aplicar la retención ahora |
| GET | `/historico/almacenamiento` | filas y MB, al momento |
| GET | `/planta/historizar` | con qué máquina/variable guarda el modelo cada tag (solo lectura) |
| GET | `/planta/estado/{maquina}` | (ampliado) `turno.inicio`, `turno.fin`, cálculos que salían «pendiente» |
| POST | `/usuarios/verificar` | (ampliado) + `token`, `token_tipo`, `expira`, `expira_en_s` |
| GET | `/usuarios/yo` | el usuario del token |

### `GET /historico/serie`

`maquina` y `variable` repetibles · `desde` · `hasta` · `puntos` (600; máx. 2000)
· `agregacion` = `promedio` | `ultimo` | `cambios`.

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
   "puntos": [{"t": "2026-12-01T06:00:00", "valor": 11.2426, "min": 11.0, "max": 11.755, "n": 60}, …],
   "motivo": null
  },
  …
 ]
}
```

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
    …
   ],
   "ultima_lectura": "2026-12-01T20:00:00",
   "truncado": false,
   "motivo": null
  }
 ]
}
```

### `GET /historico/resumen`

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
 …
]
```

### `GET /historico` · `PUT /historico/automatico` · `PUT /historico/retencion`

Las tres secciones nuevas de `GET /historico` (el resto de claves, como antes):

```
GET /historico
```
```json
{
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

```
PUT /historico/automatico   {"clases": {"velocidad": {"intervalo_s": 10}}, "variables": {"horometro": {"intervalo_s": 300}}}
PUT /historico/retencion    {"dias": 180, "tamano_max_mb": 7000}
```
Los dos devuelven el mismo cuerpo que `GET /historico`.

### `GET /historico/automatico/tags`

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
  …
 ]
}
```

### `POST /historico/purgar` · `GET /historico/almacenamiento`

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

### `GET /planta/historizar`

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
  …
 ]
}
```

### `GET /planta/estado/{maquina}` — lo añadido

```
GET /planta/estado/I1A   →  maquina.turno
```
```json
{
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
```
