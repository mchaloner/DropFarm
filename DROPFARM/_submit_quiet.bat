@echo off
rem Used by the After Effects script: submit.py without a window or a pause at the end.
cd /d "%~dp0"
call "%~dp0_find_python.bat" || exit /b 1
%PY% submit.py %*
