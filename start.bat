@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "WECHAT_DATA_ROOT=D:\Program Files\Tencent\xwechat_files"
set "PYTHONIOENCODING=utf-8"
start "" cmd /c "timeout /t 2 >nul & start http://127.0.0.1:8760"
".venv\Scripts\python.exe" app.py
pause
