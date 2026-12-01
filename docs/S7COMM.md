# Siemens por S7comm (`S7CommDriver`)

Transporte para los PLC que **no tienen servidor OPC UA**: **S7-1200**
con firmware < 4.4 (o ≥ 4.4 sin activarlo/licenciarlo), **S7-300/400**,
**ET 200SP CPU**. También sirve para un S7-1500 si no se quiere abrir el
4840. Protocolo S7comm (ISO-on-TCP, puerto **102**) con `python-snap7` 3.x,
que trae la librería nativa dentro del wheel (no hay DLL que instalar).

## Preparar el PLC en TIA Portal

Sin esto el PLC conecta pero **no lee nada** (y el error que da el PLC es
críptico: *Address out of range* / *Item not available*):

1. **PUT/GET**: Propiedades de la CPU → *Protección y seguridad* →
   *Mecanismos de conexión* → ☑ *Permitir acceso vía comunicación PUT/GET
   desde el interlocutor remoto*. (En un S7-1200 V3.x no existe: está
   siempre abierto. En S7-300/400 tampoco hace falta.)
2. **Acceso estándar en cada DB** que se vaya a leer: Propiedades del DB →
   *Atributos* → ☐ *Acceso optimizado al bloque* **desmarcado**. Un DB
   optimizado no tiene direcciones absolutas y S7comm no puede leerlo.
3. **Compilar y cargar**. Tras compilar, la columna *Offset* del editor del
   DB muestra la dirección de cada variable: eso es lo que necesita la lista
   de tags (o déjaselo calcular a `/siemens/importar`).

Rack/slot: **0/1** en S7-1200 y S7-1500, **0/2** en S7-300 (el slot de la
CPU en el bastidor), 0/0 ó 0/3 en algunos S7-400. `/siemens/identificar`
sin `slot` prueba 1, 2 y 0.

## La lista de tags (`s7_tags`)

S7comm lee bytes por dirección absoluta: **no sabe nombres ni tipos**. Por
eso cada PLC S7comm lleva su lista, una línea por tag:

```
nombre;DB;offset;TIPO
temperatura;DB1;0;REAL
marcha;DB1;4.0;BOOL            ← BOOL lleva byte.bit
paro;DB1;4.1;BOOL
contador;DB1;6;DINT
texto;DB1;10;STRING[20]        ← STRING con longitud máxima
velocidad;DB1.DBW32;INT        ← también vale la dirección absoluta
estado;%DB6.DBW10;INT          ← con el % de TIA, igual
turno1_ini;DB5;8;TIME_OF_DAY   ← hora del día (TOD): se entrega "06:00:00"
vel_alim;%MD202;REAL           ← MARCAS (área M): MD/MW/MB + offset
marcha_m;M10.1;BOOL            ← bit de marca
entrada;IW64;INT               ← entradas (I o E) y salidas (Q o A)
salida;Q0.0;BOOL
# las líneas con # se ignoran
```

Separador `;` o `,`. Tipos: `BOOL BYTE CHAR SINT USINT WORD INT UINT DWORD
DINT UDINT REAL TIME TIME_OF_DAY (TOD) DATE LWORD LINT ULINT LREAL
STRING[n]`. `TIME` se expone como `DINT` (ms). `TIME_OF_DAY` se entrega
como texto `HH:MM:SS` (con `.mmm` si hay milisegundos) y se escribe con
`"HH:MM"`, `"HH:MM:SS"` o milisegundos; `DATE` como `AAAA-MM-DD`. `DTL`,
`DATE_AND_TIME`, `WSTRING` no se soportan como valor (el importador reserva
su espacio y avisa).

Áreas: `DB` (lo normal), `M` marcas, `I`/`E` entradas, `Q`/`A` salidas.
Cada área se lee en bloque igual que un DB (una petición del primer al
último byte usado). Un `REAL` en `%MD202` (variable global de TIA sin copia
en DB) se lee tal cual; no hace falta tocar el programa del PLC.

Validar antes del alta: `POST /siemens/validar-tags`. El error lleva el
número de línea.

El `full_name` del tag queda `DB<n>.<nombre>` (ej. `DB1.temperatura`) o
`M.<nombre>` / `I.<nombre>` / `Q.<nombre>` para las otras áreas, y el
`node_id` es la dirección absoluta (`DB1.DBD0`, `DB1.DBX4.0`, `MD202`,
`M10.1`, `IW64`).

### Calcular la lista desde TIA (recomendado)

Copiar offsets a mano es la fuente de errores número uno. Dos caminos:

