@echo off
rem Dropfarm Houdini installer
title Dropfarm Houdini installer
cd /d "%~dp0"
call "%~dp0_find_python.bat" || (pause & exit /b 1)
%PY% install_houdini.py %*
pause
