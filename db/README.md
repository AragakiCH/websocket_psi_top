# Base de datos PSI Top · SQL Server 2022 en QNAP Container Station

```
db/
  docker-compose.yml     aplicación para Container Station (motor + inicializador)
  init/
    init.sh              espera al motor y aplica los .sql en orden
    01_schema.sql        base psi_top + tablas Usuarios, Turnos, Plc_VR, VR_maquina
```

Por ahora la única cuenta del servidor es `sa`. No se crea ningún login
de aplicación ni ningún usuario en la tabla `Usuarios`: eso vendrá con el
código del backend.

```
```

## Modelo

```
Usuarios (id PK)
   │ 1
   ├──< Turnos (id PK, id_usuario FK)
   │        │ 1
   │        └──< Plc_VR (id PK BIGINT, id_usuario FK, id_turnos FK)
   └──< ────────┘          │ 1
                           └──< VR_maquina (id PK, id_plc_VR FK, ON DELETE CASCADE)
```

| Tabla | Columnas | Notas |
|---|---|---|
| `Usuarios` | id, nombre, correo (único si se indica), contrasena, rol, fecha_creacion, ultimo_acceso, estado | `rol` ∈ admin / supervisor / operador. `contrasena` guarda un **hash**, nunca texto plano. |
| `Turnos` | id, id_usuario, turno, inicio, fin, estado | `estado` ∈ abierto / cerrado / anulado; `fin ≥ inicio`. |
| `Plc_VR` | id, id_usuario, id_turnos, maquina, variable, valor, unidad, fecha_hora, estado | Lecturas de PLC. `id` es BIGINT (crece con cada lectura). Índice por (maquina, variable, fecha_hora). |
| `VR_maquina` | id, id_plc_VR, tag_plc, tipo, registro | Tag/registro de máquina asociado a una lectura. Se borra en cascada con su `Plc_VR`. |
| `Maquinas` | id, codigo (único), nombre, familia, linea, orden, plc_origen, plc_host, maquina_fuente, estado, observacion, actualizado | **Catálogo de planta**: el orden de las máquinas en la vista, su línea, familia y PLC de origen. Lo llena el backend desde el modelo de planta (`POST /planta/sincronizar-bd`). Sin FK desde `Plc_VR` (se enlaza por `codigo` = `Plc_VR.maquina`). |
| `Variables_maquina` | id, codigo_maquina, variable, nombre, grupo, orden, unidad, tag_plc, plc, tipo, factor, activo | Variables de cada máquina (`vel_salida`, `produccion_t1`…) con su tag del PLC, widgets donde se usan y factor de conversión. `Plc_VR.variable` = `variable`. |

Se respetan los nombres del diagrama; las claves compuestas del dibujo se
tradujeron a `id` IDENTITY + claves foráneas, como se acordó. `Maquinas` y
`Variables_maquina` se añadieron después para dar **orden** (línea, posición,
familia) a las consultas sin tocar `Plc_VR`; el script las crea si no existen,
igual que el resto (basta volver a arrancar `psi_top_db_init`).

**Todas las columnas salvo los `id` admiten NULL.** Una fila se guarda
aunque falte un dato: por ejemplo, lecturas de PLC sin `id_usuario` ni
`id_turnos` mientras no se usen usuarios. Las claves foráneas siguen
vigentes solo cuando la columna trae valor (un `id_usuario` que no exista
sigue dando error; un NULL no se comprueba). Los `DEFAULT` se mantienen
(`rol` = operador, `estado` = 1 / abierto / ok, fechas = ahora) y se aplican
cuando la columna no se menciona en el INSERT. El correo es único mediante
un índice filtrado (`WHERE correo IS NOT NULL`), así que varios usuarios
pueden quedar sin correo.

Si la base ya existía con la versión anterior (columnas `NOT NULL`), el
propio `01_schema.sql` la **migra** al volver a ejecutarse: detecta las
columnas obligatorias, suelta temporalmente FKs/CHECK/DEFAULT/índices,
cambia las columnas a NULL y lo vuelve a crear todo. No borra datos. Basta
con arrancar de nuevo `psi_top_db_init` (en Container Station, *Start* sobre
ese contenedor, o `docker compose up psi_top_db_init` por SSH) y comprobar
en su log la línea `Migración completada.`

## Desplegar en Container Station (3 pasos)

### 1. Subir los scripts al NAS
Con **File Station**, crea la carpeta `Container/psi_top_db/init` y sube
dentro los dos ficheros de `db/init/` (`init.sh` y `01_schema.sql`). La
ruta en el NAS queda
`/share/Container/psi_top_db/init`, que es la que usa el compose. Si tu
share de contenedores se llama distinto, ajusta la línea `RUTA_INIT` del
`docker-compose.yml`.

