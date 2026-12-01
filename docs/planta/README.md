# PLC de PSI TOPS: variables y ficheros de alta

Sacado de los PDF que imprime TIA Portal con los DB de cada PLC
(`python tools/plcs_tia.py generar <carpeta de PDF>`). Por cada PLC:

* `<PLC>_planta.json` — cuerpo de `PUT /planta/plcs/<PLC>`: transporte, rack,
  slot, mapa `dbs` (nombre simbólico del DB → número) y la lista `s7_tags`
  con **todas** las variables de sus DB.
* `<PLC>_alta_s7comm.json` — cuerpo de `POST /plcs`, para darlo de alta suelto
  (sin modelo de planta): `curl -X POST http://SERVIDOR:8000/plcs -H "Content-Type: application/json" -d @docs/planta/I2A-PLC_alta_s7comm.json`

| PLC lógico | IP | CPU | slot | DB | variables | máquinas | estado |
|---|---|---|---|---|---|---|---|
| I1A-PLC | 172.16.50.12 | S7-1200 | 1 | 13 | 413 | I1A, I3A, I3B, I4A | DB con acceso optimizado: hay que desmarcarlo en TIA |
| I1B-PLC | 172.16.50.16 | S7-1200 | 1 | 13 | 413 | I1B | DB con acceso optimizado: hay que desmarcarlo en TIA |
| I2A-PLC | 172.16.50.22 | S7-1200 | 1 | 9 | 332 | I2A | DB con acceso optimizado: hay que desmarcarlo en TIA |
| I2B-PLC | 172.16.50.26 | S7-1200 | 1 | 10 | 333 | I2B | DB con acceso optimizado: hay que desmarcarlo en TIA |
| I6B-PLC | 172.16.50.58 | S7-1200 | 1 | 13 | 397 | I6B | DB con acceso optimizado: hay que desmarcarlo en TIA |
| R1A-PLC | 172.16.50.10 | S7-1200 | 1 | 9 | 343 | R1A | DB con acceso optimizado: hay que desmarcarlo en TIA |
| R1B-PLC | 172.16.50.14 | S7-1200 | 1 | 9 | 343 | R1B | DB con acceso optimizado: hay que desmarcarlo en TIA |
| R2A-PLC | 172.16.50.20 | S7-1200 | 1 | 9 | 343 | R2A | DB con acceso optimizado: hay que desmarcarlo en TIA |
| R2B-PLC | 172.16.50.24 | S7-1200 | 1 | 9 | 343 | R2B | DB con acceso optimizado: hay que desmarcarlo en TIA |
| R3A-PLC | — | S7-300 (313C-2 DP) | 2 | 19 | 1037 | R3A, R3B | DB de acceso estándar · falta la IP (va por PROFIBUS) |
| R4A-PLC | — | S7-300 (313C-2 DP) | 2 | 28 | 880 | R4A | DB de acceso estándar · falta la IP (va por PROFIBUS) |
| R6A-PLC | 172.16.50.52 | S7-1200 | 1 | 9 | 341 | R6A | DB con acceso optimizado: hay que desmarcarlo en TIA |
| REGISTRADORES_TOPS | — | S7-300 (313C-2 DP) | 2 | 37 | 847 | (no está en el modelo de planta) | solo fichero de alta · falta la IP |

Todas las variables que el modelo de planta espera de cada PLC casan con su
lista (`tags_pendientes: 0`). El modelo inicial
(`app/config/planta_psi_tops.json`) ya lleva estas listas.

## Cargarlo en el backend

No hay que hacer nada: al arrancar, el backend da de alta solo los PLC que
tienen IP (los diez S7-1200) y los deja buscando la conexión; aparecen en
`GET /plcs` como `reconectando` hasta que el PLC responde. Una instalación
que venía de una versión anterior se completa sola con estas listas.

```bash
curl http://SERVIDOR:8000/plcs                 # los 10, con su estado y su último error
curl http://SERVIDOR:8000/planta/resumen       # cada PLC lógico: dado de alta / conectado
# solo si se regeneran las listas con el backend ya en marcha:
python tools/plcs_tia.py cargar --url http://SERVIDOR:8000 --api-key CLAVE --alta
```

## Qué falta en la planta para que lean

* **S7-1200** (los 10 con IP): sus DB tienen **acceso optimizado** y S7comm
  no puede leerlos así. En TIA, en cada DB: Propiedades → Atributos →
  desmarcar «Acceso optimizado al bloque»; en la CPU: Protección y seguridad
  → permitir PUT/GET; compilar y cargar. Los offsets de estas listas son los
  que tendrán los DB ya en acceso estándar (mismas reglas que TIA: están
  contrastadas con los 84 DB de los S7-300, cuyos PDF sí traen el offset
  real, sin una sola diferencia). Después conviene **volver a imprimir el
  PDF** —ya con la columna *Offset*— y regenerar, para trabajar con las
  direcciones que dice TIA.
  No hace falta cambiarlos todos a la vez: el backend lee los DB que ya se
  dejan y dice cuáles faltan en el campo `aviso` de `GET /plcs`. Para el
  modelo de planta bastan `DB_DATA`, `TOT_HORAS`, `DB_TOT_TURNO1..3` y los
  «Bloque de datos_…» de cada PLC.
* **S7-300** (R3A-PLC, R4A-PLC, REGISTRADORES_TOPS): sus DB ya son de acceso
  estándar y las direcciones son las reales. Falta el camino por Ethernet:
  un CP/adaptador PROFIBUS→Ethernet que hable S7comm (se pone su IP en
  `host`), o la pasarela EtherNet/IP (entonces solo se ve el bloque que
  intercambia; ver `docs/ETHERNETIP.md`). Sus variables no tienen nombre
  simbólico (`Static_0`, `Static_1`…).

## Rehacerlo cuando cambie algo en TIA

```bash
python tools/plcs_tia.py generar "D:\Proyecto_psi\plc_tops"   # un PDF por PLC: I2A-PLC_172.16.50.22.pdf
python tools/plcs_tia.py aplicar                               # modelo de planta inicial
python tools/plcs_tia.py cargar --url http://SERVIDOR:8000 --api-key CLAVE --alta
```

Cómo imprimir el PDF: en TIA, seleccionar los DB del PLC en el árbol → clic
derecho → Imprimir → *Microsoft Print to PDF*. `I1A-PLC_DBs_TIA.pdf` es el
del I1A-PLC (lo usan las pruebas).
