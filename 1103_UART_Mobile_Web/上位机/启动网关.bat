@echo off
cd /d "%~dp0"
title ENV Monitor Gateway - close this window to stop
set "PY=G:\Python\python.exe"
if not exist "%PY%" set "PY=python"
echo.
echo   Starting gateway on port 8765 ...
echo   Your PHONE must open the address printed below.
echo   Do NOT type 127.0.0.1 on the phone.
echo.
"%PY%" -u server.py --http-port 8765
echo.
echo   Service stopped. Press any key to close.
pause >nul