### 2. Crear la aplicación
**Container Station → Applications → Create**:
- Nombre: `psi_top_db`
- Pega el contenido de `docker-compose.yml`.
- **Cambia la contraseña de `sa`** en el bloque `x-passwords` (mínimo 8
  caracteres con mayúscula, minúscula, número y símbolo; si no, SQL
  Server no arranca).
- Create.

La primera vez descarga la imagen (~1,5 GB). Verás dos contenedores:
`psi_top_db` (queda *Running*) y `psi_top_db_init` (corre y termina en
*Stopped*: es normal).

### 3. Comprobar
Logs de `psi_top_db_init` → debe terminar con una tabla de 4 filas
(`Plc_VR`, `Turnos`, `Usuarios`, `VR_maquina`), las 4 claves foráneas y
`Inicialización completada.`

Desde tu PC, con SSMS o Azure Data Studio:

| Campo | Valor |
|---|---|
| Servidor | `IP_DEL_NAS,1435` |
| Autenticación | SQL Server |
| Usuario | `sa` |
| Contraseña | la que pusiste en `MSSQL_SA_PASSWORD` |
| Cifrado | *Opcional* / marcar *Confiar en el certificado del servidor* |

```sql
USE psi_top;
SELECT name FROM sys.tables;          -- Usuarios, Turnos, Plc_VR, VR_maquina
```

## Cadena de conexión para el backend (Python)

```ini
# ODBC (pyodbc / aioodbc) — requiere "ODBC Driver 18 for SQL Server" instalado
DRIVER={ODBC Driver 18 for SQL Server};SERVER=IP_DEL_NAS,1435;DATABASE=psi_top;UID=sa;PWD=...;TrustServerCertificate=yes

# SQLAlchemy
mssql+aioodbc://sa:...@IP_DEL_NAS:1435/psi_top?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes

(Cuando el backend esté definido conviene crear un login propio con
permisos solo sobre psi_top en vez de usar `sa`; se añade como un script
más en init/.)
```

Si el backend corre **en el mismo NAS** (como `psi_top_backend`), mételo en
la misma aplicación o en la misma red de Docker y usa `psi_top_db,1433`
como servidor, sin pasar por el puerto publicado.

## Operación

**Reaplicar los scripts** (tras editarlos o añadir uno nuevo): en Container
Station, *Start* sobre `psi_top_db_init`. Son idempotentes: crean solo lo
que falta.

**Copia de seguridad** (desde SSMS conectado como `sa`):
```sql
BACKUP DATABASE psi_top TO DISK = '/var/opt/mssql/backup/psi_top.bak' WITH INIT, COMPRESSION;
```
El `.bak` queda dentro del volumen `psi_top_data`. Para sacarlo al NAS:
Container Station → `psi_top_db` → *Terminal* → `cp /var/opt/mssql/backup/psi_top.bak /tmp` o,
mejor, añade un segundo volumen `- /share/Container/psi_top_db/backup:/var/opt/mssql/backup`
al compose (el directorio debe permitir escritura al uid 10001: `chmod 777` o `chown 10001`).

**Restaurar**:
```sql
RESTORE DATABASE psi_top FROM DISK = '/var/opt/mssql/backup/psi_top.bak' WITH REPLACE;
```

**Espacio**: SQL Server Express limita cada base a 10 GB. `Plc_VR` es la
que crece; con una lectura por segundo y máquina son ~100 bytes/fila →
unos 3 GB/año por máquina. Antes de llegar, purgar por `fecha_hora` o
pasar a `MSSQL_PID=Standard` con licencia.

## Seguridad: un aviso importante

En los logs de tu contenedor `hmi_sql` (puerto 1434) aparecen intentos de
login desde `67.205.133.164`, una IP pública. Eso significa que **el puerto
1434 del NAS está expuesto a Internet** (UPnP del router, port-forwarding o
myQNAPcloud). Un SQL Server con `sa` accesible desde fuera es cuestión de
tiempo. Recomendación:

1. Cerrar en el router el reenvío de los puertos 1433/1434/1435 (y en
   myQNAPcloud, desactivar la publicación de esos servicios).
2. Si hace falta acceso remoto, VPN del QNAP (QVPN) o Tailscale; nunca el
   puerto SQL abierto.
3. En el firewall del QNAP (Security → Firewall), permitir 1433‑1435 solo
   desde la LAN.
4. Contraseñas de `sa` largas y distintas en cada contenedor.

Este compose publica 1435 solo en el NAS; mientras el router no lo
reenvíe, solo es alcanzable desde tu red.
