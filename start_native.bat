@echo off
setlocal
cd /d "%~dp0"
set "PYTHONIOENCODING=utf-8"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -B "experiments\native_state_monitor\native_app.py" %*
) else (
    py -3 -B "experiments\native_state_monitor\native_app.py" %*
)
if errorlevel 1 (
    echo.
    echo HELLDIVER Native test did not start. Please keep this error message.
    pause
)
endlocal
