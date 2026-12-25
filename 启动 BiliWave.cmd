@echo off
setlocal
cd /d "%~dp0"
set BILIWAVE_HOST=127.0.0.1
set BILIWAVE_PORT=18790
set "URL=http://%BILIWAVE_HOST%:%BILIWAVE_PORT%"
set "EDGE="
for %%D in ("%ProgramFiles(x86)%" "%ProgramFiles%" "%LocalAppData%") do (
  if not defined EDGE if exist "%%~D\Microsoft\Edge\Application\msedge.exe" set "EDGE=%%~D\Microsoft\Edge\Application\msedge.exe"
)
set "READY="
for /L %%I in (0,1,15) do if not defined READY (
  curl.exe -fsS --max-time 2 --noproxy "*" "%URL%/api/health" 2>nul | findstr BiliWave >nul
  if errorlevel 1 (
    if %%I==0 (
      if exist ".runtime\Scripts\pythonw.exe" (
        start "" ".runtime\Scripts\pythonw.exe" server.py
      ) else if exist ".venv\Scripts\pythonw.exe" (
        start "" ".venv\Scripts\pythonw.exe" server.py
      ) else (
        echo Python environment not found. Run run.bat first.
        pause
        exit /b 1
      )
    )
    timeout /t 1 /nobreak >nul
  ) else (
    set "READY=1"
  )
)
if not defined READY (
  echo BiliWave did not start. Check port %BILIWAVE_PORT% and Python dependencies.
  pause
  exit /b 1
)
if defined EDGE (
  start "" "%EDGE%" --app=%URL% --window-size=1280,820
) else (
  start "" "%URL%"
)
