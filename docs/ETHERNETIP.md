# EtherNet/IP: PLC detrás de un gateway PROFIBUS DP ↔ EtherNet/IP

Tercer transporte del backend (`transporte: "ethernetip"`), junto a `opcua`
y `s7comm`, que no cambian. Sirve para un S7-300 (o cualquier equipo) al que
no se llega por Ethernet directamente sino a través de un **gateway** que
convierte PROFIBUS DP en EtherNet/IP:

```
S7-300 ──PROFIBUS DP──► gateway ──EtherNet/IP──► backend      ENTRADA  (área IN)   lo que el PLC envía
S7-300 ◄──PROFIBUS DP── gateway ◄──EtherNet/IP── backend      SALIDA   (área OUT)  lo que la PC envía
```

## 1. Qué se puede leer (y qué no)

Por EtherNet/IP **no viajan variables, viajan bytes**. El programa del PLC
reserva un área de intercambio con el gateway (hoy: 4 números UInt de PLC a
PC y 4 de PC a PLC, 8 bytes por sentido) y eso es todo lo que existe para el
backend. No hay DBs, nombres ni descubrimiento:

* Lo que no esté copiado a esa área **no se puede leer**. Si hace falta un
  dato más, quien programa el PLC lo añade al área (y amplía el tamaño en el
  gateway).
* Qué es cada byte lo dice el programa del PLC. Aquí se declara con una
  lista de tags, igual que en S7comm pero con posiciones dentro del bloque.
* Un REAL ocupa 4 bytes. Con 8 bytes caben 4 UInt, o 2 REAL, o 1 REAL + 2
  UInt… Es habitual mandar los decimales escalados (velocidad × 10 como
  UInt) y deshacerlo con el factor del tag.

## 2. Datos que hay que pedir a quien configuró el gateway

| Dato | Para qué | Ejemplo |
|---|---|---|
| IP del gateway | `host` | `192.168.0.50` |
| Instancia de assembly de **entrada** (lo que el gateway produce, T→O) | `enip.entrada` | `100` |
| Instancia de assembly de **salida** (lo que el gateway consume, O→T) | `enip.salida` | `150` |
| Instancia de **configuración** (solo modo implícito) | `enip.config` | `1`, `151`… |
| Instancia de **latido** Input Only / Listen Only (si no queremos enviar salidas) | `enip.latido` | `152`, `3`… |
| Tamaño en bytes de cada bloque | `enip.tam_entrada`, `enip.tam_salida` | `8` y `8` |
| Mapa del bloque: qué es cada posición, tipo y escala | `enip_tags` | UInt 0 = estado… |
| ¿Hay ya otro scanner conectado al gateway? | elegir `conexion` | — |

Las instancias y tamaños vienen en el manual del gateway o en su archivo
EDS. Con el equipo delante se pueden comprobar sin dar nada de alta (§4).

## 3. Los dos modos de lectura

| | `explicito` (por defecto) | `implicito` |
|---|---|---|
| Cómo | El backend pregunta el bloque cada `PLC_ENIP_POLL_INTERVAL_MS` (500 ms) por TCP 44818 | Conexión de E/S: el gateway envía el bloque cada `rpi_ms` por **UDP 2222** |
| El backend es | un cliente más | el **scanner** |
| Puertos | 44818/TCP saliente | 44818/TCP saliente + **2222/UDP entrante** |
| Escritura (OUT) | Reescribe el assembly de salida entero (algunos gateways no lo permiten) | Va en el paquete cíclico (`exclusive_owner`) |
| Cuándo usarlo | Para empezar y para solo leer, si el gateway lo permite | Si el gateway solo entrega datos a un scanner, o si hay que escribir y por explícito lo rechaza |

En modo implícito, `conexion` decide quién manda las salidas:

* `exclusive_owner` — el backend es el dueño: **envía el bloque de salida
  continuamente** (ceros hasta que se escriba algo). Solo puede haber un
  dueño por gateway. El programa del PLC debe tolerar recibir ceros al
  arrancar el backend.
