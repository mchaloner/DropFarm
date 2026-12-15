@echo off
rem Dropfarm: drag an After Effects, Cinema 4D or Houdini scene onto this file to submit it
title Dropfarm submit
cd /d "%~dp0"
call "%~dp0_find_python.bat" || (pause & exit /b 1)
%PY% submit.py %*
pause
