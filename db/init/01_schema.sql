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
        nombre          NVARCHAR(100)      NOT NULL,
        correo          NVARCHAR(150)      NOT NULL,
        contrasena      NVARCHAR(255)      NOT NULL,   -- SIEMPRE un hash (bcrypt/PBKDF2), nunca texto plano
        rol             NVARCHAR(30)       NOT NULL CONSTRAINT DF_Usuarios_rol DEFAULT N'operador',
        fecha_creacion  DATETIME2(0)       NOT NULL CONSTRAINT DF_Usuarios_fecha_creacion DEFAULT SYSDATETIME(),
        ultimo_acceso   DATETIME2(0)       NULL,
        estado          BIT                NOT NULL CONSTRAINT DF_Usuarios_estado DEFAULT 1,  -- 1 activo, 0 inactivo
        CONSTRAINT PK_Usuarios PRIMARY KEY CLUSTERED (id),
        CONSTRAINT UQ_Usuarios_correo UNIQUE (correo),
        CONSTRAINT CK_Usuarios_rol CHECK (rol IN (N'admin', N'supervisor', N'operador'))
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
        id_turnos_excel  NVARCHAR(50)      NULL,      -- identificador del turno en el Excel de origen
        id_usuario       INT               NOT NULL,
        turno            NVARCHAR(30)      NOT NULL,  -- p. ej. 'Mañana', 'Tarde', 'Noche'
        inicio           DATETIME2(0)      NOT NULL,
        fin              DATETIME2(0)      NULL,      -- NULL mientras el turno está abierto
        estado           NVARCHAR(20)      NOT NULL CONSTRAINT DF_Turnos_estado DEFAULT N'abierto',
        CONSTRAINT PK_Turnos PRIMARY KEY CLUSTERED (id),
        CONSTRAINT FK_Turnos_Usuarios FOREIGN KEY (id_usuario) REFERENCES dbo.Usuarios (id),
        CONSTRAINT CK_Turnos_fin CHECK (fin IS NULL OR fin >= inicio),
        CONSTRAINT CK_Turnos_estado CHECK (estado IN (N'abierto', N'cerrado', N'anulado'))
    );
    PRINT 'Tabla Turnos creada.';
END
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_Turnos_usuario' AND object_id = OBJECT_ID(N'dbo.Turnos'))
    CREATE INDEX IX_Turnos_usuario ON dbo.Turnos (id_usuario, inicio DESC);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_Turnos_excel' AND object_id = OBJECT_ID(N'dbo.Turnos'))
    CREATE UNIQUE INDEX UX_Turnos_excel ON dbo.Turnos (id_turnos_excel) WHERE id_turnos_excel IS NOT NULL;
GO

-- ---------------------------------------------------------------------
--  Plc_VR  (lecturas de variables de PLC)
-- ---------------------------------------------------------------------
IF OBJECT_ID(N'dbo.Plc_VR', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.Plc_VR (
        id           BIGINT IDENTITY(1,1) NOT NULL,   -- BIGINT: esta tabla crece con cada lectura
        id_usuario   INT                  NOT NULL,
        id_turnos    INT                  NOT NULL,
        maquina      NVARCHAR(100)        NOT NULL,
        variable     NVARCHAR(100)        NOT NULL,
        valor        FLOAT                NULL,       -- valor numérico (BOOL se guarda 0/1)
        unidad       NVARCHAR(20)         NULL,
        fecha_hora   DATETIME2(3)         NOT NULL CONSTRAINT DF_PlcVR_fecha_hora DEFAULT SYSDATETIME(),
        estado       NVARCHAR(20)         NOT NULL CONSTRAINT DF_PlcVR_estado DEFAULT N'ok',
        CONSTRAINT PK_Plc_VR PRIMARY KEY CLUSTERED (id),
        CONSTRAINT FK_PlcVR_Usuarios FOREIGN KEY (id_usuario) REFERENCES dbo.Usuarios (id),
        CONSTRAINT FK_PlcVR_Turnos   FOREIGN KEY (id_turnos)  REFERENCES dbo.Turnos (id)
    );
    PRINT 'Tabla Plc_VR creada.';
END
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

-- ---------------------------------------------------------------------
--  VR_maquina  (tag / registro de PLC asociado a una lectura)
-- ---------------------------------------------------------------------
IF OBJECT_ID(N'dbo.VR_maquina', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.VR_maquina (
        id         INT IDENTITY(1,1) NOT NULL,
        id_plc_VR  BIGINT            NOT NULL,
        tag_plc    NVARCHAR(200)     NOT NULL,   -- p. ej. DB1.temperatura (S7comm) o el node_id OPC UA
        tipo       NVARCHAR(30)      NULL,       -- REAL, BOOL, INT, STRING...
        registro   NVARCHAR(100)     NULL,       -- dirección absoluta / node_id / observación
        CONSTRAINT PK_VR_maquina PRIMARY KEY CLUSTERED (id),
        CONSTRAINT FK_VRmaquina_PlcVR FOREIGN KEY (id_plc_VR) REFERENCES dbo.Plc_VR (id) ON DELETE CASCADE
    );
    PRINT 'Tabla VR_maquina creada.';
END
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_VRmaquina_plcvr' AND object_id = OBJECT_ID(N'dbo.VR_maquina'))
    CREATE INDEX IX_VRmaquina_plcvr ON dbo.VR_maquina (id_plc_VR);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_VRmaquina_tag' AND object_id = OBJECT_ID(N'dbo.VR_maquina'))
    CREATE INDEX IX_VRmaquina_tag   ON dbo.VR_maquina (tag_plc);
GO

PRINT 'Esquema psi_top listo.';
GO
