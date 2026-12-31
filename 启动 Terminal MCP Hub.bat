@echo off
chcp 65001 >nul
cd /d "%~dp0"
setlocal EnableDelayedExpansion

set "PY="
if defined TMH_PYTHON if exist "%TMH_PYTHON%" set "PY=%TMH_PYTHON%"

if not defined PY (
  for /f "delims=" %%i in ('where python 2^>nul') do (
    if not defined PY (
      "%%i" -c "import PySide6, fastapi, uvicorn" >nul 2>nul
      if not errorlevel 1 set "PY=%%i"
    )
  )
)

if not defined PY (
  echo [Terminal MCP Hub] No Python environment with PySide6, fastapi, and uvicorn was found on PATH.
  echo Install dependencies with: pip install -r requirements-gui.txt
  echo Or set TMH_PYTHON to your python.exe / pythonw.exe path.
  pause
  exit /b 1
)

set "PYW=%PY:python.exe=pythonw.exe%"
if exist "%PYW%" (
  start "" "%PYW%" "%~dp0main.py"
) else (
  start "" "%PY%" "%~dp0main.py"
)
