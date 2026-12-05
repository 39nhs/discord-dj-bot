"""DJ 디스코드 봇 실행 진입점:  python bot.py

웹 컨트롤러(기본 http://localhost:8080)가 먼저 켜지고, 거기서 봇을 켜고 끄고 DJ 패드를 조작할 수 있어요.
토큰이 .env에 있으면 봇도 바로 켜져요 (AUTO_START=0 이면 웹에서 직접 켜기).
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import sys
import threading
import time
import traceback
import webbrowser

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from djbot.web import BotRunner, LogBuffer, WebServer  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("discord.voice_state").setLevel(logging.WARNING)
if os.getenv("VOICE_DEBUG", "").strip() in ("1", "true", "yes"):
    # 음성 암호화(DAVE) 핸드셰이크 추적용. 비밀 키가 담긴 op 4 와 메인 게이트웨이 로그는 거른다.
    class _VoiceOnly(logging.Filter):
        def filter(self, r: logging.LogRecord) -> bool:
            msg = r.getMessage()
            if "'op': 4," in msg or "secret_key" in msg or "'token'" in msg:
                return False
            return r.name != "discord.gateway" or any(
                k in msg for k in ("Voice", "voice", "DAVE", "MLS", "transition", "epoch"))
    for _n in ("discord.gateway", "discord.voice_state", "discord.voice_client"):
        _lg = logging.getLogger(_n)
        _lg.setLevel(logging.DEBUG)
        _lg.addFilter(_VoiceOnly())
log = logging.getLogger("djbot")


def start_loop_watchdog(loop: asyncio.AbstractEventLoop, limit: float = 1.0) -> None:
    """이벤트 루프가 limit초 넘게 멈추면(= 명령 응답·음성 연결이 늦어짐) 그때 실행 중이던 코드를 로그에 남긴다."""
    beat = [time.monotonic()]
    loop_tid = threading.get_ident()

    async def tick() -> None:
        while True:
            beat[0] = time.monotonic()
            await asyncio.sleep(0.2)

    def watch() -> None:
        reported = 0.0
        while True:
            time.sleep(0.25)
            b = beat[0]
            lag = time.monotonic() - b
            if lag > limit and b != reported:
                reported = b
                frame = sys._current_frames().get(loop_tid)
                stack = "".join(traceback.format_stack(frame)[-8:]) if frame else "?"
                log.warning("⏳ 이벤트 루프가 %.1f초째 멈춰 있어요 (명령·음성 응답이 늦어짐). 실행 중인 코드:\n%s", lag, stack)

    loop.create_task(tick())
    threading.Thread(target=watch, name="loop-watchdog", daemon=True).start()


def _lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return None


async def amain() -> None:
    start_loop_watchdog(asyncio.get_running_loop())
    logs = LogBuffer()
    logging.getLogger().addHandler(logs)
    runner = BotRunner()
    web = WebServer(runner, logs)
    try:
        await web.start()
    except OSError as e:
        raise SystemExit(f"웹 컨트롤러를 {web.host}:{web.port} 에 열 수 없어요 ({e}). "
                         f".env 의 WEB_PORT 를 다른 번호로 바꿔 보세요.")
    print("\n" + "=" * 64)
    print(f"  🎧 웹 DJ 컨트롤러:  {web.url}")
    if web.host in ("0.0.0.0", "::"):
        ip = _lan_ip()
        if ip:
            print(f"  📱 같은 와이파이의 폰에서:  http://{ip}:{web.port}/?key={web.key}")
    print("  (이 창을 닫으면 봇도 꺼져요)")
    print("=" * 64 + "\n", flush=True)
    if runner.cfg.open_browser:
        try:
            webbrowser.open(web.url)
        except Exception:
            pass
    stop = asyncio.Event()
    if hasattr(signal, "SIGTERM"):
        try:   # systemctl restart (업데이트) 때도 정리하고 꺼지도록
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    if runner.cfg.auto_start and runner.has_token:
        await runner.start()
        web.load_resume()   # 업데이트로 재시작됐으면 같은 음성 채널로 돌아가서 듣던 곡 · 대기열 이어서
    elif not runner.has_token:
        log.info("봇 토큰이 아직 없어요. 웹 컨트롤러의 ‘설정’에서 넣어 주세요.")
    try:
        await stop.wait()
    finally:
        try:
            web.save_resume()
        except Exception:
            log.exception("이어 틀기 정보 저장 실패")
        await runner.stop()
        await web.close()


def main() -> None:
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
