@echo off
setlocal
set "PYTHONPATH=%~dp0;%PYTHONPATH%"
where python >nul 2>nul
if errorlevel 1 goto use_py
python -m tokzip %*
exit /b %errorlevel%
:use_py
py -3 -m tokzip %*
exit /b %errorlevel%