**A) Fuentes de bloque.** En TIA, selecciona los DB (y los UDT/FB que usen)
→ clic derecho → *Generar fuente a partir de bloques* (`.db`, `.udt`,
`.scl`). Manda el texto a `POST /siemens/importar`:

```json
{"host":"192.168.0.20","rack":0,"slot":1,
 "fuentes":[{"nombre":"Data_block_1.db","contenido":"…"},{"nombre":"UDT_Analog.udt","contenido":"…"}]}
```

El backend recalcula los offsets con las reglas de un DB de acceso estándar
(las mismas que aplica TIA):

* `BOOL` ocupa un bit; los BOOL consecutivos se empaquetan en un byte.
* 1 byte (`BYTE CHAR SINT USINT`) → siguiente byte libre.
* ≥ 2 bytes (`INT REAL DINT LREAL`…) → empieza en byte **par**.
* `STRING[n]` → n + 2 bytes, empieza en byte par.
* `ARRAY` y `STRUCT`/UDT → empiezan en par y rellenan hasta par al acabar;
  `ARRAY of BOOL` empaqueta bits.
* El DB entero termina en byte par.

Y si llega `host`, **sondea el PLC** (`db_read` de 1 byte + búsqueda binaria
del tamaño) para saber qué DB existen y emparejar cada bloque con su
número: por el nombre (`Data_block_1` → DB1) o por tamaño único. Un DB con
`S7_Optimized_Access := 'TRUE'` sale marcado y no se incluye en `s7_tags`.

**B) Tabla pegada.** En el editor del DB: Ctrl+A, Ctrl+C, y pega el texto
como `contenido` (con o sin cabecera). Si la columna *Offset* trae números
se usan tal cual; si no (DB sin compilar), se calculan.

Las filas pegadas no dicen qué número de DB son: ponlo en `db`, o deja en
`nombre` el texto del árbol de TIA, que lo lleva entre corchetes:

```json
{"host":"172.16.50.12","slot":1,"fuentes":[
  {"nombre":"Bloque de datos_1 [DB1]","contenido":"…filas pegadas…"},
  {"nombre":"Bloque de datos_2","db":11,"contenido":"…"}]}
```

(El nombre y el número no tienen por qué coincidir: «Bloque de datos_2»
puede ser el DB11.) Varios DB a la vez: una fuente por DB; el `s7_tags` de
la respuesta los trae todos juntos.

Si la tabla **no trae columna Offset** —detrás del tipo viene directamente
el *Start value*— el DB tiene **acceso optimizado**: la respuesta lo avisa,
calcula los offsets que tendrá cuando se pase a acceso estándar, y hasta
entonces S7comm no puede leerlo. Otra pista inequívoca: en un DB optimizado
el *Retain* se marca variable por variable; en uno estándar, todo o nada.

**C) El PDF que imprime TIA, con todos los DB de una vez.** Es lo más
cómodo cuando el PLC tiene muchos DB: en el árbol del proyecto selecciona
los DB (Ctrl+clic) → clic derecho → *Imprimir* → impresora *Microsoft Print
to PDF* (documentar *Todo*, para que salgan las tablas). Sube el PDF:

```bash
curl -X POST http://NAS:8000/siemens/importar-archivo -F "fichero=@dbs_PLC.pdf"
# opcional: -F "host=172.16.50.12" -F "slot=1"  → además comprueba qué DB deja leer el PLC
```

Del documento se saca cada DB con su **número** (`DB_DATA [DB100]`), se
recomponen los nombres y tipos partidos en dos líneas, y los `Array` y
`DTL` desplegados no se duplican. La respuesta trae:

* `s7_tags` — todas las variables de todos los DB, para `POST /plcs`;
* `dbs` — `{"DB_DATA": 100, "Bloque de datos_2": 11, …}`, el mapa nombre
  simbólico → número que necesita el modelo de planta
  (`PUT /planta/plcs/{nombre}`);
* por bloque, los avisos (p. ej. que tiene acceso optimizado).

El mismo endpoint admite también las fuentes `.db` / `.udt` / `.scl` como
ficheros (`-F "fichero=@a.db" -F "fichero=@b.udt"`), sin tener que meter su
texto en un JSON.

Un `DTL` se publica desplegado (`FEC_HOR_PLC.YEAR`, `.MONTH`, `.DAY`,
`.WEEKDAY`, `.HOUR`, `.MINUTE`, `.SECOND`, `.NANOSECOND`), y un
`Time_Of_Day` como `TIME_OF_DAY` (`"06:00:00"`).

