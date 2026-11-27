@echo off
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
where pythonw >nul 2>nul
if errorlevel 1 (
  where python >nul 2>nul
  if errorlevel 1 (
    echo [ERROR] Python 3.11+ was not found in PATH.
    pause
    exit /b 1
  )
  start "" python -m cursor_data_manager ui
) else (
  start "" pythonw -m cursor_data_manager ui
)
