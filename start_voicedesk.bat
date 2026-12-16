@echo off
REM Starts VoiceDesk AI on http://127.0.0.1:8002
cd /d "%~dp0backend"
if not exist .venv (
  echo Creating virtual environment...
  python -m venv .venv
  .venv\Scripts\python.exe -m pip install -r requirements.txt
)
start "" http://127.0.0.1:8002
.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8002
