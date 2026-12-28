@echo off
cd /d "%~dp0"
set "PATH=%LOCALAPPDATA%\Microsoft\WinGet\Links;%PATH%"
if not exist ".env" (
    echo Missing .env file. Copy .env.example to .env and add DISCORD_TOKEN and GEMINI_API_KEY.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -u bot.py
pause
