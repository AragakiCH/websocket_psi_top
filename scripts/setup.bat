@echo off
REM ==========================================================================
REM  PSI Top - backend Siemens - crea el entorno virtual e instala todo (Windows)
REM  Uso:  scripts\setup.bat            (desde la raiz del proyecto)
REM        scripts\setup.bat dev        (ademas instala pytest, ruff...)
REM ==========================================================================
setlocal
cd /d "%~dp0\.."

REM Python 3.10-3.13. Se prefiere la mas reciente SOPORTADA: 3.14 aun no tiene
REM wheels de pydantic-core y pip intentaria compilarlo con Rust (falla).
set PY=
for %%v in (3.13 3.12 3.11 3.10) do (
    if "!PY!"=="" (
        py -%%v --version >nul 2>nul && set PY=py -%%v
    )
)
if "%PY%"=="" (
    where python >nul 2>nul && set PY=python
)
if "%PY%"=="" (
    echo [ERROR] No se encontro Python 3.10-3.13. Instala Python 3.12 desde https://www.python.org
    echo         y marca "Add python.exe to PATH" en el instalador.
    exit /b 1
)
for /f "tokens=2" %%v in ('%PY% --version 2^>^&1') do set PYVER=%%v
echo %PYVER% | findstr /b "3.14 3.15" >nul && (
    echo [ERROR] Se detecto Python %PYVER%: todavia no hay paquetes compilados para esa version.
    echo         Instala Python 3.12 o 3.13 y vuelve a ejecutar este script.
    exit /b 1
)

echo [1/4] Python detectado:
%PY% --version || exit /b 1

if not exist venv (
    echo [2/4] Creando entorno virtual en .\venv ...
    %PY% -m venv venv || exit /b 1
) else (
    echo [2/4] El entorno virtual .\venv ya existe; se reutiliza.
)

echo [3/4] Instalando dependencias ...
call venv\Scripts\activate.bat
python -m pip install --upgrade pip wheel >nul
if /i "%1"=="dev" (
    pip install -r requirements-dev.txt || exit /b 1
) else (
    pip install -r requirements.txt || exit /b 1
)

echo [4/4] Preparando configuracion ...
if not exist .env (
    copy .env.example .env >nul
    echo       Creado .env a partir de .env.example. Edita PLC_API_KEY antes de usarlo en planta.
)
if not exist datos mkdir datos

echo.
echo Listo. Para arrancar el servicio:
echo     scripts\run.bat
echo o bien:
echo     venv\Scripts\activate  ^&^&  python run.py
echo Documentacion interactiva: http://localhost:8000/docs
endlocal
