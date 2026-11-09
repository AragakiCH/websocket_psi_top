-- =====================================================================
--  PSI Top · esquema de la base de datos  (SQL Server 2022)
--  Idempotente: se puede ejecutar las veces que haga falta; solo crea
--  lo que no exista. Lo ejecuta el servicio `psi_top_db_init` al
--  arrancar la aplicación en Container Station.
--
--  Tablas (del diagrama ER):
--      Usuarios   ──< Turnos      (un usuario abre muchos turnos)
--      Usuarios   ──< Plc_VR      (un usuario registra muchas lecturas)
--      Turnos     ──< Plc_VR      (en un turno se registran muchas lecturas)
--      Plc_VR     ──< VR_maquina  (una lectura puede tener varias entradas
--                                  de tag/registro de máquina)
--  Cada tabla tiene `id` IDENTITY como PK; las columnas id_* son FKs.
--
--  TODAS las columnas salvo los `id` admiten NULL: una fila puede
--  guardarse aunque falte un dato (p. ej. lecturas de PLC sin usuario ni
--  turno mientras no se usen usuarios). Las claves foráneas siguen
--  existiendo: si id_usuario / id_turnos traen valor, tiene que existir;
--  si vienen NULL, no se comprueba nada.
--  No se crea ningún login ni usuario: por ahora solo existe `sa`.
-- =====================================================================
SET NOCOUNT ON;
-- sqlcmd arranca con QUOTED_IDENTIFIER OFF, y los índices filtrados (y
-- cualquier índice sobre columnas calculadas) exigen ON: sin esto falla con
-- "Msg 1934 ... SET options have incorrect settings". Persisten en la sesión.
SET QUOTED_IDENTIFIER ON;
SET ANSI_NULLS ON;
GO

IF DB_ID(N'psi_top') IS NULL
BEGIN
    PRINT 'Creando base de datos psi_top...';
    CREATE DATABASE psi_top COLLATE Modern_Spanish_CI_AS;
END
GO

USE psi_top;
GO

