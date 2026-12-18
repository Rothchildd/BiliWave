@echo off
cd /d "%~dp0"
set BILIWAVE_HOST=127.0.0.1
set BILIWAVE_PORT=18790
curl.exe -fsS --noproxy "*" http://127.0.0.1:18790/api/health 2>nul | findstr BiliWave >nul
if errorlevel 1 (
  start "" ".runtime\Scripts\pythonw.exe" server.py
  timeout /t 2 /nobreak >nul
)
start "" "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --app=http://127.0.0.1:18790 --window-size=1280,820
