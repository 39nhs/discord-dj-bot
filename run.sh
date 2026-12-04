#!/usr/bin/env bash
# 맥/리눅스에서 직접 실행 (라즈베리파이 상시 운영은 deploy/install.sh 사용)
set -e
cd "$(dirname "$0")"
[ -f .env ] || cp .env.example .env
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
.venv/bin/pip install -q -U yt-dlp
exec .venv/bin/python bot.py
