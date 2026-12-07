# Base de datos: PostgreSQL (desde la v1.7.0)

Hasta la v1.6 el histórico se guardaba en SQL Server 2022 Express. Desde la
v1.7.0 es **PostgreSQL 16**. Para la app no cambia nada: mismos endpoints,
mismos campos, mismas fechas. Lo que cambia es el motor que hay debajo.

| | SQL Server Express (≤ v1.6) | PostgreSQL (v1.7.0) |
|---|---|---|
| Contenedor | `psi_top_db` (+ `psi_top_db_init`) | `psi_top_pg` |
| Puerto interno / publicado | 1433 / 1435 | 5432 / 5432 |
| Usuario | `sa` | `psi_top` |
| Tope de tamaño | 10 GB por base | ninguno (el disco) |
| Crear las tablas | contenedor de inicialización + `01_schema.sql` | las crea el backend al conectar (`app/db/esquema.sql`) |
| Volumen de datos | `psi_top_data` | `psi_top_pgdata` |
| Driver del backend | `pymssql` | `psycopg2` |

- [1. Instalación nueva](#1-instalación-nueva)
- [2. Migrar desde SQL Server](#2-migrar-desde-sql-server-servidor-de-planta)
- [3. Qué cambia y qué no](#3-qué-cambia-y-qué-no)
- [4. Operación: consola, copias, tamaño](#4-operación)
- [5. Pruebas](#5-pruebas)

---

## 1. Instalación nueva

```bash
# 1) Base de datos
cd db
cp .env.example .env && nano .env          # PSI_TOP_PG_PASSWORD=una-contraseña-larga
docker compose up -d
docker compose ps                          # psi_top_pg … (healthy)

# 2) Backend
cd ..
docker compose up -d --build

# 3) Decirle al backend dónde está la base (una vez; queda guardado y cifrado)
curl -X POST http://localhost:8000/db/conexion -H "X-API-Key: <PLC_API_KEY>" -H "Content-Type: application/json" \
     -d '{"host":"psi_top_pg","port":5432,"database":"psi_top","usuario":"psi_top","password":"<la del .env>"}'
```

Al conectar, el backend crea las tablas y los índices. A partir de ahí la capa
automática del historizador empieza a guardar sola (ver `HISTORICO.md`).

---

## 2. Migrar desde SQL Server (servidor de planta)

Se hace **con SQL Server todavía encendido**: el migrador lee de él, escribe en
PostgreSQL, comprueba que cuadra y solo entonces cambia la conexión del
backend. SQL Server no se toca hasta el último paso, que es tuyo y manual.

Mientras dura (unos minutos) el backend sigue leyendo los PLC; lo que tendría
que guardar lo retiene en memoria (hasta 50 000 lecturas) y lo vuelca al
terminar. No se pierde histórico.

Las carpetas son las del servidor de planta (`~/psi_top_backend` con el
código, `~/psi_top_db` con el compose de la base).

### Paso 1 · Traer la versión nueva

```bash
cd ~/psi_top_backend
git pull
cat VERSION                                  # 1.7.0
```

### Paso 2 · Levantar PostgreSQL al lado de SQL Server

```bash
cd ~/psi_top_db
cp docker-compose.yml docker-compose.sqlserver.yml.bak        # el compose antiguo, por si acaso
cp ~/psi_top_backend/db/docker-compose.yml docker-compose.yml
cp ~/psi_top_backend/db/.env.example .env
nano .env                                    # PSI_TOP_PG_PASSWORD=una-contraseña-larga   (apúntala)
docker compose up -d
docker compose ps                            # psi_top_pg … (healthy)
docker ps --format '{{.Names}}\t{{.Status}}' # siguen estando psi_top_db (SQL Server) y psi_top_backend
```

`docker compose up -d` avisa de *«Found orphan containers (psi_top_db,
psi_top_db_init)»*: es lo esperado. El SQL Server antiguo ya no está en el
compose, pero **sigue encendido** y en la misma red que PostgreSQL. **No** uses
todavía `--remove-orphans`.

### Paso 3 · Actualizar el backend

```bash
cd ~/psi_top_backend
docker compose up -d --build
curl -s http://localhost:8000/ | head -c 80                   # "version":"1.7.0"
curl -s http://localhost:8000/db/conexion                     # "estado":"error" o "reconectando": NORMAL
```

El backend nuevo ya habla PostgreSQL, pero su conexión guardada todavía apunta
a SQL Server: por eso sale `error`. Se arregla en el paso siguiente.

### Paso 4 · Migrar los datos

```bash
docker exec -it psi_top_backend python -m app.db.migrar_sqlserver
```

Pregunta la contraseña de PostgreSQL (la del `.env` del paso 2) y hace todo:

```
ORIGEN   SQL Server  sa@psi_top_db:1433/psi_top
         Microsoft SQL Server 2022 (RTM-CU28) …
DESTINO  PostgreSQL  psi_top@psi_top_pg:5432/psi_top

Copiando…
    Plc_VR: 5 000 / 1 284 310 (14 200 filas/s)
    …
Tabla                   SQL Server    PostgreSQL   id (mín–máx)
Usuarios                         3             3   1–3   ok
Turnos                          12            12   1–12   ok
Maquinas                        25            25   1–25   ok
Variables_maquina              300           300   1–300   ok
Plc_VR                     1284310       1284310   1–1284310   ok
VR_maquina                    5120          5120   1–5120   ok

Copia correcta. Activando PostgreSQL en el backend…
  El backend ya usa PostgreSQL (estado: conectada). No hace falta reiniciar.
```

(Las cifras son de ejemplo.) Lo que hace por dentro:

* El **origen** lo saca de la conexión que el backend tenía guardada
  (`/data/db_conexion.json`); no hay que teclear la contraseña de `sa`. Deja
  una copia en `/data/db_conexion.sqlserver.json`.
* Copia las seis tablas **conservando los `id`** y deja los contadores a
  continuación, así las lecturas nuevas siguen la numeración.
* Si alguna tabla **no cuadra**, lo dice y **no cambia nada** en el backend.
* Si el destino ya tiene datos se niega a seguir: `--continuar` copia solo lo
  que falta; `--vaciar-destino` empieza de cero.
* Otras opciones: `--no-activar` (copiar y comprobar sin cambiar la conexión),
  `--pg-host/--pg-port/--pg-db/--pg-user/--pg-password`,
  `--origen-host/--origen-port/--origen-user/--origen-password`.

### Paso 5 · Comprobar

```bash
curl -s http://localhost:8000/db/conexion          # "estado":"conectada", "host":"psi_top_pg", "PostgreSQL 16…"
curl -s http://localhost:8000/db/tablas            # las seis tablas con sus filas
curl -s http://localhost:8000/historico            # "automatico":{"grabando":true…}, "almacenamiento":{"filas":…}
```

Y en la app: que el histórico de días anteriores sigue ahí y que entran
lecturas nuevas.

### Paso 6 · Quitar SQL Server (cuando estés conforme; no tiene vuelta atrás)

```bash
cd ~/psi_top_db
docker compose up -d --remove-orphans              # para y borra los contenedores psi_top_db y psi_top_db_init
docker volume rm psi_top_data                      # BORRA los datos de SQL Server
docker image rm mcr.microsoft.com/mssql/server:2022-latest
rm -f docker-compose.sqlserver.yml.bak init.sh 01_schema.sql   # lo que quede del despliegue antiguo
docker ps --format '{{.Names}}'                    # psi_top_pg, psi_top_backend, la web
```

### Volver atrás (antes del paso 6)

SQL Server sigue intacto con todo lo que tenía hasta el paso 3:

```bash
cd ~/psi_top_backend && git checkout c200c71 && docker compose up -d --build     # backend 1.6.0
docker exec psi_top_backend cp /data/db_conexion.sqlserver.json /data/db_conexion.json
docker restart psi_top_backend
```

(Lo guardado en PostgreSQL desde el paso 4 no pasa a SQL Server.)

---

## 3. Qué cambia y qué no

**No cambia:** ningún endpoint ni campo. Las tablas se siguen llamando
`Plc_VR`, `VR_maquina`… en la API (`GET /db/tablas`) y `id_plc_VR` conserva su
nombre. Las fechas siguen siendo hora local sin zona.

**Cambia:**

* **`POST /db/conexion`**: por defecto puerto `5432` y usuario `psi_top`.
* **Sin tope de 10 GB.** `almacenamiento.limite_mb` y `pct_limite` son `null`:
  el límite es el disco del servidor. La purga por tamaño sigue en **7 000 MB**
  por defecto; súbela a lo que dé el disco (`PUT /historico/retencion
  {"tamano_max_mb": 40000}`) o quítala con `0`.
* **El fichero no encoge al purgar.** PostgreSQL reutiliza el hueco para las
  filas nuevas en vez de devolverlo al disco, así que `almacenamiento.mb` es el
  máximo alcanzado. Por eso el tope se aplica contando filas
  (`retencion.bytes_por_fila` × filas) y no mirando el tamaño del fichero.
* **`almacenamiento.filas`** es exacto hasta 2 millones de lecturas; por encima
  se estima (`filas_estimadas: true`) para no recorrer la tabla.
* **Mayúsculas.** SQL Server comparaba textos sin distinguirlas; PostgreSQL sí
  las distingue. Se ha mantenido el comportamiento donde importa: el **correo**
  al entrar y su unicidad, y las **búsquedas** (`buscar=`, `tag_plc=`). Los
  filtros exactos (`maquina=I1A`, `variable=vel_salida`, `rol=`) ahora exigen
  la grafía exacta, que es la que ya manda la app.
* **Errores de datos**: `409` / `400` con `PostgreSQL (23505): …` en lugar del
  mensaje de SQL Server.

---

## 4. Operación

```bash
# Consola SQL
docker exec -it psi_top_pg psql -U psi_top -d psi_top
#   \dt+                      tablas con su tamaño
#   SELECT COUNT(*) FROM plc_vr;
#   SELECT pg_size_pretty(pg_database_size('psi_top'));

# Copia de seguridad (un fichero comprimido) y restauración
docker exec psi_top_pg pg_dump -U psi_top -Fc psi_top > psi_top_$(date +%F).dump
docker exec -i psi_top_pg pg_restore -U psi_top -d psi_top --clean --if-exists < psi_top_2026-12-07.dump

# Cambiar la contraseña
docker exec -it psi_top_pg psql -U psi_top -d psi_top -c "ALTER USER psi_top PASSWORD 'nueva'"
#   …y luego POST /db/conexion con la nueva.
```

Desde un PC (DBeaver, pgAdmin): host la IP del servidor, puerto `5432`, base
`psi_top`, usuario `psi_top`.

Los nombres están en minúsculas en SQL (`plc_vr`, `vr_maquina`, `id_plc_vr`).
El mantenimiento (recuperar el espacio de lo purgado, estadísticas) lo hace
solo el *autovacuum* de PostgreSQL; no hay que programar nada.

---

## 5. Pruebas

Las pruebas que tocan la base **ejecutan el SQL en un PostgreSQL de verdad**
con la misma `ConexionDb` del backend (`tests/bd_pg.py`). El servidor sale de:

1. la variable `PSI_TEST_PG` (un usuario que pueda crear bases):

   ```bash
   docker run -d --name pg_pruebas -p 5433:5432 -e POSTGRES_PASSWORD=clave postgres:16
   set PSI_TEST_PG=postgresql://postgres:clave@127.0.0.1:5433/postgres      # Windows (cmd)
   export PSI_TEST_PG=postgresql://postgres:clave@127.0.0.1:5433/postgres   # Linux / macOS
   ```
2. o los binarios de PostgreSQL de la máquina (`initdb`, `pg_ctl`): se levanta
   uno temporal y se borra al acabar.

Sin ninguno de los dos, esas pruebas se **saltan** (no fallan) y el resto de la
suite corre igual.

El migrador se prueba contra un origen en memoria que imita a SQL Server: la
escritura en PostgreSQL, los `id`, los contadores y la activación son reales;
la lectura de SQL Server (cuatro `SELECT` sencillos con `pymssql`) no se puede
ejecutar en las pruebas.
