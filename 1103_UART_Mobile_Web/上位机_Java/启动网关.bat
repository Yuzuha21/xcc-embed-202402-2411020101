@echo off
chcp 65001 >nul
cd /d "%~dp0"
title ENV Monitor Gateway (Java) - close this window to stop

rem ---- compile every time (fast, avoids stale class files) ----
javac -encoding UTF-8 -cp "lib\jSerialComm.jar" -d out Gateway.java
if errorlevel 1 goto :buildfail

rem ---- run; no args = auto-detect COM port, HTTP on 8765 ----
java -Dstdout.encoding=UTF-8 -Dstderr.encoding=UTF-8 -cp "out;lib\jSerialComm.jar" Gateway %*
echo.
echo Service stopped. Press any key to close.
pause >nul
exit /b 0

:buildfail
echo.
echo BUILD FAILED. Check that javac is on PATH (java -version / javac -version).
pause >nul
exit /b 1
