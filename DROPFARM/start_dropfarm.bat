@echo off
rem Dropfarm
title Dropfarm
cd /d "%~dp0"
call "%~dp0_find_python.bat" || (pause & exit /b 1)
%PY% dropfarm_launcher.py %*
if errorlevel 1 pause
