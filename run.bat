@echo off
REM No delayed expansion: it would strip "!" from folder names passed as arguments
setlocal

echo ================================
echo  Valant PDF Bill Splitter
echo ================================

cd /d "%~dp0"

REM Overlapping runs are prevented by split_bills.py itself (lock file in the
REM output directory); the lock is released automatically even after Ctrl+C.

if not exist "venv\Scripts\activate.bat" (
    echo ERROR: Virtual environment not found at "%~dp0venv"
    echo Please run: python -m venv venv
    exit /b 1
)
call venv\Scripts\activate.bat

python split_bills.py %*
set PYTHON_EXIT=%ERRORLEVEL%

call deactivate 2>nul

exit /b %PYTHON_EXIT%
