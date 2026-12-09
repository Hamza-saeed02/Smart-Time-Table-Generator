@echo off
setlocal

pushd "%~dp0" || (
    echo Could not open the timetable project folder.
    pause
    exit /b 1
)

where npm.cmd >nul 2>&1
if errorlevel 1 (
    echo npm was not found. Install Node.js 22 or newer, then run this file again.
    goto :startup_failed
)

set "PYTHON=python"
python -B -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1
if errorlevel 1 (
    set "PYTHON=py -3"
    py -3 -B -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1
    if errorlevel 1 (
        echo Python 3.11 or newer is required.
        goto :startup_failed
    )
)

call npm.cmd --prefix frontend run build
if errorlevel 1 goto :startup_failed

echo.
echo Starting Smart Time Table Generator. Keep this window open while using the app.
set "SEED_OPTION="
for %%F in ("data\fall-2026.real.json" "data\scheduling-assumptions.json" "data\curriculum\bscs-roadmap.official-2026.json") do (
    if not exist "%%~F" set "SEED_OPTION=--no-seed"
)
%PYTHON% -B scripts\serve.py %SEED_OPTION% --port 0 --open-browser
if errorlevel 1 goto :startup_failed
popd
exit /b 0

:startup_failed
echo.
echo Smart Time Table Generator could not start. See the message above.
popd
pause
exit /b 1
