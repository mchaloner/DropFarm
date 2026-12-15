@echo off
rem Dropfarm Cinema 4D installer
title Dropfarm Cinema 4D installer
cd /d "%~dp0"
call "%~dp0_find_python.bat" || (pause & exit /b 1)
%PY% install_c4d.py %*
pause
