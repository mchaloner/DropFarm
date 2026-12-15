@echo off
rem Dropfarm After Effects panel installer
title Dropfarm After Effects installer
cd /d "%~dp0"
call "%~dp0_find_python.bat" || (pause & exit /b 1)
%PY% install_ae.py %*
pause
