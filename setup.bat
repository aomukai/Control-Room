@echo off
setlocal enableextensions
cd /d "%~dp0"

rem --- pick a Python launcher ---
set "PY=python"
where py >nul 2>nul && set "PY=py -3"

echo Creating virtual environment (.venv)...
%PY% -m venv .venv
if errorlevel 1 goto :error
call ".venv\Scripts\activate.bat"
if errorlevel 1 goto :error

echo Upgrading pip...
python -m pip install --upgrade pip >nul

echo Installing Python dependencies...
python -m pip install -r requirements.txt
if errorlevel 1 goto :error

echo Installing JavaScript dependencies...
call npm ci --ignore-scripts
if errorlevel 1 goto :error
call npm ci --prefix personal\omp-sdk --ignore-scripts
if errorlevel 1 goto :error

echo.
echo Setup complete. Start the website with run.bat.
goto :eof

:error
echo.
echo Setup failed. Ensure Python 3.10+ (with the "py" launcher or python on PATH)
echo and Node.js/npm are installed, then re-run setup.bat.
exit /b 1
