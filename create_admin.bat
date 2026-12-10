@echo off
cd /d "%~dp0"
set FLASK_SKIP_DOTENV=1
echo Create a staff (admin) account for the ID Replacement System
echo.
venv\Scripts\flask.exe --app app create-admin
echo.
pause
