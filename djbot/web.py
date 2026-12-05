"""웹 DJ 컨트롤러: 봇 켜기/끄기 + 실시간(WebSocket) DJ 패드.

브라우저 ⇄ /ws 로 JSON을 주고받는다.
  서버 → 브라우저: {"t": "hello"|"state"|"search"|"toast"|"logs", ...}
  브라우저 → 서버: {"op": "...", ...}
"""
from __future__ import annotations

import asyncio
import base64
import collections
import hmac
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

import discord
from aiohttp import WSMsgType, web

from .config import ROOT, Config, set_env_value
from .effects import BUILTIN_SCENES, EQ_LABELS, EQ_PRESETS, FX, GENRES, SCENE_GENRE, SCENE_LABELS, EffectState, fmt_time

_SCENE_STATES = {k: EffectState.from_dict(v).to_dict() for k, v in BUILTIN_SCENES.items()}
from .deck import LOOP_BEATS
from .instrument import INSTRUMENTS, catalog as instrument_catalog
from .launchpad import BUILTIN_KITS, PadBank
from .player import BUILTIN_SFX, TRANSITIONS, GuildPlayer
from .sources import ResolveError, Track
from .storage import Store

log = logging.getLogger("djbot.web")

WEB_DIR = ROOT / "web"
COOKIE = "djkey"
PRESET_NAME_RE = re.compile(r"^[\w가-힣 \-]{1,32}$")
TOKEN_RE = re.compile(r"^[\w-]{20,}\.[\w-]{4,}\.[\w-]{20,}$")
REC_NAME_RE = re.compile(r"^[\w가-힣-]+\.mp3$")


class OpError(Exception):
    pass


# ====================================================================== 로그 버퍼
class LogBuffer(logging.Handler):
    def __init__(self, size: int = 300) -> None:
        super().__init__(level=logging.INFO)
        self.lines: collections.deque[tuple[int, str, str]] = collections.deque(maxlen=size)
        self.seq = 0
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.seq += 1
            self.lines.append((self.seq, record.levelname, self.format(record)))
        except Exception:
            pass

    def since(self, seq: int) -> list[tuple[int, str, str]]:
        return [x for x in self.lines if x[0] > seq]


