@echo off
rem Sets PY to a working Python 3. Used by the other .bat files.
set "PY="

rem 1) Houdini's bundled Python 3 (no licence used). Newest Houdini install wins.
for /d %%H in ("%ProgramFiles%\Side Effects Software\Houdini *") do (
  for /d %%P in ("%%~H\python3*") do (
    if exist "%%~P\python.exe" set PY="%%~P\python.exe"
  )
)

rem 2) The python.org launcher.
if not defined PY (
  py -3 -c "import sys" >nul 2>nul && set "PY=py -3"
)

rem 3) python on PATH - checked, because Windows ships a fake one that opens the Microsoft Store.
if not defined PY (
  python -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul && set "PY=python"
)

if defined PY exit /b 0
echo No Python 3 found. Install Houdini, or Python from https://www.python.org/downloads/
echo When installing Python, tick "Add python.exe to PATH".
exit /b 1
