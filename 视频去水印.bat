@echo off
cd /d "%~dp0"
if exist "E:\python\pythonw.exe" (
    start "" "E:\python\pythonw.exe" "%~dp0dewatermark_gui.py"
    exit /b 0
)
for %%P in (pythonw.exe) do if not "%%~$PATH:P"=="" (
    start "" "%%~$PATH:P" "%~dp0dewatermark_gui.py"
    exit /b 0
)
echo ’“≤ªµΩ pythonw.exe
pause
