@echo off
cd /d "%~dp0"
if not exist .env copy .env.example .env >nul
if not exist .venv\Scripts\python.exe (
  echo [*] Creating virtual environment...
  python -m venv .venv || (echo [!] Install Python 3.10+ first: https://www.python.org/downloads/ & pause & exit /b 1)
  .venv\Scripts\python.exe -m pip install --upgrade pip
)
.venv\Scripts\python.exe -m pip install -q -r requirements.txt || (pause & exit /b 1)
rem keep yt-dlp up to date (YouTube changes often)
.venv\Scripts\python.exe -m pip install -q -U yt-dlp
echo [*] Web DJ controller opens in your browser. Put the bot token in Settings there.
.venv\Scripts\python.exe bot.py
pause
