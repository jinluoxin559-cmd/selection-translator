@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Creating virtual environment and installing dependencies...
    python -m venv .venv
    if errorlevel 1 goto :error
    ".venv\Scripts\pip.exe" install -r requirements.txt
    if errorlevel 1 goto :error
)

echo [2/3] Installing PyInstaller...
".venv\Scripts\pip.exe" install pyinstaller
if errorlevel 1 goto :error

echo [3/4] Building single-file EXE...
".venv\Scripts\pyinstaller.exe" --noconfirm --clean --onefile --windowed --name "SelectionTranslator" --hidden-import "pynput.mouse._win32" --hidden-import "pynput.keyboard._win32" --hidden-import "win32com.client" --hidden-import "pythoncom" main.py
if errorlevel 1 goto :error

echo [4/4] Generating dist\version.json release manifest...
".venv\Scripts\python.exe" generate_manifest.py
if errorlevel 1 goto :error

echo.
echo Build succeeded! Outputs:
echo   - %~dp0dist\SelectionTranslator.exe
echo   - %~dp0dist\version.json
echo Copy both files to your shared folder or HTTP server to publish an update for colleagues.
pause
exit /b 0

:error
echo.
echo Build failed with error code %errorlevel%.
pause
exit /b %errorlevel%