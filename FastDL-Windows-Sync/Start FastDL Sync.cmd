@echo off
cd /d "%~dp0"
python "%~dp0fastdl_windows_sync.py" %*
if errorlevel 1 pause
