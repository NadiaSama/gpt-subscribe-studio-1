@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [gss] 未找到 .venv\Scripts\python.exe，请先执行: uv sync --python 3.12
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -X utf8 run_local.py %*
