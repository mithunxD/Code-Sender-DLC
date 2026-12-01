@echo off
cd /d "%~dp0"
title Code Sender DLC — Launcher

REM ── Launch second Chrome (CDP port 9223, isolated profile) ──────────────────
echo [1/2] Starting second Chrome on CDP port 9223...
start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" ^
  --remote-debugging-port=9223 ^
  --user-data-dir="D:\Code_Sender_DLC\chrome_profile" ^
  --no-first-run ^
  --no-default-browser-check ^
  --window-size=1280,900 ^
  "https://ngsfs-india.lge.com/nxui/index.html" ^
  "https://web.whatsapp.com"

timeout /t 3 /nobreak >nul

REM ── Launch FastAPI backend on port 8001 ─────────────────────────────────────
echo [2/2] Starting Code Sender DLC backend on http://127.0.0.1:8001 ...
"C:\Users\Mithun\AppData\Local\Programs\Python\Python311\python.exe" ^
  -m uvicorn main:app --host 127.0.0.1 --port 8001

REM Window stays open if uvicorn exits
pause
