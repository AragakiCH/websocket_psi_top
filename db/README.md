# Base de datos `psi_top` (PostgreSQL 16)

Desde la v1.7.0 la base es **PostgreSQL**. Guía completa (despliegue,
migración desde SQL Server, copias de seguridad): [`docs/POSTGRES.md`](../docs/POSTGRES.md).

| Fichero | Qué es |
|---|---|
| `docker-compose.yml` | El contenedor `psi_top_pg` (imagen `postgres:16`), su volumen `psi_top_pgdata` y la red `psi_top_db_default` que comparte con el backend |
| `.env.example` | Plantilla del `.env` con la contraseña (`PSI_TOP_PG_PASSWORD`) |
| [`../app/db/esquema.sql`](../app/db/esquema.sql) | Las tablas y los índices. **Los crea el backend al conectar**; no hay script de inicialización |

```bash
cp .env.example .env && nano .env        # poner PSI_TOP_PG_PASSWORD
docker compose up -d
docker compose ps                        # psi_top_pg … (healthy)
```

Conectar el backend (una vez; queda guardado y cifrado):

```bash
curl -X POST http://localhost:8000/db/conexion -H "X-API-Key: <clave>" -H "Content-Type: application/json" \
     -d '{"host":"psi_top_pg","port":5432,"database":"psi_top","usuario":"psi_top","password":"<la del .env>"}'
```

## Tablas

`usuarios`, `turnos`, `plc_vr` (una fila por lectura; es la que crece),
`vr_maquina` (tag de cada lectura), `maquinas` y `variables_maquina`
(catálogo de planta). PostgreSQL guarda los nombres en minúsculas; la API
sigue devolviendo los de siempre (`Plc_VR`, `id_plc_VR`…).

Las fechas son `TIMESTAMP` sin zona, en **hora local** (America/Lima).

## Consola y copias

```bash
docker exec -it psi_top_pg psql -U psi_top -d psi_top                              # consola SQL
docker exec psi_top_pg pg_dump -U psi_top -Fc psi_top > psi_top_$(date +%F).dump   # copia de seguridad
docker exec -i psi_top_pg pg_restore -U psi_top -d psi_top --clean < psi_top_2026-12-07.dump   # restaurar
```
