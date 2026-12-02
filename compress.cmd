@echo off
setlocal
set "PYTHONPATH=%~dp0;%PYTHONPATH%"
where python >nul 2>nul
if errorlevel 1 goto use_py
python -m ai_compressor %*
exit /b %errorlevel%
:use_py
py -3 -m ai_compressor %*
exit /b %errorlevel%