* `input_only` — solo recibimos; hacia el gateway va un latido vacío. Hace
  falta `latido` (instancia de heartbeat). No se puede escribir.
* `listen_only` — como el anterior, pero exige que ya haya otro scanner
  conectado (nos "colgamos" de su conexión).

Si la conexión no encaja, el error dice qué parámetro rechaza el gateway
(instancia de entrada o salida inexistente, tamaño O→T o T→O incorrecto, otro
scanner ya es dueño, RPI no soportado…).

## 4. Puesta en marcha paso a paso

Todo con `X-API-Key` si está configurada. `NAS` = IP y puerto del backend.

**1) ¿Responde el gateway?**
```bash
curl -X POST http://NAS:8000/ethernetip/identificar -H "Content-Type: application/json" \
     -d '{"host":"192.168.0.50"}'
# → {"ok":true,"producto":"…","fabricante_id":…,"revision":"1.5","serie":"…"}
```

**2) Ver el bloque crudo** (pídele al compañero que ponga un valor conocido,
p. ej. 4660 = 0x1234 en el primer UInt):
```bash
curl -X POST http://NAS:8000/ethernetip/leer-assembly -H "Content-Type: application/json" \
     -d '{"host":"192.168.0.50","instancia":100}'
# → {"bytes":8,"hex":"12 34 01 63 04 B1 00 05","uint16":[4660,355,1201,5],
#    "uint16_segun_orden":{"big":[4660,…],"little":[13330,…],…}}
```
Si `uint16` muestra 4660 con `big`, el orden es el del S7 (lo normal). Si
aparece 13330, el gateway invierte los bytes: usa `"orden_bytes":"little"`.
Si este paso da error CIP, el gateway solo entrega datos por la conexión de
E/S: prueba el modo implícito:
```bash
curl -X POST http://NAS:8000/ethernetip/probar-conexion -H "Content-Type: application/json" -d '{
  "host":"192.168.0.50",
  "enip":{"modo":"implicito","conexion":"exclusive_owner","entrada":100,"salida":150,"config":1,
          "tam_entrada":8,"tam_salida":8,"rpi_ms":100}}'
# → {"ok":true,"paquetes_recibidos":18,"uint16":[4660,355,1201,5],…}
```

**3) Dar de alta el gateway como un PLC más**
```bash
curl -X POST http://NAS:8000/plcs -H "Content-Type: application/json" -d '{
  "host": "192.168.0.50", "transporte": "ethernetip", "plc_id": "R3A-PLC", "nombre": "Gateway R3A",
  "enip_tags": "estado;IN;0;UINT\nvel_maquina;IN;2;UINT;0.1\nhorometro;IN;4;UINT\ncontador;IN;6;UINT\nconsigna_1;OUT;0;UINT",
  "enip": {"modo": "explicito", "entrada": 100, "salida": 150}}'
# → {"ok":true,"plc_id":"R3A-PLC","endpoint":"enip://192.168.0.50:44818","transporte":"ethernetip",…}
```
Para modo implícito, cambia `enip` por
`{"modo":"implicito","conexion":"exclusive_owner","entrada":100,"salida":150,"config":1,"tam_entrada":8,"tam_salida":8,"rpi_ms":100}`.
Cambiar después solo algunas opciones: `PUT /plcs/R3A-PLC {"enip":{"rpi_ms":200}}`
(las demás se conservan) o la lista: `PUT /plcs/R3A-PLC {"enip_tags":"…"}`.

