@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem Silent background start: no console window stays open after this line.
start "" wscript.exe "%~dp0start_silent.vbs"
exit /b
