@echo off
cd /d "%~dp0"
set FLASK_SKIP_DOTENV=1
echo Create a staff login for the ID Replacement System
echo.
echo Roles: admin (everything), registry (applications), finance (fee accounts)
set "ROLE="
set /p ROLE=Role [admin]:
if "%ROLE%"=="" set ROLE=admin
venv\Scripts\flask.exe --app app create-admin --role %ROLE%
echo.
pause