**4) Consumir las variables**: exactamente igual que con cualquier otro PLC.
```bash
curl "http://NAS:8000/tags?plc=R3A-PLC"
# IN.estado 0 · IN.vel_maquina 39.9 · IN.horometro 1201 · IN.contador 8 · OUT.consigna_1 0
```
```js
const ws = new WebSocket("ws://NAS:8000/ws?plc=R3A-PLC");
ws.onmessage = (e) => { const m = JSON.parse(e.data); if (m.tag) console.log(m.tag, m.value); };
// {"plc":"R3A-PLC","tag":"IN.vel_maquina","value":39.9,"type":"REAL","timestamp":"…"}
```
Historizador, grabaciones, Excel, intervalos por variable
(`PUT /plcs/R3A-PLC/intervalos`) y `GET /health` funcionan sin cambios.

**5) Escribir** (solo tags `OUT`, con la lista blanca de siempre):
```bash
curl -X PUT  http://NAS:8000/escritura/permitidos -H "Content-Type: application/json" \
     -d '{"plc_id":"R3A-PLC","tag":"OUT.consigna_1","minimo":0,"maximo":3000}'
curl -X POST http://NAS:8000/escritura -H "Content-Type: application/json" \
     -d '{"escrituras":[{"plc_id":"R3A-PLC","tag":"OUT.consigna_1","valor":1500}]}'
```
Se cambia solo ese tag; el resto del bloque de salida se conserva. Un tag
`IN` no se puede escribir (es lo que envía el PLC).

## 5. La lista de tags (`enip_tags`)

Una línea por tag: `nombre;ÁREA;offset;TIPO[;factor]` (separador `;` o `,`;
`#` comenta).

```
estado;IN;0;UINT             2 bytes desde el byte 0 de la ENTRADA
vel_maquina;IN;2;UINT;0.1    con factor: valor leído × 0.1 (355 → 35.5); sale como REAL
temperatura;IN;4;REAL        4 bytes
marcha;IN;8.0;BOOL           bit 0 del byte 8
inicio_turno;IN;10;TOD       hora del día (TIME_OF_DAY) → "06:00:00"
nombre;IN;14;STRING[8]       8 bytes de texto ASCII
consigna;OUT;0;UINT          en la SALIDA (lo que envía la PC al PLC)
```

* Áreas: `IN` (o `ENTRADA`) = PLC → PC; `OUT` (o `SALIDA`) = PC → PLC.
* Tipos: `BOOL BYTE USINT SINT WORD UINT INT DWORD UDINT DINT REAL TIME
  TIME_OF_DAY (TOD) LWORD ULINT LINT LREAL STRING[n]`.
* El `full_name` queda `IN.<nombre>` / `OUT.<nombre>`; es el que se usa en
  `/tags`, el WebSocket, el historizador y el modelo de planta.
* Comprobar una lista antes del alta: `POST /ethernetip/validar-tags`
  (dice cuántos bytes hacen falta en cada bloque).

**Orden de bytes** (`enip.orden_bytes`), para un valor 0x12345678:

| Valor | Llega como | Cuándo |
|---|---|---|
| `big` (defecto) | `12 34 56 78` | S7 y gateway transparente: lo normal |
| `little` | `78 56 34 12` | el gateway invierte cada valor |
| `big_swap` | `56 78 12 34` | palabras de 16 bits cruzadas (REAL/DINT raros con UInt correctos) |
| `little_swap` | `34 12 78 56` | bytes cruzados dentro de cada palabra |

`enip.salto_entrada` salta N bytes al principio de la entrada si el gateway
antepone una cabecera de estado.

## 6. En el modelo de planta

El PLC lógico del S7-300 pasa a transporte `ethernetip`:
```bash
curl -X PUT http://NAS:8000/planta/plcs/R3A-PLC -H "Content-Type: application/json" -d '{
  "host":"192.168.0.50","plc_id":"R3A-PLC","transporte":"ethernetip",
  "enip_tags":"STATIC_2;IN;0;UINT\nSTATIC_17;IN;2;UINT;0.1\nSTATIC_3;IN;4;UINT",
  "enip":{"modo":"explicito","entrada":100,"salida":150}}'
curl -X POST http://NAS:8000/planta/plcs/alta -H "Content-Type: application/json" -d '{"solo":["R3A-PLC"]}'
```
Si los tags se llaman como el último tramo del tag del Excel (`DB6.STATIC_2`
→ `STATIC_2`), el modelo los enlaza solo y `GET /planta/estado` muestra
Rompedora 3A / 3B con estado, velocidad y horómetro. Si prefieres otros
nombres, pon `tag_backend: "IN.estado"` en la fuente del campo.

