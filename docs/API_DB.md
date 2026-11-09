# API de base de datos: conexión y CRUD

Todo lo que modifica exige `X-API-Key` (si `PLC_API_KEY` está configurada)
y queda en la auditoría con el `X-Usuario` que mandes. Las respuestas de
error son `{"detail": "…"}`:

| Código | Significado |
|---|---|
| 400 | Datos inválidos, o SQL Server rechazó la sentencia (el texto trae el mensaje del servidor) |
| 401 | Falta la clave de API |
| 404 | No existe ese id |
| 409 | Conflicto: correo repetido, o borrar un registro con dependientes (claves foráneas) |
| 502 | No se pudo conectar con esas credenciales |
| 503 | La base de datos no está configurada o está caída (`GET /db/conexion` dice por qué) |

Fechas: se envían y devuelven en ISO 8601 (`2026-11-02T08:30:00` o
`2026-11-02 08:30:00`), en la hora local del backend (`TZ` del contenedor).

**Columnas opcionales.** En la base de datos todas las columnas salvo los
`id` admiten NULL, y en la API todos los campos de los `POST` son
opcionales: lo que no se mande se guarda como NULL (o con el valor por
defecto de la tabla: `rol` operador, `estado` activo/abierto/ok, fechas =
ahora). Las claves foráneas solo se comprueban cuando traen valor: un
`id_usuario` inexistente da 400, pero omitirlo es válido. Así se pueden
guardar lecturas de PLC sin usuarios ni turnos mientras no se usen.

---

## Conexión (`/db`)

La conexión **vive en el backend**: se configura una vez, se guarda cifrada
en `datos/db_conexion.json` y un supervisor la mantiene abierta
(`SELECT 1` cada `PLC_DB_HEALTHCHECK_INTERVAL` s). Si el NAS se reinicia,
reconecta sola con backoff (2 → 4 → … → 30 s) sin volver a pedir nada.

### `GET /db/conexion`
```json
{"configurada": true, "estado": "conectada",
 "conexion": {"host": "192.168.1.50", "port": 1435, "database": "psi_top", "usuario": "sa",
              "password": "********", "login_timeout": 10, "query_timeout": 30, "pool_size": 4},
 "version_servidor": "Microsoft SQL Server 2022 (RTM-CU16) …", "conectada_desde": "…",
 "ultimo_error": "", "reconexiones": 0, "pool": {"libres": 1, "en_uso": 0}}
```
`estado`: `sin_configurar` · `desconectada` · `conectada` · `reconectando` · `error`.

### `POST /db/conexion` — guardar y conectar
```json
{"host": "192.168.1.50", "port": 1435, "database": "psi_top", "usuario": "sa", "password": "…"}
```
Opcionales: `login_timeout` (10 s), `query_timeout` (30 s), `pool_size` (4).
Responde el mismo objeto que el GET. Si guarda pero no logra conectar →
502 con el motivo (la configuración queda y el supervisor sigue intentando).
Para **cambiar** la conexión, vuelve a llamar con los datos nuevos.

**Desde el backend en el NAS** usa `"host": "psi_top_db", "port": 1433`:
el `docker-compose.yml` del backend se une a la red del contenedor de la
base (`psi_top_db_default`) y lo resuelve por nombre. La IP LAN del NAS con
el puerto publicado (`192.168.x.x:1435`) **no funciona desde dentro de un
contenedor** (Docker en QNAP no enruta el tráfico del contenedor hacia los
puertos publicados del propio host: da *Connection timed out*); esa
combinación es para clientes externos como Management Studio o un backend
que corra fuera del NAS.

### `POST /db/conexion/probar` — probar sin guardar
Mismo cuerpo. Devuelve versión, base, usuario, hora del servidor y las
tablas que ve; 502 si falla.

### `POST /db/conexion/reconectar` · `DELETE /db/conexion` · `GET /db/tablas`

Arranque inicial sin API: en el `.env`, `PLC_DB_HOST`, `PLC_DB_PORT`,
`PLC_DB_NAME`, `PLC_DB_USER`, `PLC_DB_PASSWORD` se adoptan como
configuración la primera vez que no exista `db_conexion.json`.

---

## Usuarios (`/usuarios`)

Columnas: `id, nombre, correo (único si se indica), rol, fecha_creacion, ultimo_acceso, estado`.
La contraseña es opcional y **nunca se devuelve**; se guarda como hash
PBKDF2-SHA256. Un usuario sin contraseña no puede pasar `/usuarios/verificar`.
Roles: `admin` · `supervisor` · `operador`.

| Método | Ruta | Cuerpo / query | Respuesta |
|---|---|---|---|
| GET | `/usuarios?rol=&estado=&buscar=&limite=100&pagina=1` | | `{"total", "pagina", "limite", "items": [...]}` |
| GET | `/usuarios/{id}` | | usuario |
| POST | `/usuarios` | `{"nombre"?,"correo"?,"contrasena"?,"rol"?,"estado"?}` (todo opcional; `{}` vale) | 201 + usuario |
| PUT | `/usuarios/{id}` | cualquiera de `nombre, correo, contrasena, rol, estado` | usuario |
| DELETE | `/usuarios/{id}` | | `{"ok": true}` (409 si tiene turnos/lecturas: desactívalo) |
| POST | `/usuarios/verificar` | `{"correo","contrasena"}` | usuario si coincide y está activo; 401 si no. Actualiza `ultimo_acceso` |

