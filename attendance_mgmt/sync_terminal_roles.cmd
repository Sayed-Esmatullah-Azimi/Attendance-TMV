@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PYTHONPATH=%~dp0..\attendance-mgmt\Lib\site-packages"
py -3.12 -B manage.py sync_terminal_roles %*
exit /b %errorlevel%