## 7. Red y Docker

* Explícito: basta salida al `44818/TCP` del gateway.
* Implícito: además el gateway **envía a la IP del backend, puerto UDP
  2222**. En Docker ese puerto tiene que estar publicado; el
  `docker-compose.yml` ya trae `"2222:2222/udp"`. En Windows, permitir UDP
  2222 de entrada en el firewall. Solo puede haber un scanner EtherNet/IP por
  máquina (el 2222 es único); varios gateways comparten el mismo socket.
* `PLC_ENIP_UDP_PUERTO` cambia el puerto local solo para pruebas con el
  simulador; los equipos reales envían al 2222.

## 8. Probar sin el gateway

```bash
python tools/simulador_enip.py                 # adaptador simulado: 4 UInt de entrada, 4 de salida
```
Imprime el cuerpo de `POST /plcs` listo para copiar. Si backend y simulador
corren en la misma máquina y quieres modo implícito, arranca el backend con
`PLC_ENIP_UDP_PUERTO=2223` (los dos no pueden abrir el 2222).

## 9. Problemas frecuentes

| Síntoma | Causa | Qué hacer |
|---|---|---|
| `no responde por EtherNet/IP` | IP, cable o firewall | ping; 44818/TCP abierto |
| `CIP 0x05: destino desconocido` al leer | esa instancia no existe | revisar `entrada` en el manual/EDS |
| `CIP 0x08` al leer el assembly | el gateway no da datos por mensajería explícita | usar `modo: implicito` |
| `tamaño T→O no válido` / `tamaño O→T no válido` | `tam_entrada` / `tam_salida` no coinciden con el gateway | poner los bytes exactos; si las salidas no llevan cabecera, `run_idle: false` |
| `conflicto de propiedad` | ya hay un scanner dueño | `conexion: input_only` o `listen_only` con `latido` |
| `combinación de instancias incoherente` | config / salida / entrada no forman una conexión | revisar las tres instancias y el tipo de conexión |
| Conecta pero `no llega ningún paquete por UDP 2222` | firewall o puerto sin publicar en Docker | abrir/publicar 2222/udp |
| Valores absurdos (256 en vez de 1) | orden de bytes | `orden_bytes: little`; para REAL raros, `big_swap` |
| El tag "cae fuera del bloque" | offset mayor que el área | revisar offsets o ampliar el área en el PLC y el gateway |
| El PLC ve ceros en lo que le envía la PC | el backend es dueño y nadie ha escrito aún | escribir las consignas, o `input_only` si solo se lee |
| Se desconecta cada pocos segundos (implícito) | RPI muy bajo para la red | subir `rpi_ms` (100–500) |

## 10. Qué hace por dentro

`app/drivers/enip_protocolo.py` implementa lo necesario de EtherNet/IP sin
librerías externas: sesión de encapsulación (RegisterSession, ListIdentity),
mensajería no conectada (SendRRData + Get/Set_Attribute_Single sobre el
objeto Assembly, clase 0x04, atributo 3), Forward_Open / Forward_Close al
Connection Manager y el intercambio cíclico de clase 1 por UDP con un único
socket compartido. `app/drivers/ethernetip_driver.py` es el `PlcDriver`: lista
de tags, codec con orden de bytes, lectura por grupos de intervalo, escritura
y vigilancia (si faltan paquetes más de RPI × 16, o tres lecturas seguidas,
se da por caído y el handler reconecta con backoff, como en los otros
drivers). Verificado contra OpENer (adaptador EtherNet/IP de referencia, de
código abierto) en los tres modos, y el simulador contra pycomm3.