```bash
curl -X POST http://NAS:8000/usuarios -H "X-API-Key: …" -H "Content-Type: application/json" \
     -d '{"nombre":"Christian","correo":"christian@psi.pe","contrasena":"…","rol":"admin"}'
```

---

## Turnos (`/turnos`)

Columnas: `id, id_usuario, turno, inicio, fin, estado` (`abierto` · `cerrado` · `anulado`).
El listado añade `usuario` (nombre) y `lecturas` (cuántas filas de Plc_VR tiene).

| Método | Ruta | Notas |
|---|---|---|
| GET | `/turnos?id_usuario=&estado=&desde=&hasta=&limite=&pagina=` | orden: inicio descendente |
| GET | `/turnos/abierto/{id_usuario}` | el turno abierto más reciente del usuario; 404 si no hay. (Los turnos sin usuario se ven en `/turnos?estado=abierto`) |
| GET | `/turnos/{id}` | |
| POST | `/turnos` | `{"id_usuario"?, "turno"?: "Mañana", "inicio"?: ISO, "fin"?: ISO, "estado"?: "abierto"}`; todo opcional; sin `inicio` = ahora |
| PUT | `/turnos/{id}` | cualquiera de `id_usuario, turno, inicio, fin, estado` |
| POST | `/turnos/{id}/cerrar` | `fin = ahora`, `estado = cerrado` (solo si estaba abierto) |
| DELETE | `/turnos/{id}` | 409 si tiene lecturas |

---

## Plc_VR — lecturas (`/plc-vr`)

Es la tabla que llena el historizador (ver `docs/HISTORICO.md`). Cada
lectura puede llevar entradas `VR_maquina` (tag del PLC, tipo, PLC de origen).

Columnas: `id, id_usuario, id_turnos, maquina, variable, valor, unidad, fecha_hora, estado`
+ (en listados) `id_vr_maquina, tag_plc, tipo, registro`.

| Método | Ruta | Notas |
|---|---|---|
| GET | `/plc-vr?maquina=&variable=&id_turnos=&id_usuario=&desde=&hasta=&estado=&orden=desc&limite=200&pagina=1` | paginado; `orden=asc` cronológico |
| GET | `/plc-vr/ultimos?maquina=` | **último valor de cada máquina·variable** (lo que enseñar en un panel) |
| GET | `/plc-vr/maquinas` | máquinas con nº de variables y lecturas, primera y última fecha |
| GET | `/plc-vr/variables?maquina=` | variables por máquina, con unidad y conteo |
| GET | `/plc-vr/resumen` | totales de la tabla |
| GET | `/plc-vr/{id}` | lectura con su lista `vr_maquina` |
| POST | `/plc-vr` | `{"id_usuario"?,"id_turnos"?,"maquina"?,"variable"?,"valor"?,"unidad"?,"fecha_hora"?,"estado"?,"vr_maquina"?: {"tag_plc"?,"tipo"?,"registro"?}}` — todo opcional |
| POST | `/plc-vr/lote` | `{"lecturas": [ …hasta 5000… ]}` en una transacción → `{"insertadas": n}` |
| PUT | `/plc-vr/{id}` | cualquiera de las columnas |
| DELETE | `/plc-vr/{id}` | borra también sus VR_maquina (cascada) |
| DELETE | `/plc-vr?hasta=ISO&maquina=` | **purga** de lecturas antiguas (Express: 10 GB por base) |

Ejemplo de consulta típica para una tendencia:
```
GET /plc-vr?maquina=192.168.0.1&variable=temperatura&desde=2026-11-02T06:00:00&hasta=2026-11-02T14:00:00&orden=asc&limite=5000
```

---

## VR_maquina (`/vr-maquina`)

Columnas: `id, id_plc_VR, tag_plc, tipo, registro`.

| Método | Ruta |
|---|---|
| GET | `/vr-maquina?tag_plc=&limite=&pagina=` — búsqueda por tag (LIKE), con la lectura asociada |
| GET | `/vr-maquina/{id}` |
| GET | `/plc-vr/{id}/vr-maquina` — las de una lectura |
| POST | `/plc-vr/{id}/vr-maquina` — `{"tag_plc","tipo"?,"registro"?}` |
| PUT | `/vr-maquina/{id}` |
| DELETE | `/vr-maquina/{id}` |

---

## Cómo se guardan los datos del PLC (convención)

| Columna | Origen |
|---|---|
| `Plc_VR.maquina` | lo que configures en `/historico/tags` (por defecto el `plc_id`, es decir la IP) |
| `Plc_VR.variable` | ídem (por defecto el último tramo del tag: `DB_Datos.temperatura` → `temperatura`) |
| `Plc_VR.valor` | el valor numérico (BOOL → 1/0). Los textos no se guardan (contador `no_numericas`) |
| `Plc_VR.unidad` | la configurada (`°C`, `bar`…) |
| `Plc_VR.fecha_hora` | `source_ts` del PLC si lo hay (OPC UA), si no la hora de recepción; en hora local |
| `Plc_VR.estado` | `ok` |
| `Plc_VR.id_usuario` / `id_turnos` | los de `POST /historico/iniciar`; NULL si no se indicaron |
| `VR_maquina.tag_plc` | el `full_name` del tag (`DB_Datos.temperatura`) |
| `VR_maquina.tipo` | tipo de dato del PLC (`Float`, `REAL`, `Boolean`…) |
| `VR_maquina.registro` | el `plc_id` (IP) del PLC de origen |
