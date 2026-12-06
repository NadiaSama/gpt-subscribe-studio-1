@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [gss] Missing .venv\Scripts\python.exe. Run: uv sync --python 3.12
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -X utf8 run_local.py %*
