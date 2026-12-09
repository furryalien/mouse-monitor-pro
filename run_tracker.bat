@echo off
setlocal DisableDelayedExpansion
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo Project virtual environment not found. Follow Installation in README.md. 1>&2
    exit /b 1
)
pushd "%~dp0" || exit /b 1
"%~dp0.venv\Scripts\python.exe" -I "%~dp0mouse_info_app.py"
set "rc=%errorlevel%"
popd
exit /b %rc%
