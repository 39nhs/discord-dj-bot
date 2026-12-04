#!/usr/bin/env bash
# 자동 업데이트 (djbot-update.timer 가 5분마다 root 로 실행)
#  - GitHub 에 새 커밋이 있으면 받아서 패키지 갱신 후 봇 재시작
#  - 하루에 한 번 yt-dlp 업데이트 (유튜브가 자주 바뀌어서). 버전이 바뀌면 재시작
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_USER="${DJBOT_USER:-$(stat -c %U "$APP_DIR")}"
cd "$APP_DIR"
as_user() { runuser -u "$APP_USER" -- "$@"; }

restart=0

# ---- 1) 코드 업데이트 ----
as_user git fetch --quiet origin
LOCAL="$(as_user git rev-parse HEAD)"
REMOTE="$(as_user git rev-parse '@{u}')"
if [ "$LOCAL" != "$REMOTE" ]; then
  OLD_REQ="$(sha1sum requirements.txt | cut -d' ' -f1)"
  if ! as_user git pull --ff-only --quiet; then
    echo "git pull 실패: 라즈베리파이에서 파일을 직접 고쳤다면 'git status'로 확인하세요." >&2
    exit 1
  fi
  echo "업데이트: ${LOCAL:0:7} -> ${REMOTE:0:7}"
  as_user git log --oneline "${LOCAL}..${REMOTE}" | head -n 20 || true
  if [ "$OLD_REQ" != "$(sha1sum requirements.txt | cut -d' ' -f1)" ]; then
    echo "requirements.txt 변경 → 패키지 설치"
    as_user .venv/bin/pip install -q -r requirements.txt
  fi
  restart=1
fi

# ---- 2) yt-dlp 하루 한 번 ----
STAMP="$APP_DIR/data/.ytdlp-updated"
if [ ! -f "$STAMP" ] || [ -n "$(find "$STAMP" -mmin +1440 2>/dev/null)" ]; then
  BEFORE="$(as_user .venv/bin/python -m pip show yt-dlp 2>/dev/null | awk '/^Version/{print $2}')"
  as_user .venv/bin/pip install -q -U "yt-dlp[default]" || true
  AFTER="$(as_user .venv/bin/python -m pip show yt-dlp 2>/dev/null | awk '/^Version/{print $2}')"
  as_user mkdir -p "$APP_DIR/data"
  as_user touch "$STAMP"
  if [ "$BEFORE" != "$AFTER" ]; then
    echo "yt-dlp $BEFORE -> $AFTER"
    restart=1
  fi
fi

if [ "$restart" = 1 ]; then
  systemctl restart djbot.service
  echo "봇 재시작 완료"
fi
