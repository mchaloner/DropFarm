@echo off
rem Dropfarm shortcuts
title Dropfarm shortcuts
cd /d "%~dp0"
call "%~dp0_find_python.bat" || (pause & exit /b 1)
%PY% create_shortcuts.py %*
pause
