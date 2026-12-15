@echo off
rem Dropfarm manager
title Dropfarm manager
cd /d "%~dp0"
call "%~dp0_find_python.bat" || (pause & exit /b 1)
%PY% manager.py %*
pause
