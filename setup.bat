@echo off
rem Dropfarm setup - run once on the first machine
title Dropfarm setup
cd /d "%~dp0"
call "%~dp0DROPFARM\_find_python.bat" || (pause & exit /b 1)
%PY% "%~dp0setup.py" %*
