#!/bin/bash
# ---------------------------------------------------------------------
#  Ejecuta los scripts de /init en orden contra el servidor psi_top_db.
#  Corre en el contenedor `psi_top_db_init` (misma imagen de SQL Server,
#  que trae sqlcmd en /opt/mssql-tools18). Espera a que el motor acepte
#  conexiones y luego aplica los *.sql en orden. Todos son idempotentes.
# ---------------------------------------------------------------------
set -euo pipefail

SQLCMD=/opt/mssql-tools18/bin/sqlcmd
HOST="${DB_HOST:-psi_top_db}"
: "${MSSQL_SA_PASSWORD:?Falta MSSQL_SA_PASSWORD}"

echo "Esperando a SQL Server en $HOST ..."
for i in $(seq 1 60); do
    if $SQLCMD -S "$HOST" -U sa -P "$MSSQL_SA_PASSWORD" -C -Q "SELECT 1" -b >/dev/null 2>&1; then
        echo "SQL Server responde (intento $i)."
        break
    fi
    if [ "$i" -eq 60 ]; then
        echo "ERROR: SQL Server no respondió en 5 minutos. Revisa los logs de psi_top_db." >&2
        exit 1
    fi
    sleep 5
done

for f in /init/*.sql; do
    echo "==> Aplicando $(basename "$f")"
    $SQLCMD -S "$HOST" -U sa -P "$MSSQL_SA_PASSWORD" -C -I -b -i "$f"
done

echo "==> Comprobación final"
$SQLCMD -S "$HOST" -U sa -P "$MSSQL_SA_PASSWORD" -C -b -d psi_top -Q "
SET NOCOUNT ON;
SELECT t.name AS tabla, p.rows AS filas
FROM sys.tables t JOIN sys.partitions p ON p.object_id = t.object_id AND p.index_id IN (0,1)
ORDER BY t.name;
SELECT fk.name AS clave_foranea, OBJECT_NAME(fk.parent_object_id) AS tabla, OBJECT_NAME(fk.referenced_object_id) AS referencia
FROM sys.foreign_keys fk ORDER BY tabla;"
echo "Inicialización completada."
