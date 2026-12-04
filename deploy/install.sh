#!/usr/bin/env bash
# 라즈베리파이(또는 리눅스 서버) 설치 스크립트
#   git clone <이 저장소> ~/discord-dj-bot && cd ~/discord-dj-bot && bash deploy/install.sh
# 하는 일: 패키지 설치 → 파이썬 가상환경 → .env 준비 → systemd 서비스(자동 시작) + 자동 업데이트 타이머 등록
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_USER="${SUDO_USER:-$(id -un)}"
APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6)"
cd "$APP_DIR"

if [ "$(id -u)" -eq 0 ] && [ -z "${SUDO_USER:-}" ]; then
  echo "root 말고 평소 쓰는 계정으로 실행해 주세요 (필요할 때 sudo를 물어봐요)." >&2
  exit 1
fi

echo "==> [1/5] 시스템 패키지 설치 (ffmpeg, git, python)"
sudo apt-get update -y
sudo apt-get install -y git python3 python3-venv python3-dev build-essential ffmpeg libffi-dev libsodium-dev curl unzip openssl

echo "==> [2/5] Deno 설치 (유튜브 재생에 필요한 자바스크립트 런타임)"
if ! command -v deno >/dev/null 2>&1 && [ ! -x "$APP_HOME/.deno/bin/deno" ]; then
  curl -fsSL https://deno.land/install.sh | sh -s -- -y --no-modify-path
else
  echo "    이미 있어요"
fi

echo "==> [3/5] 파이썬 가상환경 + 패키지"
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
.venv/bin/pip install -q -U "yt-dlp[default]"

echo "==> [4/5] .env 설정"
if [ ! -f .env ]; then
  cp .env.example .env
fi
setenv() {  # .env 의 KEY=값 바꾸기 (없으면 추가)
  if grep -q "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else echo "$1=$2" >> .env; fi
}
getenv() { grep -E "^$1=" .env | head -n1 | cut -d= -f2- || true; }
setenv WEB_HOST 0.0.0.0
setenv WEB_OPEN_BROWSER 0
if [ -z "$(getenv WEB_PASSWORD)" ]; then
  setenv WEB_PASSWORD "$(openssl rand -base64 18 | tr -d '/+=' | cut -c1-20)"
fi
chmod 600 .env

echo "==> [5/5] systemd 서비스 등록 (부팅 시 자동 실행 + 5분마다 GitHub 확인해서 자동 업데이트)"
render() {
  sed -e "s|__USER__|$APP_USER|g" -e "s|__DIR__|$APP_DIR|g" -e "s|__HOME__|$APP_HOME|g" "$1"
}
render deploy/djbot.service        | sudo tee /etc/systemd/system/djbot.service >/dev/null
render deploy/djbot-update.service | sudo tee /etc/systemd/system/djbot-update.service >/dev/null
sudo cp deploy/djbot-update.timer /etc/systemd/system/djbot-update.timer
chmod +x deploy/*.sh run.sh
sudo systemctl daemon-reload
sudo systemctl enable --now djbot.service
sudo systemctl enable --now djbot-update.timer

IP="$(hostname -I | awk '{print $1}')"
PORT="$(getenv WEB_PORT)"; PORT="${PORT:-8080}"
echo
echo "================================================================"
echo " 설치 끝! 봇이 백그라운드에서 돌아가요 (재부팅해도 자동으로 켜져요)."
echo
echo " 웹 DJ 컨트롤러:  http://$IP:$PORT/?key=$(getenv WEB_PASSWORD)"
if [ -z "$(getenv DISCORD_TOKEN)" ]; then
  echo
  echo " ⚠️  아직 봇 토큰이 없어요. 아래처럼 넣고 재시작하세요:"
  echo "     nano $APP_DIR/.env          (DISCORD_TOKEN= 뒤에 붙여넣기)"
  echo "     sudo systemctl restart djbot"
fi
echo
echo " 로그 보기:      journalctl -u djbot -f"
echo " 재시작:         sudo systemctl restart djbot"
echo " 자동 업데이트:  journalctl -u djbot-update   (5분마다 GitHub 확인)"
echo "================================================================"
