@echo off
cd /d "%~dp0"
set FLASK_SKIP_DOTENV=1
echo Send a test email using the settings in .env
echo.
venv\Scripts\flask.exe --app app send-test-email
echo.
pause