Si el DB es de **acceso estándar** (todos los de un S7-300), el PDF trae la
columna *Offset* y se usan esas direcciones tal cual. Los `Struct` anidados
se reconocen por la sangría (`Static_0.Static_7`), y los `Array` de dos
dimensiones salen con sus índices de TIA (`MATRIZ[1,2]`).

**Todos los PLC de una vez.** `tools/plcs_tia.py` hace esto mismo con una
carpeta de PDF (uno por PLC, con el nombre y la IP en el nombre del fichero:
`I2A-PLC_172.16.50.22.pdf`) y deja en `docs/planta/` el cuerpo del alta y el
del modelo de planta de cada uno:

```bash
python tools/plcs_tia.py generar "D:\Proyecto_psi\plc_tops"   # PDF → docs/planta/<PLC>_*.json
python tools/plcs_tia.py aplicar                               # → modelo de planta inicial
python tools/plcs_tia.py cargar --url http://SERVIDOR:8000 --api-key CLAVE --alta   # → backend en marcha
```

Así están hechos los 12 PLC de PSI TOPS (`docs/planta/README.md`). Cuando en
TIA se cambie un DB (o se le quite el acceso optimizado), se vuelve a
imprimir su PDF y se repiten los tres pasos.

La respuesta trae `s7_tags` listo para `POST /plcs`.

**DB que el PLC no deja leer.** Si al conectar no se deja leer **ningún** DB
(PUT/GET cerrado, todos optimizados), el PLC queda sin conectar y
`ultimo_error` dice qué marcar en TIA. Si solo fallan **algunos**, el PLC
conecta y lee los demás; los rechazados aparecen en el campo `aviso` de
`GET /plcs` y `GET /health` («El PLC no deja leer DB11, DB23…»), sus tags
quedan sin valor y se reintentan solos cada 30 s: en cuanto se carga el DB
corregido en el PLC empiezan a llegar, sin tocar el backend. Así se puede ir
quitando el acceso optimizado DB a DB.

**Nombres repetidos.** El tag se publica como `<bloque>.<nombre>`
(`DB101.PORCENTAJE_ON`), así que el mismo nombre puede estar en varios DB
del mismo PLC; lo que no puede es repetirse dentro de un DB.
El nombre admite espacios en medio, como TIA (`HOROMETRO TOTAL;DB100;40;REAL`),
y comas entre corchetes (`MATRIZ[1,2];DB8;2;INT`).

## Qué hace el driver

| Paso | Detalle |
|---|---|
| Conectar | `snap7.client.Client().connect(host, rack, slot, puerto)` con `PingTimeout`/`RecvTimeout` = `PLC_S7_CONNECT_TIMEOUT`; con `tsap_remoto` se abre la conexión ISO-on-TCP con esos TSAP (pasarelas). Lee el modelo con `get_cpu_info` (SZL); un S7-1200 suele no responderlo. |
| «Browse» | Parsea `s7_tags`, construye el catálogo y hace **una lectura de prueba**: si un DB es optimizado o PUT/GET está cerrado, el alta falla con un mensaje que dice qué marcar en TIA, en vez de dejar un PLC «conectado» sin datos. |
| Lectura | Por cada área+DB (`DB5`, `M`, `I`, `Q`), **una sola `read_area`** del primer al último byte usado por sus tags, y se decodifica cada tag del búfer (big-endian, `struct`). Independiente de `snap7.util`. |
| Tiempo real | **Polling** cada `PLC_S7_POLL_INTERVAL_MS` (mín. 50). Solo se emite lo que cambia respecto al último valor. `source_ts` = hora de lectura. Tres fallos seguidos → se da la conexión por caída y el supervisor reconecta. |
| Hilos | snap7 es síncrono: cada llamada va al executor con un lock por driver. |
| Escritura | `convertir(valor, tipo)` → `write_area` de los bytes del tag. Un `BOOL` hace lectura-modificación-escritura de su byte (los bits vecinos no se tocan). `STRING` escribe `[máx][len][chars]` truncando a la longitud. Luego **relee**. |
| Identificar | `identificar(host, rack, slot)`: conecta como OP (no ocupa la conexión PG de TIA), SZL → modelo, nombre, serie, estado RUN/STOP. Funciona sin PUT/GET ni DBs estándar. |

## S7-300 por PROFIBUS/MPI: pasarelas, puerto y TSAP

Desde el backend solo hay Ethernet. Un S7-300 que cuelga de PROFIBUS (o
MPI) se alcanza de tres maneras, de mejor a peor:

1. **La CPU tiene puerto Ethernet** (`CPU 31x-2 PN/DP`) o hay un **CP343-1**
   en el bastidor: alta normal con `slot` 2 (CPU) y, si es por CP, el slot
   del CP. Mira el nº de referencia de la CPU en TIA antes de comprar nada.
2. **Pasarela PROFIBUS/MPI → Ethernet** de terceros (Helmholz NETLink PRO
   Compact, Process-Informatik S7-LAN, Deltalogic ACCON-NetLink-PRO…). Se
   enchufa al conector DP, recibe una IP y habla S7comm. Una sola sirve
   para todos los participantes del bus. Cómo se elige el destino depende
   del modelo:
   * **Por rack/slot**: la pasarela interpreta el `slot` como dirección del
     bus (NETLink: rack 0, slot = dirección MPI/DP). Alta:
     `{"host": "IP_PASARELA", "transporte": "s7comm", "rack": 0, "slot": 10, "plc_id": "R3A-PLC", ...}`
     y otro PLC con `slot: 11` para la segunda CPU. El `plc_id` hay que
     darlo explícito porque las dos comparten IP.
   * **Por TSAP**: la pasarela documenta un TSAP remoto por destino (p. ej.
     `0302` = conexión OP, rack 0, slot 2; algunos usan `1001`, `1002`…).
     Alta con `"tsap_local": "0100", "tsap_remoto": "0302"`. Con TSAP
     explícito el rack/slot no se usa para la conexión (sí se guarda).
   * **Puerto distinto del 102**: `"host": "s7://IP_PASARELA:1102/0/2"` o
     `"puerto": 1102`. El puerto queda en el endpoint (`s7://host:1102/0/2`).
3. **IE/PB Link PN IO** de Siemens: funciona con STEP 7/HMI porque usa
   *S7 routing*, que snap7 **no** implementa. Evítalo para este backend.

Alternativa sin pasarela: que un S7-1200 con un CM 1243-5 (maestro DP) copie
los pocos datos del S7-300 a un DB propio y el backend los lea del 1200.

En S7-300 las direcciones ya son absolutas (`%DB6.DBW10`, `%DB100.DBD242`):
no hay DBs optimizados ni nada que marcar en TIA, salvo PUT/GET si la CPU
es reciente.

## Rendimiento y límites

* PDU del S7-1200: 240 bytes; S7-300: 240; S7-1500: 480–960. snap7 trocea
  automáticamente un `db_read` mayor, pero cada trozo es un viaje: para un
  DB de 2 KB a 250 ms de polling en un S7-1200, cuenta ~9 peticiones por
  ciclo. Agrupa los tags en pocos DB y no incluyas los que no necesitas.
* Un S7-1200 admite pocas conexiones simultáneas (8 en total con HMI y
  PG): este backend usa UNA por PLC.
* `PLC_S7_POLL_INTERVAL_MS` por debajo de 100 ms rara vez aporta: el ciclo
  de scan del PLC y la latencia Ethernet mandan.

## Problemas frecuentes

| Síntoma | Causa probable | Qué hacer |
|---|---|---|
| `No se pudo abrir S7comm… Connection refused` | IP/slot incorrectos, firewall en el 102 | Ping; `/siemens/identificar`; slot 1 (1200/1500) o 2 (300) |
| Conecta a la pasarela pero `no se pueden leer los DB` | La pasarela no sabe a qué CPU del bus ir | `slot` = dirección DP/MPI de la CPU, o el `tsap_remoto` que indique su manual |
| `TSAP 'xx' no válido` al dar de alta | Formato | 4 dígitos hex: `0100`, `0302` |
| `Conectado… pero no se pueden leer los DB` | DB optimizado o PUT/GET cerrado | Pasos 1-2 de TIA; compilar y cargar |
| Valores absurdos (números enormes, booleanos cambiados) | Offsets o tipos equivocados | Recalcular con `/siemens/importar`; comparar con la columna Offset de TIA |
| `Línea N: …` al dar de alta | Sintaxis de `s7_tags` | `/siemens/validar-tags` |
| STRING sale vacío o cortado | Longitud declarada distinta a la del DB | Usa la misma `STRING[n]` que en TIA |
| Modelo vacío en `/health` | S7-1200 no publica SZL | Normal; la familia se asume S7-1200 |
| Lee bien y de repente «reconectando» | Otro cliente agotó las conexiones del 1200, o cable | El supervisor reintenta con backoff; mira `ultimo_error` |
| Escritura rechazada | PUT/GET cerrado, DB optimizado, o el programa sobrescribe la variable cada ciclo | `coincide:false` en la respuesta delata lo último |
