@echo off
cd /d "%~dp0"
set FLASK_SKIP_DOTENV=1
echo Reset the password of a staff (admin) account
echo.
venv\Scripts\flask.exe --app app reset-admin-password
echo.
pause