-- ---------------------------------------------------------------------
--  Usuarios
-- ---------------------------------------------------------------------
IF OBJECT_ID(N'dbo.Usuarios', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.Usuarios (
        id              INT IDENTITY(1,1)  NOT NULL,
        nombre          NVARCHAR(100)      NULL,
        correo          NVARCHAR(150)      NULL,       -- único cuando no es NULL (índice UX_Usuarios_correo)
        contrasena      NVARCHAR(255)      NULL,       -- SIEMPRE un hash (PBKDF2), nunca texto plano
        rol             NVARCHAR(30)       NULL CONSTRAINT DF_Usuarios_rol DEFAULT N'operador',
        fecha_creacion  DATETIME2(0)       NULL CONSTRAINT DF_Usuarios_fecha_creacion DEFAULT SYSDATETIME(),
        ultimo_acceso   DATETIME2(0)       NULL,
        estado          BIT                NULL CONSTRAINT DF_Usuarios_estado DEFAULT 1,  -- 1 activo, 0 inactivo
        CONSTRAINT PK_Usuarios PRIMARY KEY CLUSTERED (id),
        CONSTRAINT CK_Usuarios_rol CHECK (rol IS NULL OR rol IN (N'admin', N'supervisor', N'operador'))
    );
    PRINT 'Tabla Usuarios creada.';
END
GO

-- ---------------------------------------------------------------------
--  Turnos
-- ---------------------------------------------------------------------
IF OBJECT_ID(N'dbo.Turnos', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.Turnos (
        id               INT IDENTITY(1,1) NOT NULL,
        id_usuario       INT               NULL,
        turno            NVARCHAR(30)      NULL,      -- p. ej. 'Mañana', 'Tarde', 'Noche'
        inicio           DATETIME2(0)      NULL,
        fin              DATETIME2(0)      NULL,      -- NULL mientras el turno está abierto
        estado           NVARCHAR(20)      NULL CONSTRAINT DF_Turnos_estado DEFAULT N'abierto',
        CONSTRAINT PK_Turnos PRIMARY KEY CLUSTERED (id),
        CONSTRAINT FK_Turnos_Usuarios FOREIGN KEY (id_usuario) REFERENCES dbo.Usuarios (id),
        CONSTRAINT CK_Turnos_fin CHECK (fin IS NULL OR inicio IS NULL OR fin >= inicio),
        CONSTRAINT CK_Turnos_estado CHECK (estado IS NULL OR estado IN (N'abierto', N'cerrado', N'anulado'))
    );
    PRINT 'Tabla Turnos creada.';
END
GO

-- ---------------------------------------------------------------------
--  Plc_VR  (lecturas de variables de PLC)
-- ---------------------------------------------------------------------
IF OBJECT_ID(N'dbo.Plc_VR', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.Plc_VR (
        id           BIGINT IDENTITY(1,1) NOT NULL,   -- BIGINT: esta tabla crece con cada lectura
        id_usuario   INT                  NULL,
        id_turnos    INT                  NULL,
        maquina      NVARCHAR(100)        NULL,
        variable     NVARCHAR(100)        NULL,
        valor        FLOAT                NULL,       -- valor numérico (BOOL se guarda 0/1)
        unidad       NVARCHAR(20)         NULL,
        fecha_hora   DATETIME2(3)         NULL CONSTRAINT DF_PlcVR_fecha_hora DEFAULT SYSDATETIME(),
        estado       NVARCHAR(20)         NULL CONSTRAINT DF_PlcVR_estado DEFAULT N'ok',
        CONSTRAINT PK_Plc_VR PRIMARY KEY CLUSTERED (id),
        CONSTRAINT FK_PlcVR_Usuarios FOREIGN KEY (id_usuario) REFERENCES dbo.Usuarios (id),
        CONSTRAINT FK_PlcVR_Turnos   FOREIGN KEY (id_turnos)  REFERENCES dbo.Turnos (id)
    );
    PRINT 'Tabla Plc_VR creada.';
END
GO

-- ---------------------------------------------------------------------
--  VR_maquina  (tag / registro de PLC asociado a una lectura)
-- ---------------------------------------------------------------------
IF OBJECT_ID(N'dbo.VR_maquina', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.VR_maquina (
        id         INT IDENTITY(1,1) NOT NULL,
        id_plc_VR  BIGINT            NULL,
        tag_plc    NVARCHAR(200)     NULL,       -- p. ej. DB1.temperatura (S7comm) o el node_id OPC UA
        tipo       NVARCHAR(30)      NULL,       -- REAL, BOOL, INT, STRING...
        registro   NVARCHAR(100)     NULL,       -- dirección absoluta / node_id / observación
        CONSTRAINT PK_VR_maquina PRIMARY KEY CLUSTERED (id),
        CONSTRAINT FK_VRmaquina_PlcVR FOREIGN KEY (id_plc_VR) REFERENCES dbo.Plc_VR (id) ON DELETE CASCADE
    );
    PRINT 'Tabla VR_maquina creada.';
END
GO

-- ---------------------------------------------------------------------
--  Migración: bases creadas con la versión anterior (columnas NOT NULL).
--  Solo actúa si detecta alguna columna obligatoria; deja la base igual
--  que una recién creada. No borra datos.
-- ---------------------------------------------------------------------
IF EXISTS (SELECT 1 FROM sys.columns c
           WHERE c.object_id IN (OBJECT_ID(N'dbo.Usuarios'), OBJECT_ID(N'dbo.Turnos'),
                                 OBJECT_ID(N'dbo.Plc_VR'),  OBJECT_ID(N'dbo.VR_maquina'))
             AND c.name <> N'id' AND c.is_nullable = 0)
BEGIN
    PRINT 'Migrando: todas las columnas (salvo id) pasan a admitir NULL...';

    -- 1) Lo que bloquea ALTER COLUMN: FKs, CHECK, UNIQUE, DEFAULT e índices.
    IF OBJECT_ID(N'dbo.FK_VRmaquina_PlcVR', N'F') IS NOT NULL ALTER TABLE dbo.VR_maquina DROP CONSTRAINT FK_VRmaquina_PlcVR;
    IF OBJECT_ID(N'dbo.FK_PlcVR_Usuarios', N'F') IS NOT NULL  ALTER TABLE dbo.Plc_VR DROP CONSTRAINT FK_PlcVR_Usuarios;
    IF OBJECT_ID(N'dbo.FK_PlcVR_Turnos', N'F') IS NOT NULL    ALTER TABLE dbo.Plc_VR DROP CONSTRAINT FK_PlcVR_Turnos;
    IF OBJECT_ID(N'dbo.FK_Turnos_Usuarios', N'F') IS NOT NULL ALTER TABLE dbo.Turnos DROP CONSTRAINT FK_Turnos_Usuarios;
    IF OBJECT_ID(N'dbo.CK_Usuarios_rol', N'C') IS NOT NULL    ALTER TABLE dbo.Usuarios DROP CONSTRAINT CK_Usuarios_rol;
    IF OBJECT_ID(N'dbo.CK_Turnos_fin', N'C') IS NOT NULL      ALTER TABLE dbo.Turnos DROP CONSTRAINT CK_Turnos_fin;
    IF OBJECT_ID(N'dbo.CK_Turnos_estado', N'C') IS NOT NULL   ALTER TABLE dbo.Turnos DROP CONSTRAINT CK_Turnos_estado;
    IF OBJECT_ID(N'dbo.UQ_Usuarios_correo', N'UQ') IS NOT NULL ALTER TABLE dbo.Usuarios DROP CONSTRAINT UQ_Usuarios_correo;
    IF OBJECT_ID(N'dbo.DF_Usuarios_rol', N'D') IS NOT NULL            ALTER TABLE dbo.Usuarios DROP CONSTRAINT DF_Usuarios_rol;
    IF OBJECT_ID(N'dbo.DF_Usuarios_fecha_creacion', N'D') IS NOT NULL ALTER TABLE dbo.Usuarios DROP CONSTRAINT DF_Usuarios_fecha_creacion;
    IF OBJECT_ID(N'dbo.DF_Usuarios_estado', N'D') IS NOT NULL         ALTER TABLE dbo.Usuarios DROP CONSTRAINT DF_Usuarios_estado;
    IF OBJECT_ID(N'dbo.DF_Turnos_estado', N'D') IS NOT NULL           ALTER TABLE dbo.Turnos DROP CONSTRAINT DF_Turnos_estado;
    IF OBJECT_ID(N'dbo.DF_PlcVR_fecha_hora', N'D') IS NOT NULL        ALTER TABLE dbo.Plc_VR DROP CONSTRAINT DF_PlcVR_fecha_hora;
    IF OBJECT_ID(N'dbo.DF_PlcVR_estado', N'D') IS NOT NULL            ALTER TABLE dbo.Plc_VR DROP CONSTRAINT DF_PlcVR_estado;
    IF EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_Turnos_usuario' AND object_id = OBJECT_ID(N'dbo.Turnos'))
        DROP INDEX IX_Turnos_usuario ON dbo.Turnos;
    IF EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_Turnos_excel' AND object_id = OBJECT_ID(N'dbo.Turnos'))
        DROP INDEX UX_Turnos_excel ON dbo.Turnos;
    IF EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_PlcVR_maquina_variable_fecha' AND object_id = OBJECT_ID(N'dbo.Plc_VR'))
        DROP INDEX IX_PlcVR_maquina_variable_fecha ON dbo.Plc_VR;
    IF EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_PlcVR_turno' AND object_id = OBJECT_ID(N'dbo.Plc_VR'))
        DROP INDEX IX_PlcVR_turno ON dbo.Plc_VR;
    IF EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_PlcVR_usuario' AND object_id = OBJECT_ID(N'dbo.Plc_VR'))
        DROP INDEX IX_PlcVR_usuario ON dbo.Plc_VR;
    IF EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_VRmaquina_plcvr' AND object_id = OBJECT_ID(N'dbo.VR_maquina'))
        DROP INDEX IX_VRmaquina_plcvr ON dbo.VR_maquina;
    IF EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_VRmaquina_tag' AND object_id = OBJECT_ID(N'dbo.VR_maquina'))
        DROP INDEX IX_VRmaquina_tag ON dbo.VR_maquina;

    -- 2) Las columnas.
    ALTER TABLE dbo.Usuarios   ALTER COLUMN nombre         NVARCHAR(100) NULL;
    ALTER TABLE dbo.Usuarios   ALTER COLUMN correo         NVARCHAR(150) NULL;
    ALTER TABLE dbo.Usuarios   ALTER COLUMN contrasena     NVARCHAR(255) NULL;
    ALTER TABLE dbo.Usuarios   ALTER COLUMN rol            NVARCHAR(30)  NULL;
    ALTER TABLE dbo.Usuarios   ALTER COLUMN fecha_creacion DATETIME2(0)  NULL;
    ALTER TABLE dbo.Usuarios   ALTER COLUMN estado         BIT           NULL;
    ALTER TABLE dbo.Turnos     ALTER COLUMN id_usuario     INT           NULL;
    ALTER TABLE dbo.Turnos     ALTER COLUMN turno          NVARCHAR(30)  NULL;
    ALTER TABLE dbo.Turnos     ALTER COLUMN inicio         DATETIME2(0)  NULL;
    ALTER TABLE dbo.Turnos     ALTER COLUMN estado         NVARCHAR(20)  NULL;
    ALTER TABLE dbo.Plc_VR     ALTER COLUMN id_usuario     INT           NULL;
    ALTER TABLE dbo.Plc_VR     ALTER COLUMN id_turnos      INT           NULL;
    ALTER TABLE dbo.Plc_VR     ALTER COLUMN maquina        NVARCHAR(100) NULL;
    ALTER TABLE dbo.Plc_VR     ALTER COLUMN variable       NVARCHAR(100) NULL;
    ALTER TABLE dbo.Plc_VR     ALTER COLUMN fecha_hora     DATETIME2(3)  NULL;
    ALTER TABLE dbo.Plc_VR     ALTER COLUMN estado         NVARCHAR(20)  NULL;
    ALTER TABLE dbo.VR_maquina ALTER COLUMN id_plc_VR      BIGINT        NULL;
    ALTER TABLE dbo.VR_maquina ALTER COLUMN tag_plc        NVARCHAR(200) NULL;

    -- 3) Se vuelven a poner DEFAULT, CHECK y FKs (los índices, más abajo).
    ALTER TABLE dbo.Usuarios ADD CONSTRAINT DF_Usuarios_rol DEFAULT N'operador' FOR rol;
    ALTER TABLE dbo.Usuarios ADD CONSTRAINT DF_Usuarios_fecha_creacion DEFAULT SYSDATETIME() FOR fecha_creacion;
    ALTER TABLE dbo.Usuarios ADD CONSTRAINT DF_Usuarios_estado DEFAULT 1 FOR estado;
    ALTER TABLE dbo.Turnos   ADD CONSTRAINT DF_Turnos_estado DEFAULT N'abierto' FOR estado;
    ALTER TABLE dbo.Plc_VR   ADD CONSTRAINT DF_PlcVR_fecha_hora DEFAULT SYSDATETIME() FOR fecha_hora;
    ALTER TABLE dbo.Plc_VR   ADD CONSTRAINT DF_PlcVR_estado DEFAULT N'ok' FOR estado;
    ALTER TABLE dbo.Usuarios ADD CONSTRAINT CK_Usuarios_rol CHECK (rol IS NULL OR rol IN (N'admin', N'supervisor', N'operador'));
    ALTER TABLE dbo.Turnos   ADD CONSTRAINT CK_Turnos_fin CHECK (fin IS NULL OR inicio IS NULL OR fin >= inicio);
    ALTER TABLE dbo.Turnos   ADD CONSTRAINT CK_Turnos_estado CHECK (estado IS NULL OR estado IN (N'abierto', N'cerrado', N'anulado'));
    ALTER TABLE dbo.Turnos     ADD CONSTRAINT FK_Turnos_Usuarios FOREIGN KEY (id_usuario) REFERENCES dbo.Usuarios (id);
    ALTER TABLE dbo.Plc_VR     ADD CONSTRAINT FK_PlcVR_Usuarios  FOREIGN KEY (id_usuario) REFERENCES dbo.Usuarios (id);
    ALTER TABLE dbo.Plc_VR     ADD CONSTRAINT FK_PlcVR_Turnos    FOREIGN KEY (id_turnos)  REFERENCES dbo.Turnos (id);
    ALTER TABLE dbo.VR_maquina ADD CONSTRAINT FK_VRmaquina_PlcVR FOREIGN KEY (id_plc_VR) REFERENCES dbo.Plc_VR (id) ON DELETE CASCADE;
    PRINT 'Migración completada.';
END
GO

-- ---------------------------------------------------------------------
--  Índices (idempotentes; también los recrea la migración)
-- ---------------------------------------------------------------------
-- Correo único solo cuando se indica: varios usuarios pueden no tener correo.
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_Usuarios_correo' AND object_id = OBJECT_ID(N'dbo.Usuarios'))
    CREATE UNIQUE INDEX UX_Usuarios_correo ON dbo.Usuarios (correo) WHERE correo IS NOT NULL;
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_Turnos_usuario' AND object_id = OBJECT_ID(N'dbo.Turnos'))
    CREATE INDEX IX_Turnos_usuario ON dbo.Turnos (id_usuario, inicio DESC);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_PlcVR_maquina_variable_fecha' AND object_id = OBJECT_ID(N'dbo.Plc_VR'))
    CREATE INDEX IX_PlcVR_maquina_variable_fecha ON dbo.Plc_VR (maquina, variable, fecha_hora DESC);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_PlcVR_turno' AND object_id = OBJECT_ID(N'dbo.Plc_VR'))
    CREATE INDEX IX_PlcVR_turno   ON dbo.Plc_VR (id_turnos);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_PlcVR_usuario' AND object_id = OBJECT_ID(N'dbo.Plc_VR'))
    CREATE INDEX IX_PlcVR_usuario ON dbo.Plc_VR (id_usuario);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_VRmaquina_plcvr' AND object_id = OBJECT_ID(N'dbo.VR_maquina'))
    CREATE INDEX IX_VRmaquina_plcvr ON dbo.VR_maquina (id_plc_VR);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_VRmaquina_tag' AND object_id = OBJECT_ID(N'dbo.VR_maquina'))
    CREATE INDEX IX_VRmaquina_tag   ON dbo.VR_maquina (tag_plc);
GO

PRINT 'Esquema psi_top listo.';
GO
