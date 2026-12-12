@echo off
setlocal
cd /d "%~dp0"
start "" pythonw widget_tk.py %*
