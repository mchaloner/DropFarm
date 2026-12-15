@echo off
rem Dropfarm worker
title Dropfarm worker
cd /d "%~dp0"
call "%~dp0_find_python.bat" || (pause & exit /b 1)
%PY% worker.py %*
pause
