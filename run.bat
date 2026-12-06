@echo off
wsl.exe --cd "%~dp0." -- bash ./run.sh %*
