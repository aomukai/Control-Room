@echo off
setlocal enableextensions
set "APP_DIR=%~dp0"

rem --- locate the memory store (bundled first, then common checkouts) ---
if not defined CONTROL_ROOM_MYCELIUM_SOURCE (
    if exist "%APP_DIR%dependencies\mycelium\mycelium\store.py" (
        set "CONTROL_ROOM_MYCELIUM_SOURCE=%APP_DIR%dependencies\mycelium"
    ) else if exist "%APP_DIR%..\Mycelium\mycelium\store.py" (
        set "CONTROL_ROOM_MYCELIUM_SOURCE=%APP_DIR%..\Mycelium"
    ) else if exist "%USERPROFILE%\Ninereeds\Mycelium\mycelium\store.py" (
        set "CONTROL_ROOM_MYCELIUM_SOURCE=%USERPROFILE%\Ninereeds\Mycelium"
    ) else (
        echo Set CONTROL_ROOM_MYCELIUM_SOURCE to a checkout containing mycelium\store.py.
        exit /b 1
    )
)

rem --- pick the interpreter: project venv first, then PATH ---
set "PYTHON=%APP_DIR%.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=python"

"%PYTHON%" -B "%APP_DIR%personal\host.py" %*
