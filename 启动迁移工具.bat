@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "PY_CMD="
if defined USMT_GUI_PYTHON set "PY_CMD=%USMT_GUI_PYTHON%"

rem Prefer the py launcher (full Python install with tkinter)
if not defined PY_CMD (
  where py >nul 2>nul
  if not errorlevel 1 (
    py -3 -c "import tkinter" >nul 2>nul
    if not errorlevel 1 (
      where pyw >nul 2>nul
      if not errorlevel 1 (
        set "PY_CMD=pyw -3"
      ) else (
        set "PY_CMD=py -3"
      )
    )
  )
)

rem Fallback to python / pythonw on PATH
if not defined PY_CMD (
  where python >nul 2>nul
  if not errorlevel 1 (
    python -c "import tkinter" >nul 2>nul
    if not errorlevel 1 (
      where pythonw >nul 2>nul
      if not errorlevel 1 (
        set "PY_CMD=pythonw"
      ) else (
        set "PY_CMD=python"
      )
    )
  )
)

if not defined PY_CMD (
  echo.
  echo [ERROR] No Python 3.10+ with tkinter was found.
  echo Install full Python 3 with tcl/tk, or use the CLI:
  echo     python -m usmt_migrate --help
  echo.
  pause
  exit /b 2
)

start "" %PY_CMD% -m usmt_migrate.gui
exit /b 0