# ====================================================================== 봇 실행기
class BotRunner:
    """디스코드 봇을 켜고 끈다. 끈 뒤 다시 켜면 새 클라이언트를 만든다."""

    def __init__(self) -> None:
        self.cfg = Config.load()
        self.store = Store(self.cfg.data_dir / "guilds.json")
        self.pads = PadBank(self.cfg.ffmpeg, self.cfg.sfx_dir / "launchpad")
        (self.cfg.sfx_dir / "launchpad").mkdir(exist_ok=True)
        self.pads.warm(next(iter(BUILTIN_KITS)))
        # 건반 악기 실제 녹음 샘플 (sfx/instruments/ 에 있으면 백그라운드에서 불러 둠, 없으면 합성음)
        from . import instrument
        from .sampler import SampleBank
        instrument.BANK = SampleBank(self.cfg.ffmpeg, self.cfg.sfx_dir / "instruments")
        instrument.BANK.on_ready = self.pads.clear_synth
        instrument.BANK.start()
        self.bot = None
        self.task: asyncio.Task | None = None
        self.status = "offline"  # offline | starting | online | stopping | error
        self.error: str | None = None
        self.note: str | None = None      # 켜져 있지만 알려 줄 것 (예: 메시지 내용 인텐트 꺼짐)
        self._net_fails = 0               # 네트워크 문제로 연속 실패한 횟수 (다시 켜기 간격)

    @property
    def has_token(self) -> bool:
        return bool(os.getenv("DISCORD_TOKEN", "").strip())

    def _ready(self, _bot) -> None:
        self.status = "online"
        self.error = None
        self._net_fails = 0

    async def start(self, message_content: bool = True) -> None:
        from .client import DJBot

        if self.status in ("starting", "online", "stopping"):
            return
        self.cfg = Config.load()
        if not self.cfg.token:
            self.status, self.error = "error", "봇 토큰이 없어요. 설정에서 토큰을 넣어 주세요."
            return
        self.status, self.error = "starting", None
        self.note = None if message_content else (
            "개발자 포털 → Bot → MESSAGE CONTENT INTENT 가 꺼져 있어서, 채팅 신청은 @봇 멘션으로만 돼요.")
        bot = DJBot(self.cfg, self.store, self._ready, self.pads, message_content=message_content)
        self.bot = bot
        self.task = asyncio.create_task(self._run(bot, self.cfg.token))

    async def _run(self, bot, token: str) -> None:
        err = None
        retry = False
        net = False
        try:
            await bot.start(token)
        except discord.LoginFailure:
            err = "토큰이 올바르지 않아요. 개발자 포털에서 Reset Token 후 다시 넣어 주세요."
        except discord.PrivilegedIntentsRequired:
            if bot.intents.message_content:
                retry = True   # 메시지 내용 인텐트 없이 다시 켜기
            else:
                err = "개발자 포털에서 필요한 인텐트가 꺼져 있어요."
        except asyncio.CancelledError:
            pass
        except Exception as e:  # 네트워크 등 → 잠깐 인터넷(DNS)이 끊긴 경우가 많아서 알아서 다시 켬
            log.exception("봇 실행 오류")
            err = f"{type(e).__name__}: {e}"
            net = True
        finally:
            if not bot.is_closed():
                try:
                    await bot.close()
                except Exception:
                    pass
            if self.bot is bot:
                self.bot = None
                self.status = "error" if err else "offline"
                self.error = err
                if retry:
                    log.warning("MESSAGE CONTENT 인텐트가 꺼져 있어요 → 그 인텐트 없이 다시 켜요 "
                                "(채팅 신청은 @봇 멘션으로만 동작). 개발자 포털 → Bot 에서 켜면 제목만 써도 돼요.")
                    asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self.start(False)))
                elif net:
                    delay = min(60, 5 * 2 ** self._net_fails)
                    self._net_fails += 1
                    self.error = f"디스코드 연결 실패 → {delay}초 뒤 다시 켜요 ({err[:80]})"
                    log.warning("디스코드 연결 실패 → %d초 뒤 다시 켜기 (%d번째)", delay, self._net_fails)
                    asyncio.ensure_future(self._retry_start(delay, bot.intents.message_content))
                else:
                    log.info("봇 꺼짐%s", f" ({err})" if err else "")

    async def _retry_start(self, delay: float, message_content: bool) -> None:
        await asyncio.sleep(delay)
        if self.bot is None and self.status == "error":   # 그 사이 사람이 끄거나 켜지 않았으면
            await self.start(message_content)

    async def stop(self) -> None:
        bot, task = self.bot, self.task
        if bot is None:
            return
        self.status = "stopping"
        try:
            await bot.shutdown()
        except Exception:
            log.exception("봇 종료 오류")
        if task:
            try:
                await asyncio.wait_for(task, 10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                task.cancel()
        self.bot = None
        self.status = "offline"


# ====================================================================== 직렬화
def track_dict(t: Track) -> dict:
    return {
        "qid": str(id(t)), "title": t.title, "author": t.author, "duration": t.duration,
        "thumb": t.thumbnail, "link": t.link, "live": t.is_live, "source": t.source, "auto": t.auto,
    }


def catalog() -> dict:
    return {
        "fx": [{"key": f.key, "label": f.label, "emoji": f.emoji, "desc": f.desc, "rate": f.tempo != 1.0}
               for f in FX.values()],
        "scenes": [{"key": k, "label": v, "genre": SCENE_GENRE[k]} for k, v in SCENE_LABELS.items()],
        "genres": [{"key": g["key"], "label": g["label"], "emoji": g["emoji"], "hue": g["hue"]} for g in GENRES],
        "eq_labels": EQ_LABELS,
        "eq_presets": {k: v for k, v in EQ_PRESETS.items()},
        "loop_beats": LOOP_BEATS,
        "transitions": [{"key": k, "label": v} for k, v in TRANSITIONS.items()],
        "instruments": instrument_catalog(),
    }


class Conn:
    def __init__(self, ws: web.WebSocketResponse) -> None:
        self.ws = ws
        self.guild_id: int | None = None
        self.last_key = ""
        self.last_sent = 0.0
        self.log_seq = 0
        self.search: list[Track] = []
        self.trusted = False  # 같은 기기 또는 HTTPS 접속 (토큰 변경 허용)
        self.lock = asyncio.Lock()


# ====================================================================== 웹 서버
class WebServer:
    def __init__(self, runner: BotRunner, logs: LogBuffer) -> None:
        self.runner = runner
        self.logs = logs
        cfg = runner.cfg
        self.host, self.port = cfg.web_host, cfg.web_port
        self.key = cfg.web_password or self._load_key(cfg.data_dir)
        self.conns: set[Conn] = set()
        self._fails: dict[str, collections.deque] = {}
        if self.host not in ("127.0.0.1", "localhost", "::1") and len(self.key) < 12:
            log.warning("⚠️ 외부 접속이 열려 있는데 WEB_PASSWORD 가 짧아요 (12자 이상 권장).")
        self._kick = asyncio.Event()
        self._fx_pending: set[int] = set()
        self._holds: dict[int, tuple[EffectState, list[str]]] = {}
        self._site: web.TCPSite | None = None
        self._loop_task: asyncio.Task | None = None
        self._rec_cache: tuple[float, list] = (-1.0, [])
        self._hp_sinks: dict[int, list] = {}

    @staticmethod
    def _load_key(data_dir: Path) -> str:
        p = data_dir / "web_key.txt"
        try:
            k = p.read_text(encoding="utf-8").strip()
            if len(k) >= 12:
                return k
        except FileNotFoundError:
            pass
        k = secrets.token_urlsafe(12)
        p.write_text(k, encoding="utf-8")
        return k

    @property
    def url(self) -> str:
        host = "localhost" if self.host in ("127.0.0.1", "0.0.0.0", "::", "localhost") else self.host
        return f"http://{host}:{self.port}/?key={self.key}"

    async def start(self) -> None:
        app = web.Application(middlewares=[self._security_headers])
        app.router.add_get("/", self.index)
        app.router.add_get("/ws", self.ws_handler)
        app.router.add_get("/ws/hp", self.hp_handler)
        app.router.add_get("/static/{name}", self.static)
        app.router.add_get("/rec/{name}", self.recording)
        self._app_runner = web.AppRunner(app, access_log=None)
        await self._app_runner.setup()
        self._site = web.TCPSite(self._app_runner, self.host, self.port)
        await self._site.start()
        self._loop_task = asyncio.create_task(self._push_loop())

    async def close(self) -> None:
        if self._loop_task:
            self._loop_task.cancel()
        for c in list(self.conns):
            await c.ws.close()
        await self._app_runner.cleanup()

    # ------------------------------------------------------------------ HTTP
    @web.middleware
    async def _security_headers(self, request: web.Request, handler):
        resp = await handler(request)
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    def _authed(self, request: web.Request) -> bool:
        return hmac.compare_digest(request.cookies.get(COOKIE, ""), self.key)

    @staticmethod
    def _is_local(request: web.Request) -> bool:
        return request.remote in ("127.0.0.1", "::1")

    def _is_https(self, request: web.Request) -> bool:
        # 같은 기기의 리버스 프록시(Caddy/nginx)가 붙여 준 헤더만 믿는다
        fwd = request.headers.get("X-Forwarded-Proto", "") if self._is_local(request) else ""
        return request.secure or fwd.lower() == "https"

    def _client_ip(self, request: web.Request) -> str:
        if self._is_local(request) and request.headers.get("X-Forwarded-For"):
            return request.headers["X-Forwarded-For"].split(",")[0].strip()
        return request.remote or "?"

    def _too_many_fails(self, ip: str) -> bool:
        now = time.monotonic()
        q = self._fails.setdefault(ip, collections.deque())
        while q and now - q[0] > 600:
            q.popleft()
        return len(q) >= 10

    async def index(self, request: web.Request) -> web.StreamResponse:
        key = request.query.get("key")
        if key is not None:
            ip = self._client_ip(request)
            if self._too_many_fails(ip):
                return web.Response(status=429, text="틀린 키를 너무 많이 넣었어요. 10분 뒤에 다시 해 주세요.")
            if hmac.compare_digest(key, self.key):
                resp = web.HTTPFound("/")
                resp.set_cookie(COOKIE, self.key, httponly=True, samesite="Strict", max_age=60 * 60 * 24 * 365,
                                secure=self._is_https(request))
                raise resp
            self._fails[ip].append(time.monotonic())
            log.warning("웹 컨트롤러: 틀린 접속 키 (%s)", ip)
            return web.Response(text=LOGIN_HTML.replace("{{ERR}}", "키가 맞지 않아요."), content_type="text/html")
        if not self._authed(request):
            return web.Response(text=LOGIN_HTML.replace("{{ERR}}", ""), content_type="text/html")
        return web.FileResponse(WEB_DIR / "index.html")

    async def static(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        if not re.fullmatch(r"[\w.-]+\.(js|css|svg|png)", name):
            raise web.HTTPNotFound()
        p = WEB_DIR / name
        if not p.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(p)

    def _rec_dir(self) -> Path:
        d = self.runner.cfg.data_dir / "recordings"
        d.mkdir(exist_ok=True)
        return d

    async def recording(self, request: web.Request) -> web.StreamResponse:
        if not self._authed(request):
            raise web.HTTPForbidden()
        name = request.match_info["name"]
        p = self._rec_dir() / name
        if not REC_NAME_RE.match(name) or not p.is_file():
            raise web.HTTPNotFound()
        from urllib.parse import quote
        return web.FileResponse(p, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    def recordings(self) -> list[dict]:
        d = self._rec_dir()
        try:
            mt = d.stat().st_mtime
        except OSError:
            return []
        if self._rec_cache[0] == mt:
            return self._rec_cache[1]
        out = []
        for f in sorted(d.glob("*.mp3"), key=lambda x: x.stat().st_mtime, reverse=True)[:30]:
            st = f.stat()
            out.append({"name": f.name, "mb": round(st.st_size / 1e6, 1), "at": int(st.st_mtime)})
        self._rec_cache = (mt, out)
        return out

    def _origin_ok(self, request: web.Request) -> bool:
        origin = request.headers.get("Origin")
        if not origin:
            return True
        return origin.split("://", 1)[-1] == request.host

    async def hp_handler(self, request: web.Request) -> web.StreamResponse:
        """헤드폰(미리 듣기) 오디오: 24kHz 스테레오 16bit PCM을 100ms씩 바이너리로 보냄.
        ?guild=<id> 의 믹서에 붙는다. 여러 브라우저가 같이 들을 수 있음."""
        if not self._authed(request) or not self._origin_ok(request):
            raise web.HTTPForbidden()
        bot = self._bot()
        try:
            gid = int(request.query.get("guild", "0"))
        except ValueError:
            raise web.HTTPBadRequest()
        g = bot.get_guild(gid) if bot else None
        if g is None:
            raise web.HTTPNotFound()
        p = bot.manager.get(g)
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=4096)
        await ws.prepare(request)
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=50)
        sinks = self._hp_sinks.setdefault(gid, [])
        buf: list[bytes] = []

        def push(b: bytes) -> None:
            try:
                q.put_nowait(b)
            except asyncio.QueueFull:   # 느린 접속: 오래된 것 버림
                try:
                    q.get_nowait()
                    q.put_nowait(b)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

        def sink(b: bytes) -> None:    # 오디오 스레드에서 20ms마다
            buf.append(b)
            if len(buf) >= 5:
                chunk = b"".join(buf)
                buf.clear()
                loop.call_soon_threadsafe(push, chunk)

        sinks.append(sink)
        self._install_hp(p, gid)

        async def sender() -> None:
            while not ws.closed:
                data = await q.get()
                try:
                    await ws.send_bytes(data)
                except (ConnectionError, RuntimeError):
                    return
        task = asyncio.create_task(sender())
        try:
            async for _ in ws:
                pass
        finally:
            task.cancel()
            if sink in sinks:
                sinks.remove(sink)
            self._install_hp(p, gid)
        return ws

    def _install_hp(self, p: GuildPlayer, gid: int) -> None:
        sinks = list(self._hp_sinks.get(gid, []))
        if not sinks:
            p.mixer.hp_sink = None
        elif len(sinks) == 1:
            p.mixer.hp_sink = sinks[0]
        else:
            def fan(b: bytes) -> None:
                for s in sinks:
                    s(b)
            p.mixer.hp_sink = fan

    async def ws_handler(self, request: web.Request) -> web.StreamResponse:
        if not self._authed(request) or not self._origin_ok(request):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=64 * 1024)
        await ws.prepare(request)
        c = Conn(ws)
        c.trusted = self._is_local(request) or self._is_https(request)
        self.conns.add(c)
        try:
            await self._send(c, {"t": "hello", "catalog": {**catalog(), "kits": self.runner.pads.catalog()}})
            await self._push(c, force=True)
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                    op = str(data.get("op", ""))
                except (ValueError, AttributeError):
                    continue
                asyncio.create_task(self._handle(c, op, data))
        finally:
            self.conns.discard(c)
        return ws

    async def _send(self, c: Conn, obj: dict) -> None:
        if c.ws.closed:
            return
        try:
            await c.ws.send_str(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
        except (ConnectionError, RuntimeError):
            pass

    # ------------------------------------------------------------------ 상태 푸시
    def kick(self) -> None:
        self._kick.set()

    async def _push_loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._kick.wait(), 0.25)
            except asyncio.TimeoutError:
                pass
            self._kick.clear()
            for c in list(self.conns):
                try:
                    await self._push(c)
                except Exception:
                    log.exception("상태 전송 실패")

    async def _push(self, c: Conn, force: bool = False) -> None:
        state = self.build_state(c)
        key = json.dumps({k: v for k, v in state.items() if k != "pos"}, ensure_ascii=False, sort_keys=True,
                         default=str)
        now = time.monotonic()
        if force or key != c.last_key or now - c.last_sent > 2.0:
            c.last_key, c.last_sent = key, now
            await self._send(c, {"t": "state", **state})
        new_logs = self.logs.since(c.log_seq)
        if new_logs:
            c.log_seq = new_logs[-1][0]
            await self._send(c, {"t": "logs", "lines": [[lv, tx] for _, lv, tx in new_logs[-100:]]})

    def _bot(self):
        b = self.runner.bot
        return b if (b is not None and self.runner.status == "online" and b.manager) else None

    def build_state(self, c: Conn) -> dict:
        r = self.runner
        bot = self._bot()
        st: dict[str, Any] = {
            "bot": {
                "status": r.status, "error": r.error, "has_token": r.has_token,
                "note": r.note if bot else None,
                "user": str(bot.user) if bot and bot.user else None,
                "avatar": bot.user.display_avatar.url if bot and bot.user else None,
                "invite": getattr(bot, "invite_url", None) if bot else None,
            },
            "guilds": [], "guild": None, "voice": [], "player": None, "pos": None,
        }
        if not bot:
            return st
        guilds = sorted(bot.guilds, key=lambda g: g.name.lower())
        st["guilds"] = [{"id": str(g.id), "name": g.name, "icon": g.icon.url if g.icon else None} for g in guilds]
        g = bot.get_guild(c.guild_id) if c.guild_id else None
        if g is None and guilds:
            # 봇이 음성 채널에 있는 서버를 우선 선택
            playing = [x for x in guilds if bot.manager.peek(x.id) and bot.manager.peek(x.id).vc]
            g = (playing or guilds)[0]
            c.guild_id = g.id
        if g is None:
            return st
        st["guild"] = str(g.id)
        st["voice"] = [
            {"id": str(ch.id), "name": ch.name,
             "members": [m.display_name for m in ch.members if not m.bot][:12]}
            for ch in g.voice_channels + list(g.stage_channels)
        ]
        p = bot.manager.peek(g.id)
        store = r.store
        presets = sorted(store.presets(g.id).keys())
        sfx = {k: v[0] for k, v in BUILTIN_SFX.items()}
        if p is None:
            st["player"] = {
                "connected": False, "channel": None, "current": None, "paused": False, "loading": False,
                "tempo": 1.0, "volume": store.setting(g.id, "volume", r.cfg.default_volume),
                "crossfade": store.setting(g.id, "crossfade", r.cfg.default_crossfade),
                "headroom": store.setting(g.id, "headroom", -12.0),
                "autoplay": bool(store.setting(g.id, "autoplay", False)), "repeat": "off",
                "sfx_volume": store.setting(g.id, "sfx_volume", 80), "queue": [], "queue_len": 0,
                "history_len": 0, "effects": EffectState().to_dict(), "presets": presets,
                "sfx": [{"key": k, "label": v} for k, v in sfx.items()], "holding": [],
                "dj": {"bpm": None, "key": None, "camelot": None, "analyzing": False, "filter": 0.0,
                       "iso": [1.0, 1.0, 1.0], "kill": [False] * 3, "loop": {"on": False, "beats": None, "slip": False},
                       "cues": [None] * 8, "rec": {"on": False, "sec": 0, "file": None},
                       "sponsorblock": bool(store.setting(g.id, "sponsorblock", r.cfg.sponsorblock)),
                       "playlists": [{"name": k, "count": len(v)} for k, v in sorted(store.playlists(g.id).items())]},
            }
            st["recordings"] = self.recordings()
            return st
        hold = self._holds.get(g.id)
        st["player"] = {
            "connected": bool(p.vc and p.vc.is_connected()),
            "channel": str(p.vc.channel.id) if p.vc and p.vc.channel else None,
            "current": track_dict(p.current) if p.current else None,
            "paused": p.is_paused, "loading": p.loading, "tempo": p.effects.tempo(),
            "volume": p.volume, "crossfade": p.crossfade, "autoplay": p.autoplay, "repeat": p.repeat,
            "headroom": p.headroom,
            "sfx_volume": round(p.mixer.sfx_volume * 100),
            "queue": [track_dict(t) for t in p.queue[:100]], "queue_len": len(p.queue),
            # 대기열이 비었을 때 지금 곡이 끝나면 나올 자동재생 곡 (대기열에는 안 들어 있음, 보여 주기만)
            "auto_next": track_dict(p._auto_pick) if p._auto_pick is not None and p.autoplay and not p.queue else None,
            "history_len": len(p.history), "effects": p.effects.to_dict(), "presets": presets,
            "sfx": [{"key": k, "label": v} for k, v in p.sfx_names().items()],
            "holding": list(hold[1]) if hold else [],
            "scene": next((k for k, v in _SCENE_STATES.items() if v == p.effects.to_dict()), None),
            "dj": p.dj_state(),
            "voice_info": p.voice_info(),
            "beat": p.beat_state(),
            "keys": p.keys_state(),
            "ab": list(p.ab) if p.ab else None,
        }
        st["recordings"] = self.recordings()
        st["pos"] = p.position() if p.current else None
        return st

    # ------------------------------------------------------------------ 명령 처리
    async def _handle(self, c: Conn, op: str, d: dict) -> None:
        fn = getattr(self, f"op_{op}", None)
        if fn is None:
            return
        try:
            async with c.lock if op in ("play", "add_result", "search") else _nullctx():
                msg = await fn(c, d)
            if msg:
                await self._send(c, {"t": "toast", "level": "ok", "msg": msg})
        except (OpError, ResolveError, ValueError) as e:
            await self._send(c, {"t": "toast", "level": "error", "msg": str(e)})
        except Exception as e:
            log.exception("웹 명령 오류 (%s)", op)
            await self._send(c, {"t": "toast", "level": "error", "msg": f"오류: {type(e).__name__}: {e}"})
        finally:
            self.kick()

    # ---- 봇 켜고 끄기 / 설정 ----
    async def op_ping(self, c: Conn, d: dict) -> None:
        await self._send(c, {"t": "pong", "id": d.get("id")})

    async def op_start_bot(self, c: Conn, d: dict) -> str | None:
        await self.runner.start()
        if self.runner.status == "error":
            raise OpError(self.runner.error or "봇을 켤 수 없어요.")
        return "봇을 켜는 중이에요…"

    async def op_stop_bot(self, c: Conn, d: dict) -> str:
        await self.runner.stop()
        self._holds.clear()
        return "봇을 껐어요."

    def _snapshot(self) -> list:
        """음성 채널에 있는 서버마다 (서버, 음성 채널, 글 채널, 지금 곡 + 대기열, 재생 위치)."""
        snap = []
        bot = self._bot()
        if bot and getattr(bot, "manager", None):
            for p in list(bot.manager.players.values()):
                if p.vc and p.vc.channel:
                    tracks = ([p.current.copy()] if p.current else []) + [t.copy() for t in p.queue]
                    snap.append((p.guild.id, p.vc.channel.id, getattr(p.text_channel, "id", None),
                                 tracks, p.position() if p.current else 0.0))
        return snap

    RESUME_FIELDS = ("title", "url", "query", "duration", "author", "thumbnail", "source",
                     "requester_id", "video_id", "is_live", "auto")

    def save_resume(self) -> None:
        """프로그램이 꺼질 때(업데이트 재시작 등) 음성 채널 · 대기열을 파일에 남김 → 다시 켜지면 이어서."""
        snap = self._snapshot()
        path = self.runner.cfg.data_dir / "resume.json"
        if not snap:
            return
        data = {"at": time.time(), "snap": [
            [gid, cid, tid, [{k: getattr(t, k) for k in self.RESUME_FIELDS} for t in tracks[:500]], pos]
            for gid, cid, tid, tracks, pos in snap]}
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        log.info("꺼지기 전 음성 채널 · 대기열 저장 (%d개 서버)", len(snap))

    def load_resume(self) -> None:
        path = self.runner.cfg.data_dir / "resume.json"
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            path.unlink()
            if time.time() - float(data.get("at", 0)) > 15 * 60:
                return   # 너무 오래전에 꺼졌으면 이어 틀지 않음
            snap = [(int(g), int(c), int(t) if t else None, [Track(**tr) for tr in tracks], float(pos))
                    for g, c, t, tracks, pos in data.get("snap", [])]
        except Exception:
            log.exception("이어 틀기 정보 읽기 실패")
            return
        if snap:
            asyncio.create_task(self._rejoin(snap))

    async def op_restart_bot(self, c: Conn, d: dict) -> str:
        # 음성 채널에 있던 서버는 재시작 뒤 같은 채널에 다시 들어가서 듣던 곡(위치 포함)과 대기열을 이어서 튼다
        snap = self._snapshot()
        await self.runner.stop()
        self._holds.clear()
        await self.runner.start()
        if snap:
            asyncio.create_task(self._rejoin(snap))
            return "봇을 다시 켜는 중이에요… 켜지면 음성 채널에 다시 들어가서 이어서 틀어요."
        return "봇을 다시 켜는 중이에요…"

    async def _rejoin(self, snap: list) -> None:
        for _ in range(1200):           # 최대 10분 기다림 (인터넷이 잠깐 끊겨도 봇이 다시 켜질 때까지)
            await asyncio.sleep(0.5)
            bot = self._bot()
            if self.runner.status == "online" and bot and bot.is_ready() and bot.manager:
                break
            if self.runner.status == "offline" and self.runner.bot is None:
                return   # 사람이 끈 경우만 포기 (연결 실패는 알아서 다시 켜므로 기다림)
        else:
            return
        for gid, cid, tid, tracks, pos in snap:
            try:
                g = bot.get_guild(gid)
                ch = g.get_channel(cid) if g else None
                if ch is None or not [m for m in ch.members if not m.bot]:
                    continue
                p = bot.manager.get(g)
                if tid and g.get_channel(tid):
                    p.text_channel = g.get_channel(tid)
                await p.connect(ch)
                if tracks:
                    await p.enqueue(tracks)
                    if pos > 3 and p.current is not None and not p.current.is_live:
                        await p.seek(pos)
                log.info("재시작 후 음성 채널 복귀: %s / %s (%d곡)", g.name, ch.name, len(tracks))
            except Exception:
                log.exception("재시작 후 음성 채널 복귀 실패")
        self.kick()

    async def op_voice_reconnect(self, c: Conn, d: dict) -> str:
        p = self._player(c, need_vc=True)
        if not await p.reconnect_voice():
            raise OpError("봇이 음성 채널에 없어요.")
        return "음성 연결을 새로 맺었어요."

    async def op_set_token(self, c: Conn, d: dict) -> str:
        if not c.trusted:
            raise OpError("인터넷(HTTP)으로 접속한 상태에서는 토큰을 바꿀 수 없어요 (도청 위험). "
                          "봇을 켠 기기에서 직접 .env 에 넣거나, HTTPS로 접속해 주세요.")
        token = str(d.get("token", "")).strip()
        if token.lower().startswith("bot "):
            token = token[4:].strip()
        if not TOKEN_RE.match(token):
            raise OpError("토큰 모양이 이상해요. 개발자 포털 → Bot → Reset Token 으로 받은 값을 그대로 붙여넣어 주세요.")
        guild = str(d.get("dev_guild", "")).strip()
        if guild and not guild.isdigit():
            raise OpError("서버 ID는 숫자만 넣어 주세요.")
        set_env_value("DISCORD_TOKEN", token)
        if "dev_guild" in d:
            set_env_value("DEV_GUILD_ID", guild)
        await self.runner.stop()
        await self.runner.start()
        return "토큰을 저장했어요. 봇을 켜는 중…"

    async def op_select(self, c: Conn, d: dict) -> None:
        try:
            c.guild_id = int(d.get("guild"))
        except (TypeError, ValueError):
            c.guild_id = None
        await self._push(c, force=True)

    # ---- 공통 헬퍼 ----
    def _guild(self, c: Conn) -> discord.Guild:
        bot = self._bot()
        if bot is None:
            raise OpError("봇이 꺼져 있어요. 먼저 ‘봇 켜기’를 눌러 주세요.")
        g = bot.get_guild(c.guild_id) if c.guild_id else None
        if g is None:
            raise OpError("서버를 먼저 골라 주세요. (봇을 서버에 초대했는지 확인!)")
        return g

    def _player(self, c: Conn, need_vc: bool = False) -> GuildPlayer:
        g = self._guild(c)
        p = self._bot().manager.get(g)
        if need_vc and (p.vc is None or not p.vc.is_connected()):
            raise OpError("봇이 음성 채널에 없어요. 음성 채널을 골라 들어가게 해 주세요.")
        return p

    async def _ensure_voice(self, c: Conn, channel_id: Any = None) -> GuildPlayer:
        g = self._guild(c)
        p = self._bot().manager.get(g)
        if p.vc and p.vc.is_connected() and not channel_id:
            return p
        ch = None
        if channel_id:
            ch = g.get_channel(int(channel_id))
        else:  # 사람이 제일 많은 음성 채널로
            chans = [x for x in g.voice_channels + list(g.stage_channels)
                     if any(not m.bot for m in x.members)]
            if chans:
                ch = max(chans, key=lambda x: sum(not m.bot for m in x.members))
        if not isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
            raise OpError("들어갈 음성 채널이 없어요. 음성 채널에 먼저 들어가거나, 채널 목록에서 골라 주세요.")
        try:
            await p.connect(ch)
        except asyncio.TimeoutError:
            raise OpError("음성 채널 연결 시간이 초과됐어요. 봇에게 연결/말하기 권한이 있는지 확인해 주세요.")
        except discord.ClientException as e:
            raise OpError(f"음성 연결 실패: {e}")
        if p.text_channel is None and isinstance(ch, discord.VoiceChannel):
            p.text_channel = ch  # 음성 채널의 채팅에 DJ 패널 표시
        return p

    def _panel(self, p: GuildPlayer) -> None:
        asyncio.create_task(p.refresh_panel())

    async def _apply_soon(self, p: GuildPlayer) -> None:
        """슬라이더를 끌 때 FFmpeg를 너무 자주 다시 띄우지 않도록 묶어서 적용."""
        gid = p.guild.id
        if gid in self._fx_pending:
            return
        self._fx_pending.add(gid)
        try:
            await asyncio.sleep(0.12)
        finally:
            self._fx_pending.discard(gid)
        await p.apply_effects(panel=False)
        self.kick()

    @staticmethod
    def _num(d: dict, key: str, lo: float, hi: float) -> float:
        try:
            v = float(d.get(key))
        except (TypeError, ValueError):
            raise OpError("숫자가 아니에요.")
        if v != v:  # NaN
            raise OpError("숫자가 아니에요.")
        return max(lo, min(hi, v))

    # ---- 음성 ----
    async def op_join(self, c: Conn, d: dict) -> str:
        p = await self._ensure_voice(c, d.get("channel"))
        p._ensure_playing()
        return f"🔊 {p.vc.channel.name} 에 들어갔어요."

    async def op_leave(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        self._holds.pop(p.guild.id, None)
        await p.disconnect()
        return "👋 음성 채널에서 나갔어요."

    # ---- 재생 ----
    async def op_play(self, c: Conn, d: dict) -> str:
        query = str(d.get("query", "")).strip()
        if not query:
            raise OpError("노래 제목이나 링크를 넣어 주세요.")
        if len(query) > 500:
            raise OpError("너무 길어요.")
        bot = self._bot()
        self._guild(c)
        (tracks, name), p = await asyncio.gather(bot.manager.resolver.search(query, None), self._ensure_voice(c))
        pos = await p.enqueue(tracks, front=bool(d.get("front")))
        if name or len(tracks) > 1:
            return f"📂 {name or '재생목록'}: {len(tracks)}곡 추가"
        return f"▶️ {tracks[0].display}" if pos == 0 else f"➕ 대기열 {pos}번: {tracks[0].display}"

    async def op_search(self, c: Conn, d: dict) -> None:
        query = str(d.get("query", "")).strip()[:200]
        if not query:
            raise OpError("검색어를 넣어 주세요.")
        bot = self._bot()
        if bot is None:
            raise OpError("봇이 꺼져 있어요.")
        res = await bot.manager.resolver.search_many(query, n=8)
        c.search = res
        await self._send(c, {"t": "search", "query": query, "results": [track_dict(t) for t in res]})

    async def op_add_result(self, c: Conn, d: dict) -> str:
        try:
            t = c.search[int(d.get("index"))].copy()
        except (TypeError, ValueError, IndexError):
            raise OpError("검색 결과가 사라졌어요. 다시 검색해 주세요.")
        p = await self._ensure_voice(c)
        pos = await p.enqueue([t], front=bool(d.get("front")))
        return f"▶️ {t.display}" if pos == 0 else f"➕ 대기열 {pos}번: {t.display}"

    async def op_toggle_pause(self, c: Conn, d: dict) -> None:
        p = self._player(c, True)
        if not p.pause():
            p.resume()
        self._panel(p)

    async def op_skip(self, c: Conn, d: dict) -> None:
        p = self._player(c, True)
        if p.current is None and not p.queue:
            raise OpError("넘길 곡이 없어요.")
        await p.skip()

    async def op_previous(self, c: Conn, d: dict) -> None:
        p = self._player(c, True)
        if not await p.previous():
            raise OpError("이전 곡이 없어요.")

    async def op_stop(self, c: Conn, d: dict) -> str:
        p = self._player(c, True)
        await p.stop()
        return "⏹️ 정지하고 대기열을 비웠어요."

    async def op_seek(self, c: Conn, d: dict) -> None:
        p = self._player(c, True)
        await p.seek(self._num(d, "sec", 0, 24 * 3600))

    async def op_shuffle(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        p.shuffle()
        self._panel(p)
        return "🔀 섞었어요."

    async def op_repeat(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        mode = d.get("mode")
        if mode in ("off", "queue", "track"):
            p.set_repeat(mode)
        else:
            p.cycle_repeat()
        self._panel(p)

    async def op_autoplay(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        p.set_autoplay(bool(d.get("on")))
        self._panel(p)

    async def op_volume(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        p.set_volume(int(self._num(d, "v", 0, 200)))
        self._panel(p)

    async def op_headroom(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        p.set_headroom(self._num(d, "db", -24, 0))

    async def op_crossfade(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        p.set_crossfade(round(self._num(d, "s", 0, 12), 1))
        self._panel(p)

    async def op_sfx_volume(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        p.set_sfx_volume(int(self._num(d, "v", 0, 200)))

    # ---- 대기열 ----
    def _qindex(self, p: GuildPlayer, qid: Any) -> int:
        for i, t in enumerate(p.queue):
            if str(id(t)) == str(qid):
                return i
        raise OpError("그 곡은 대기열에 없어요.")

    async def op_q_remove(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        p.remove(self._qindex(p, d.get("qid")))
        self._panel(p)

    async def op_q_move(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        i = self._qindex(p, d.get("qid"))
        to = int(self._num(d, "to", 0, max(0, len(p.queue) - 1)))
        p.move(i, to)
        self._panel(p)

    async def op_q_play(self, c: Conn, d: dict) -> None:
        p = self._player(c, True)
        i = self._qindex(p, d.get("qid"))
        p.move(i, 0)
        if p.current is None:
            await p.play_next()
        else:
            await p.skip()

    async def op_q_clear(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        n = p.clear_queue()
        self._panel(p)
        return f"🧹 대기열 {n}곡을 비웠어요."

    # ---- 이펙트 ----
    def _fx_key(self, d: dict) -> str:
        key = str(d.get("key", ""))
        if key not in FX:
            raise OpError("그런 이펙트가 없어요.")
        return key

    async def op_fx_toggle(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        key = self._fx_key(d)
        self._holds.pop(p.guild.id, None)
        on = d.get("on")
        if on is None or bool(on) != (key in p.effects.active):
            p.effects.toggle(key)
        await self._apply_soon(p)

    async def op_ab(self, c: Conn, d: dict) -> str:
        """구간 반복: {a, b} 로 설정, {clear: true} 로 해제."""
        p = self._player(c, True)
        if d.get("clear"):
            p.set_ab(None, None)
            return "구간 반복을 껐어요."
        ab = p.set_ab(self._num(d, "a", 0, 86400), self._num(d, "b", 0, 86400), bool(d.get("snap")))
        if ab is None:
            raise OpError("지금 곡에서는 구간 반복을 쓸 수 없어요.")
        return f"🔁 {fmt_time(ab[0])} ~ {fmt_time(ab[1])} 구간 반복"

    async def op_fx_amount(self, c: Conn, d: dict) -> None:
        """이펙트 세기 (0~200%, 100% = 기본). 꺼져 있던 이펙트면 켜면서 세기 적용."""
        p = self._player(c)
        key = self._fx_key(d)
        p.effects.set_amount(key, self._num(d, "amount", 0, 200) / 100)
        if key not in p.effects.active and d.get("enable", True):
            p.effects.toggle(key)
        await self._apply_soon(p)

    async def op_fx_hold(self, c: Conn, d: dict) -> None:
        """누르고 있는 동안만 이펙트 (손을 떼면 원래 상태로)."""
        p = self._player(c)
        key = self._fx_key(d)
        gid = p.guild.id
        if not d.get("down") and gid not in self._holds:
            if key in p.effects.active:  # 누르는 중에 다른 조작으로 홀드가 풀린 경우
                p.effects.toggle(key)
                await self._apply_soon(p)
            return
        base, held = self._holds.get(gid) or (p.effects.copy(), [])
        if d.get("down"):
            if key not in held:
                held.append(key)
        elif key in held:
            held.remove(key)
        if held:
            st = base.copy()
            for k in held:
                if k not in st.active:
                    st.toggle(k)
            p.effects = st
            self._holds[gid] = (base, held)
        else:
            p.effects = base
            self._holds.pop(gid, None)
        await self._apply_soon(p)

    async def op_fx_set(self, c: Conn, d: dict) -> None:
        """speed / pitch / bass / treble / eq 슬라이더."""
        p = self._player(c)
        self._holds.pop(p.guild.id, None)
        e = p.effects
        name = d.get("name")
        if name == "speed":
            e.speed = round(self._num(d, "v", 0.5, 2.0), 3)
        elif name == "pitch":
            e.pitch = round(self._num(d, "v", -12, 12), 2)
        elif name == "bass":
            e.bass = round(self._num(d, "v", -15, 15), 1)
        elif name == "treble":
            e.treble = round(self._num(d, "v", -15, 15), 1)
        elif name == "eq":
            i = int(self._num(d, "i", 0, 9))
            e.eq[i] = round(self._num(d, "v", -12, 12), 1)
        else:
            raise OpError("알 수 없는 조절값이에요.")
        await self._apply_soon(p)

    async def op_eq_preset(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        gains = EQ_PRESETS.get(str(d.get("name")))
        if gains is None:
            raise OpError("그런 EQ 프리셋이 없어요.")
        p.effects.eq = [float(x) for x in gains]
        await self._apply_soon(p)

    async def op_scene(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        key = str(d.get("key"))
        if key not in BUILTIN_SCENES:
            raise OpError("그런 씬이 없어요.")
        self._holds.pop(p.guild.id, None)
        on = p.toggle_scene(key)
        await self._apply_soon(p)
        return f"{SCENE_LABELS[key]} 씬!" if on else f"{SCENE_LABELS[key]} 씬 끔 — 원래 소리로"

    async def op_fx_reset(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        self._holds.pop(p.guild.id, None)
        p.effects.reset()
        p.mixer.bus.set(filter=0.0, iso=[1.0, 1.0, 1.0], kill=[False] * 3)
        await self._apply_soon(p)
        return "🧹 원래 소리로!"

    async def op_preset_save(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        name = str(d.get("name", "")).strip()
        if not PRESET_NAME_RE.match(name):
            raise OpError("프리셋 이름은 1~32자 한글/영문/숫자/공백/-_ 만 돼요.")
        st = self.runner.store
        if name not in st.presets(p.guild.id) and len(st.presets(p.guild.id)) >= 15:
            raise OpError("프리셋은 서버당 15개까지예요.")
        hold = self._holds.get(p.guild.id)
        st.save_preset(p.guild.id, name, (hold[0] if hold else p.effects).to_dict())
        return f"💾 ‘{name}’ 저장!"

    async def op_preset_load(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        name = str(d.get("name", ""))
        data = self.runner.store.presets(p.guild.id).get(name)
        if data is None:
            raise OpError("그런 프리셋이 없어요.")
        self._holds.pop(p.guild.id, None)
        p.effects = EffectState.from_dict(data)
        await self._apply_soon(p)
        return f"💾 ‘{name}’ 불러옴"

    async def op_preset_delete(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        name = str(d.get("name", ""))
        if not self.runner.store.delete_preset(p.guild.id, name):
            raise OpError("그런 프리셋이 없어요.")
        return f"🗑️ ‘{name}’ 삭제"

    # ---- 런치패드 ----
    async def op_lp(self, c: Conn, d: dict) -> None:
        p = await self._ensure_voice(c)   # 봇이 채널 밖이면 사람 많은 음성 채널로 들어가서 바로 소리
        try:
            idx = int(d.get("i"))
        except (TypeError, ValueError):
            raise OpError("패드 번호가 이상해요.")
        await p.play_pad(str(d.get("kit", "")), idx)

    async def op_lp_warm(self, c: Conn, d: dict) -> None:
        kit = str(d.get("kit", ""))
        if kit in BUILTIN_KITS or kit[5:] in self.runner.pads.user_kits():
            self.runner.pads.warm(kit)
        bot = self._bot()
        if bot and bot.manager and c.guild_id:
            p = bot.manager.peek(c.guild_id)
            if p is not None:
                p.pad_ready()

    # ---- 가상악기 (건반 탭 / MIDI 키보드) ----
    async def op_note(self, c: Conn, d: dict) -> None:
        try:
            n = int(d.get("n"))
        except (TypeError, ValueError):
            raise OpError("음 번호가 이상해요.")
        if d.get("on"):
            p = await self._ensure_voice(c)
            p.note_on(n, int(self._num(d, "v", 1, 127)) if "v" in d else 100, d.get("inst"))
        else:
            bot = self._bot()
            p = bot.manager.peek(c.guild_id) if bot and bot.manager and c.guild_id else None
            if p is not None:
                p.note_off(n)

    async def op_keys_set(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        if "inst" in d:
            if d["inst"] not in INSTRUMENTS:
                raise OpError("그런 악기가 없어요.")
            p.keys.inst = d["inst"]
        if "pedal" in d:
            p.keys.set_pedal(bool(d["pedal"]))
        if "vol" in d:
            p.keys.gain = self._num(d, "vol", 0, 200) / 100
        if d.get("panic"):
            p.keys.all_off()

    # ---- 비트 녹음 (런치패드 루프) ----
    async def op_beat_rec(self, c: Conn, d: dict) -> str:
        p = await self._ensure_voice(c)
        b = p.beat
        if not b.hits and not b.recording and not b.playing:
            bpm, _src = p.deck_base_bpm()
            if bpm and d.get("follow", True):
                b.set_tempo(bpm=bpm)          # 노래가 나오고 있으면 그 BPM으로
        on = b.toggle_record()
        if on and not b.hits and p.song_grid() and d.get("follow", True):
            p.set_beat_follow(True)            # 노래 박자 위치에 맞춰 녹음 시작
        p.mixer.keep_awake(90)
        p._ensure_playing()
        return (f"⏺ 비트 녹음 시작 ({b.bpm:g} BPM · {b.bars}마디) — 패드를 치면 루프에 쌓여요"
                if on else f"⏹ 녹음 멈춤 · 패드 {len(b.hits)}개가 반복 재생돼요")

    async def op_beat_play(self, c: Conn, d: dict) -> str:
        p = await self._ensure_voice(c)
        if not p.beat.hits and not p.beat.playing:
            raise OpError("아직 녹음한 비트가 없어요. ⏺ 비트 녹음을 먼저 눌러 주세요.")
        on = p.beat.toggle_play()
        p.mixer.keep_awake(90)
        p._ensure_playing()
        return "▶ 비트 반복 재생" if on else "⏸ 비트 멈춤"

    async def op_beat_auto(self, c: Conn, d: dict) -> str:
        """자동 비트: 지금 곡의 BPM · 박자 위치 · 키에 맞춘 패턴을 만들어 바로 반복."""
        p = await self._ensure_voice(c)
        try:
            return await p.beat_auto(str(d.get("style", "auto")), drums=bool(d.get("drums", True)),
                                     bass=bool(d.get("bass", True)), chords=bool(d.get("chords", True)),
                                     bars=int(self._num(d, "bars", 1, 8)) if "bars" in d else 4)
        except ValueError as e:
            raise OpError(str(e))

    async def op_beat_follow(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        on = p.set_beat_follow(bool(d.get("on")))
        if on and not p.song_grid():
            return "🔗 노래 박자 따라가기 켬 — 곡 분석이 끝나면 맞춰져요"
        return "🔗 비트 루프가 노래 박자를 따라가요" if on else "🔗 노래 박자 따라가기 끔"

    async def op_beat_export(self, c: Conn, d: dict) -> None:
        """지금 비트 패턴을 이 컴퓨터에 저장하도록 보내 줌."""
        p = self._player(c)
        data = p.beat.export()
        if not data["hits"]:
            raise OpError("저장할 비트가 없어요. 패드로 녹음하거나 🤖 자동 비트를 먼저 만들어 주세요.")
        await self._send(c, {"t": "beat_pattern", "name": str(d.get("name", ""))[:40], "data": data})

    async def op_beat_grid(self, c: Conn, d: dict) -> None:
        """비트 찍기: 칸을 켜고 끌 때마다 패턴 전체가 옴 → 바로 반복 재생 (알림 없이)."""
        p = await self._ensure_voice(c)
        data = d.get("data")
        if not isinstance(data, dict):
            raise OpError("패턴 형식이 이상해요.")
        try:
            await p.beat_grid(data)
        except (ValueError, TypeError, KeyError) as e:
            raise OpError(f"비트를 바꾸지 못했어요: {e}")
        await self._send(c, {"t": "beat_rev", "rev": p.beat.rev, "id": d.get("id")})
        self.kick()

    async def op_beat_get(self, c: Conn, d: dict) -> None:
        """비트 찍기 화면이 지금 패턴(누가 녹음 · 자동 비트 · 불러오기로 바꾼 것)을 받아 감."""
        p = self._player(c)
        await self._send(c, {"t": "beat_grid", "rev": p.beat.rev, "data": p.beat.export()})

    async def op_beat_load(self, c: Conn, d: dict) -> str:
        p = await self._ensure_voice(c)
        data = d.get("data")
        if not isinstance(data, dict):
            raise OpError("패턴 형식이 이상해요.")
        name = str(d.get("name", ""))[:40]
        try:
            n = await p.beat_load(data, name)
        except (ValueError, TypeError, KeyError) as e:
            raise OpError(f"비트를 불러오지 못했어요: {e}")
        return f"🥁 ‘{name or '비트'}’ 불러옴 · 패드 {n}개 반복 재생"

    async def op_settings_apply(self, c: Conn, d: dict) -> str:
        """이 컴퓨터에 저장해 둔 설정 프리셋 적용 (이펙트 · 세기 · 볼륨 · 크로스페이드 · 비트 설정 · 악기)."""
        p = self._player(c)
        name = str(d.get("name", ""))[:40]
        if isinstance(d.get("fx"), dict):
            self._holds.pop(p.guild.id, None)
            p.effects = EffectState.from_dict(d["fx"])
            await self._apply_soon(p)
        if "volume" in d:
            p.set_volume(int(self._num(d, "volume", 0, 200)))
        if "sfx_volume" in d:
            p.set_sfx_volume(int(self._num(d, "sfx_volume", 0, 200)))
        if "crossfade" in d:
            p.set_crossfade(self._num(d, "crossfade", 0, 12))
        if "headroom" in d:
            p.set_headroom(self._num(d, "headroom", -24, 0))
        if "autoplay" in d:
            p.set_autoplay(bool(d.get("autoplay")))
        bt = d.get("beat")
        if isinstance(bt, dict):
            b = p.beat
            if "bars" in bt:
                b.set_tempo(bars=int(self._num(bt, "bars", 1, 8)))
            if "quant" in bt:
                q = int(self._num(bt, "quant", 0, 16))
                b.quant = q if q in (0, 8, 16) else 16
            if "comp" in bt:
                b.comp = self._num(bt, "comp", 0, 600) / 1000
            if "metro" in bt:
                b.metro = bool(bt.get("metro"))
            if "follow" in bt:
                p.set_beat_follow(bool(bt.get("follow")))
        ks = d.get("keys")
        if isinstance(ks, dict):
            if ks.get("inst") in INSTRUMENTS:
                p.keys.inst = ks["inst"]
            if "vol" in ks:
                p.keys.gain = self._num(ks, "vol", 0, 200) / 100
        self.kick()
        return f"⚙️ 설정 ‘{name}’ 적용" if name else "⚙️ 설정 적용"

    async def op_beat_undo(self, c: Conn, d: dict) -> str:
        n = self._player(c).beat.undo()
        return f"↶ 마지막으로 녹음한 패드 {n}개를 지웠어요." if n else "지울 게 없어요."

    async def op_beat_clear(self, c: Conn, d: dict) -> str:
        self._player(c).beat.clear()
        return "🗑 비트를 모두 지웠어요."

    async def op_beat_set(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        b = p.beat
        if "bpm" in d:
            b.set_tempo(bpm=self._num(d, "bpm", 50, 200))
        if d.get("song_bpm"):
            bpm, _src = p.deck_base_bpm()
            if not bpm:
                raise OpError("지금 노래의 BPM을 아직 몰라요.")
            b.set_tempo(bpm=bpm)
        if "bars" in d:
            b.set_tempo(bars=int(self._num(d, "bars", 1, 8)))
        if "quant" in d:
            q = int(self._num(d, "quant", 0, 16))
            b.quant = q if q in (0, 8, 16) else 16
        if "comp" in d:
            b.comp = self._num(d, "comp", 0, 600) / 1000
        if "metro" in d:
            b.metro = bool(d.get("metro"))

    async def op_lp_rescan(self, c: Conn, d: dict) -> str:
        self.runner.pads.clear_user()
        await self._send(c, {"t": "kits", "kits": self.runner.pads.catalog()})
        n = len(self.runner.pads.user_kits())
        return f"📁 내 키트 {n}개를 찾았어요." if n else "📁 sfx/launchpad 폴더에 키트 폴더가 없어요."

    # ---- 효과음 ----
    async def op_sfx(self, c: Conn, d: dict) -> None:
        p = self._player(c, True)
        p.play_sfx(str(d.get("key", "")))

    # ---- DJ 데크 (실시간) ---- "deck": 0 = A, 1 = B (없으면 방송 중인 데크)
    @staticmethod
    def _band(d: dict) -> int:
        try:
            b = int(d.get("band"))
        except (TypeError, ValueError):
            raise OpError("밴드 번호가 이상해요.")
        if not 0 <= b < 3:
            raise OpError("밴드 번호가 이상해요.")
        return b

    @staticmethod
    def _deck(p: GuildPlayer, d: dict) -> int:
        v = d.get("deck")
        if v is None:
            return p.mixer.main
        if v not in (0, 1, "0", "1", "a", "b", "A", "B"):
            raise OpError("데크는 A 또는 B예요.")
        return 1 if str(v).lower() in ("1", "b") else 0

    def _bus(self, c: Conn, d: dict):
        p = self._player(c)
        return p.mixer.chs[self._deck(p, d)].bus

    async def op_dj_filter(self, c: Conn, d: dict) -> None:
        self._bus(c, d).set(filter=self._num(d, "v", -1, 1))

    async def op_dj_iso(self, c: Conn, d: dict) -> None:
        bus = self._bus(c, d)
        iso = list(bus.iso)
        iso[self._band(d)] = self._num(d, "v", 0, 1.5)
        bus.set(iso=iso)

    async def op_dj_kill(self, c: Conn, d: dict) -> None:
        bus = self._bus(c, d)
        kill = list(bus.kill)
        kill[self._band(d)] = bool(d.get("on"))
        bus.set(kill=kill)

    async def op_dj_reset(self, c: Conn, d: dict) -> None:
        self._bus(c, d).set(filter=0.0, iso=[1.0, 1.0, 1.0], kill=[False, False, False])

    async def op_dj_loop(self, c: Conn, d: dict) -> None:
        p = self._player(c, True)
        try:
            beats = float(d.get("beats"))
        except (TypeError, ValueError):
            raise OpError("루프 길이가 이상해요.")
        p.loop_on(beats, slip=bool(d.get("slip")), side=self._deck(p, d))

    async def op_dj_loop_off(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        p.loop_off(self._deck(p, d))

    async def op_dj_jump(self, c: Conn, d: dict) -> str | None:
        p = self._player(c, True)
        beats = self._num(d, "beats", -64, 64)
        if beats == 0:
            return None
        known = await p.beat_jump(beats, self._deck(p, d))
        return None if known else "BPM을 아직 몰라서 120 기준으로 건너뛰었어요."

    async def op_dj_transition(self, c: Conn, d: dict) -> str:
        p = self._player(c, True)
        kind = str(d.get("kind", ""))
        await p.transition(kind)
        return f"{TRANSITIONS.get(kind, kind)} → 다음 곡"

    async def op_dj_cue(self, c: Conn, d: dict) -> str | None:
        p = self._player(c, True)
        i = int(self._num(d, "i", 0, 3))
        r = await p.cue(i, self._deck(p, d))
        return f"📍 핫큐 {i + 1} 저장" if r == "set" else None

    async def op_dj_cue_clear(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        i = int(self._num(d, "i", 0, 3))
        p.cue_clear(i, self._deck(p, d))
        return f"핫큐 {i + 1} 지움"

    async def op_dj_bpm(self, c: Conn, d: dict) -> str | None:
        p = self._player(c)
        side = self._deck(p, d)
        if d.get("bpm") is None:
            p.set_bpm(None, side)
            return "BPM 자동 분석으로 되돌렸어요."
        p.set_bpm(self._num(d, "bpm", 40, 250), side)
        return None

    async def op_dj_bpm_scale(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        f = self._num(d, "f", 0.5, 2)
        if f not in (0.5, 2.0):
            raise OpError("×2 / ÷2 만 돼요.")
        p.scale_bpm(f, self._deck(p, d))

    # ---- DJ 테이블 ----
    async def op_dj_load(self, c: Conn, d: dict) -> str:
        """곡을 데크에 올리기. src: queue(대기열 qid) | search(검색 결과 번호) | query(검색어/링크)"""
        src = str(d.get("src", ""))
        if src == "query":
            query = str(d.get("query", "")).strip()[:500]
            if not query:
                raise OpError("검색어나 링크를 넣어 주세요.")
            p = await self._ensure_voice(c)
            tracks, _ = await self._bot().manager.resolver.search(query, None)
            t = tracks[0]
        elif src == "search":
            try:
                t = c.search[int(d.get("index"))].copy()
            except (TypeError, ValueError, IndexError):
                raise OpError("검색 결과가 사라졌어요. 다시 검색해 주세요.")
            p = await self._ensure_voice(c)
        elif src == "queue":
            p = await self._ensure_voice(c)
            qid = str(d.get("qid", ""))
            t = next((x for x in p.queue if str(id(x)) == qid), None)
            if t is None:
                raise OpError("대기열에서 그 곡을 못 찾았어요.")
            p.queue.remove(t)
            p._invalidate_next()
        else:
            raise OpError("어디서 곡을 가져올지 모르겠어요.")
        side = self._deck(p, d)
        try:
            await p.load_deck(side, t)
        except ValueError:
            if src == "queue":
                p.queue.insert(0, t)
            raise
        return f"💿 데크 {'AB'[side]}: {t.display}"

    async def op_dj_eject(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        p.eject_deck(self._deck(p, d))

    async def op_dj_play(self, c: Conn, d: dict) -> None:
        p = self._player(c, True)
        play = d.get("play")
        await p.deck_play(self._deck(p, d), None if play is None else bool(play))

    async def op_dj_cuebtn(self, c: Conn, d: dict) -> None:
        p = self._player(c, True)
        await p.deck_cue_btn(self._deck(p, d))

    async def op_dj_seek(self, c: Conn, d: dict) -> None:
        p = self._player(c, True)
        await p.deck_seek(self._deck(p, d), self._num(d, "sec", 0, 24 * 3600))

    async def op_dj_pitch(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        p.set_pitch(self._deck(p, d), self._num(d, "v", 0.75, 1.25))

    async def op_dj_bend(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        p.set_bend(self._deck(p, d), self._num(d, "v", -0.12, 0.12))

    async def op_dj_sync(self, c: Conn, d: dict) -> str:
        p = self._player(c, True)
        return p.sync(self._deck(p, d), bool(d.get("on", True)))

    async def op_dj_fader(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        p.mixer.chs[self._deck(p, d)].fader = self._num(d, "v", 0, 1)

    async def op_dj_hp(self, c: Conn, d: dict) -> None:
        p = self._player(c)
        p.deck_hp(self._deck(p, d), bool(d.get("on")))

    async def op_dj_xf(self, c: Conn, d: dict) -> None:
        self._player(c).mixer.xf = self._num(d, "v", -1, 1)

    async def op_dj_xf_curve(self, c: Conn, d: dict) -> None:
        curve = str(d.get("curve", ""))
        if curve not in ("smooth", "sharp"):
            raise OpError("크로스페이더 곡선은 smooth / sharp 예요.")
        self._player(c).mixer.xf_curve = curve

    async def op_dj_hp_mix(self, c: Conn, d: dict) -> None:
        self._player(c).mixer.hp_mix = self._num(d, "v", 0, 1)

    async def op_dj_wave(self, c: Conn, d: dict) -> None:
        bot = self._bot()
        key = str(d.get("key", ""))
        fa = bot.manager.ana_cache.get(key) if bot else None
        if not fa:
            return
        await self._send(c, {"t": "wave", "key": key, "fps": fa["fps"], "dur": fa["dur"], "bpm": fa.get("bpm"),
                             "offset": fa.get("offset"), "data": base64.b64encode(fa["wave"]).decode()})

    async def op_sponsorblock(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        on = bool(d.get("on"))
        p.set_sponsorblock(on)
        return "⏭️ 노래가 아닌 구간 자동 건너뛰기 켬" if on else "노래가 아닌 구간 건너뛰기 끔"

    # ---- 녹음 ----
    async def op_rec_start(self, c: Conn, d: dict) -> str:
        p = self._player(c, True)
        path = p.start_recording()
        return f"⏺️ 녹음 시작: {path.name}"

    async def op_rec_stop(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        r = await asyncio.get_running_loop().run_in_executor(None, p.stop_recording)
        if not r:
            raise OpError("녹음 중이 아니에요.")
        self._rec_cache = (-1.0, [])
        m, sec = divmod(int(r[1]), 60)
        return f"⏹️ 녹음 저장 ({m}분 {sec}초): {r[0].name}"

    async def op_rec_delete(self, c: Conn, d: dict) -> str:
        name = str(d.get("name", ""))
        p = self._rec_dir() / name
        if not REC_NAME_RE.match(name) or not p.is_file():
            raise OpError("그런 녹음 파일이 없어요.")
        for pl in (self._bot().manager.players.values() if self._bot() else []):
            if pl.rec_file and pl.rec_file.name == name:
                raise OpError("녹음 중인 파일은 지울 수 없어요.")
        p.unlink()
        self._rec_cache = (-1.0, [])
        return f"🗑️ {name} 삭제"

    # ---- 재생목록 저장 ----
    async def op_pl_save(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        name = str(d.get("name", "")).strip()
        if not PRESET_NAME_RE.match(name):
            raise OpError("이름은 1~32자 한글/영문/숫자/공백/-_ 만 돼요.")
        n = p.save_playlist(name)
        return f"💾 재생목록 ‘{name}’ 저장 ({n}곡)"

    async def op_pl_load(self, c: Conn, d: dict) -> str:
        name = str(d.get("name", ""))
        p = await self._ensure_voice(c)
        n = await p.load_playlist(name)
        return f"📂 ‘{name}’ {n}곡 추가"

    async def op_pl_delete(self, c: Conn, d: dict) -> str:
        p = self._player(c)
        name = str(d.get("name", ""))
        if not self.runner.store.delete_playlist(p.guild.id, name):
            raise OpError("그런 재생목록이 없어요.")
        return f"🗑️ 재생목록 ‘{name}’ 삭제"


class _nullctx:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *a):
        return False


LOGIN_HTML = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>DJ 봇 컨트롤러</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0b12;color:#eee;
font-family:system-ui,'Malgun Gothic',sans-serif}form{background:#17172a;padding:28px;border-radius:16px;
width:min(360px,90vw);display:grid;gap:12px}input,button{font:inherit;padding:12px;border-radius:10px;border:1px solid #333;
background:#0f0f1c;color:#eee}button{background:#7c5cff;border:0;font-weight:700;cursor:pointer}
p{margin:0;color:#aaa;font-size:14px}.err{color:#ff6b8b}</style></head><body>
<form method="get" action="/"><h2 style="margin:0">🎧 DJ 봇 컨트롤러</h2>
<p>접속 키를 넣어 주세요. 봇을 켠 컴퓨터의 콘솔 창에 나온 주소에 들어 있어요 (<code>?key=</code> 뒤).</p>
<p class="err">{{ERR}}</p><input name="key" placeholder="접속 키" autocomplete="current-password" required autofocus>
<button>들어가기</button></form></body></html>"""
