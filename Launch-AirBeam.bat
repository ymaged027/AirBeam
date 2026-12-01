@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul
if %ERRORLEVEL% EQU 0 (
    start "" pythonw "%~dp0desktop-sender\sender.py" %*
    exit /b 0
)
if exist "%LOCALAPPDATA%\Python\pythoncore-3.14-64\pythonw.exe" (
    start "" "%LOCALAPPDATA%\Python\pythoncore-3.14-64\pythonw.exe" "%~dp0desktop-sender\sender.py" %*
    exit /b 0
)
python "%~dp0desktop-sender\sender.py" %*
