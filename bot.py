"""DJ 디스코드 봇 실행 진입점:  python bot.py

웹 컨트롤러(기본 http://localhost:8080)가 먼저 켜지고, 거기서 봇을 켜고 끄고 DJ 패드를 조작할 수 있어요.
토큰이 .env에 있으면 봇도 바로 켜져요 (AUTO_START=0 이면 웹에서 직접 켜기).
"""
from __future__ import annotations

import asyncio
import logging
import socket
import sys
import webbrowser

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from djbot.web import BotRunner, LogBuffer, WebServer  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("discord.voice_state").setLevel(logging.WARNING)
log = logging.getLogger("djbot")


def _lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return None


async def amain() -> None:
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
    if runner.cfg.auto_start and runner.has_token:
        await runner.start()
    elif not runner.has_token:
        log.info("봇 토큰이 아직 없어요. 웹 컨트롤러의 ‘설정’에서 넣어 주세요.")
    try:
        await asyncio.Event().wait()
    finally:
        await runner.stop()
        await web.close()


def main() -> None:
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
