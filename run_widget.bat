@echo off
setlocal
cd /d "%~dp0"
pythonw -X jit -c "pass" >nul 2>&1
if not errorlevel 1 (
  start "" pythonw -X jit widget_tk.py %*
) else (
  start "" pythonw widget_tk.py %*
)
