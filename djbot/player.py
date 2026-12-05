"""서버(길드)별 플레이어: 대기열, 반복, 자동재생, 이펙트, 크로스페이드, 효과음, DJ 도구."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

import aiohttp
import discord

from . import deck
from .audio import FRAME_SEC, Mixer, PCMStream
from . import autobeat
from .beat import BeatLooper
from .instrument import INSTRUMENTS, Keyboard
from .effects import BUILTIN_SCENES, EffectState
from .launchpad import BufferStream, PadBank
from .sources import ResolveError, Resolver, Track

if TYPE_CHECKING:
    from .config import Config
    from .storage import Store

log = logging.getLogger(__name__)

SFX_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".opus", ".webm"}


def _lavfi(expr: str, dur: float, post: str = "") -> str:
    expr = expr.replace(",", r"\,")
    g = f"aevalsrc=exprs={expr}:s=48000:d={dur}"
    return g + ("," + post if post else "")


BUILTIN_SFX: dict[str, tuple[str, str]] = {
    "airhorn": ("📯 에어혼", _lavfi(
        "0.16*(sgn(sin(2*PI*440*t))+0.8*sgn(sin(2*PI*554*t))+0.6*sgn(sin(2*PI*659*t)))"
        "*(between(t,0,0.16)+between(t,0.22,0.38)+between(t,0.46,1.35))", 1.5,
        "lowpass=f=3200,afade=t=out:st=1.15:d=0.25")),
    "siren": ("🚨 사이렌", _lavfi("0.35*sin(2*PI*900*t-200*cos(2*PI*1.5*t))", 2.6, "afade=t=out:st=2.2:d=0.4")),
    "riser": ("🚀 빌드업 라이저", _lavfi(
        "0.28*sin(2*PI*(180*t+260*t*t))+0.12*(t/4)*(random(0)*2-1)", 4.0, "afade=t=out:st=3.85:d=0.15")),
    "boom": ("💥 붐(드랍)", _lavfi("0.95*sin(2*PI*(62*t-14*t*t))*exp(-2.2*t)", 1.8)),
    "laser": ("🔫 레이저", _lavfi("0.35*sin(2*PI*(1600*t-1400*t*t))*exp(-3*t)", 0.55)),
    "rewind": ("⏪ 되감기", _lavfi(
        "0.25*sin(2*PI*(900*t-700*t*t)+6*sin(2*PI*28*t))+0.08*(random(0)*2-1)", 1.0, "afade=t=out:st=0.8:d=0.2")),
}


SB_URL = "https://sponsor.ajay.app/api/skipSegments"
SB_CATS = ["music_offtopic", "sponsor", "selfpromo", "interaction"]
REC_MAX_SEC = 3 * 3600
TRANSITIONS = {"brake": "🛑 브레이크", "spinback": "⏪ 스핀백", "echo": "🌫️ 에코 아웃"}


def track_key(t: Track) -> str:
    return t.video_id or t.url or t.query or t.title


def track_to_dict(t: Track) -> dict:
    return {k: getattr(t, k) for k in ("title", "url", "query", "duration", "author", "thumbnail", "source", "video_id")}


def track_from_dict(d: dict) -> Track:
    return Track(title=str(d.get("title") or "?"), url=d.get("url"), query=d.get("query"),
                 duration=d.get("duration"), author=d.get("author"), thumbnail=d.get("thumbnail"),
                 source=str(d.get("source") or "youtube"), video_id=d.get("video_id"))


def _decode_analyze(ffmpeg: str, url: str, headers: dict | None) -> dict | None:
    """(작업 스레드) 곡 전체를 12kHz 모노로 받아 deck.full_analysis."""
    import os
    import subprocess
    import numpy as np
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    if url.startswith(("http://", "https://")):
        args += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "4"]
        if headers:
            args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
    args += ["-i", url, "-vn", "-sn", "-dn", "-t", "1200", "-ac", "1", "-ar", str(deck.SR // 4), "-f", "f32le", "pipe:1"]
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    r = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=180, creationflags=flags)
    if not r.stdout:
        raise RuntimeError(r.stderr.decode(errors="ignore")[-200:] or "디코드 실패")
    return deck.full_analysis(np.frombuffer(r.stdout, dtype=np.float32))


HEADROOM_DEFAULT = -6.0    # 출력 여유 기본값: 볼륨 100 = 예전 50, 200 = 예전 100 (0에 가깝게 올리면 일부러 뭉개지게)
NCUES = 8             # 핫큐 칸 수
NEXT_MAX_AGE = 60.0   # 미리 열어 둔 다음 곡 스트림을 새로 여는 주기(초)


class GuildPlayer:
    def __init__(self, manager: "PlayerManager", guild: discord.Guild) -> None:
        self.manager = manager
        self.bot = manager.bot
        self.cfg: Config = manager.cfg
        self.resolver: Resolver = manager.resolver
        self.store: Store = manager.store
        self.guild = guild
        self.loop = asyncio.get_running_loop()

        self.vc: discord.VoiceClient | None = None
        self.queue: list[Track] = []
        self.history: deque[Track] = deque(maxlen=50)
        self.current: Track | None = None
        self.loading = False
        self.repeat = "off"  # off | track | queue
        self.ab: tuple[float, float] | None = None   # 구간 반복 (시작, 끝 초)
        self._ab_task: asyncio.Task | None = None
        self.autoplay: bool = bool(self.store.setting(guild.id, "autoplay", False))
        self.effects = EffectState()

        vol = self.store.setting(guild.id, "volume", self.cfg.default_volume)
        self.mixer = Mixer(self._emit, volume=vol / 100)
        self._pre_scene: dict | None = None   # 씬을 켜기 전 소리 (같은 씬을 다시 누르면 여기로 돌아감)
        self.beat = BeatLooper()
        self.mixer.beat = self.beat
        self.keys = Keyboard()   # 가상악기 (웹 건반 / MIDI 키보드)
        self._src_cache: dict[str, bytes] = {}   # 비트 패턴 소리 (출처 → PCM)
        self._follow_task: asyncio.Task | None = None
        self._follow_ana: tuple = (None, 0.0)   # 박자 따라가기가 마지막으로 분석을 부탁한 곡
        # 자동재생이 골라 둔 다음 곡. 대기열에는 넣지 않고, 대기열이 비어서 지금 곡이 끝날 때만 이어서 나온다
        # (미리 골라 열어 두기만 해서 곡 사이 공백은 없음 · 사람이 곡을 넣으면 버림)
        self._auto_pick: Track | None = None
        self.last_pad = 0.0
        self.mixer.crossfade = float(self.store.setting(guild.id, "crossfade", self.cfg.default_crossfade))
        self.headroom = float(self.store.setting(guild.id, "headroom", HEADROOM_DEFAULT))
        self.mixer.master_gain = 10 ** (self.headroom / 20)
        self.mixer.sfx_volume = float(self.store.setting(guild.id, "sfx_volume", 80)) / 100

        self.text_channel: discord.abc.Messageable | None = None
        self.panel_msg: discord.Message | None = None
        self.panel_view = None
        self._panel_last = 0.0
        self._panel_lock = asyncio.Lock()
        self._ticker: asyncio.Task | None = None
        self._reconnecting = False
        self._idle_task: asyncio.Task | None = None
        self._start_gen = 0
        self._next_gen = 0
        self._next_task: asyncio.Task | None = None

        # ---- DJ 도구 ----
        self.sponsorblock: bool = bool(self.store.setting(guild.id, "sponsorblock", self.cfg.sponsorblock))
        self._dj_task: asyncio.Task | None = None
        self._ana: tuple[Track, tuple, deck.TrackAnalysis] | None = None
        self._ana_busy = False
        self._ana_last = 0.0
        self._bpm_tap: dict[str, float] = {}    # 곡 키 → 탭으로 맞춘 곡 BPM
        # ---- DJ 테이블 (반대쪽 데크) ----
        self.side_track: Track | None = None
        self.side_loading = False
        self._side_gen = 0
        self._sync = [False, False]
        self._cue_pt: dict[str, float] = {}     # CDJ CUE 지점 (곡 키 → 초)
        self._promo_ticks = 0
        self._sb_tried: set[str] = set()
        self._sb_done: set[tuple[int, float]] = set()
        self.rec_file: Path | None = None

    # ------------------------------------------------------------------ 상태
    @property
    def volume(self) -> int:
        return round(self.mixer.volume * 100)

    @property
    def crossfade(self) -> float:
        return self.mixer.crossfade

    @property
    def is_paused(self) -> bool:
        return bool(self.vc and self.vc.is_paused())

    def position(self) -> float:
        return self.mixer.position()

    # ------------------------------------------------------------------ 음성 연결
    async def connect(self, channel: discord.VoiceChannel | discord.StageChannel) -> None:
        if self.vc and self.vc.is_connected():
            if self.vc.channel.id != channel.id:
                await self.vc.move_to(channel)
            return
        self.vc = await channel.connect(self_deaf=True, timeout=20)
        if self._ticker is None or self._ticker.done():
            self._ticker = asyncio.create_task(self._tick_loop())
        if self._dj_task is None or self._dj_task.done():
            self._dj_task = asyncio.create_task(self._dj_loop())
        if self._next_task is None or self._next_task.done():
            self._next_task = asyncio.create_task(self._keep_next_loop())

    def _ensure_playing(self) -> None:
        vc = self.vc
        if vc and vc.is_connected() and not (vc.is_playing() or vc.is_paused()):
            vc.play(self.mixer, after=self._after_play)

    def _after_play(self, err: Exception | None) -> None:
        if err:
            log.error("voice player error: %s", err)

    async def disconnect(self, reason: str | None = None) -> None:
        self._start_gen += 1
        self.queue.clear()
        self._auto_pick = None
        self.current = None
        self.stop_recording()
        self.mixer.close_all()
        self.side_track = None
        self._sync = [False, False]
        if self._ticker:
            self._ticker.cancel()
        if self._dj_task:
            self._dj_task.cancel()
        if self._next_task:
            self._next_task.cancel()
        self._cancel_idle()
        if self.vc:
            try:
                await self.vc.disconnect(force=True)
            except Exception:
                pass
        self.vc = None
        try:
            if reason:
                await self.notify(reason)
            await self.refresh_panel(force=True)
        except Exception:   # 봇이 이미 꺼지는 중이면 메시지 수정이 실패할 수 있음
            pass
        if self.panel_view:
            self.panel_view.stop()
        self.manager.players.pop(self.guild.id, None)

    # ------------------------------------------------------------------ 오디오 이벤트 (오디오 스레드 → 이벤트 루프)
    def _emit(self, event: str, data) -> None:
        self.loop.call_soon_threadsafe(self._dispatch, event, data)

    def _dispatch(self, event: str, data) -> None:
        if event == "prepare_next":
            asyncio.create_task(self._prepare_next())
        elif event == "track_changed":
            self._on_auto_advance(data)
        elif event == "ended":
            asyncio.create_task(self._on_ended(*data))
        elif event == "pending_failed":
            asyncio.create_task(self._on_pending_failed(*data))
        elif event == "side_failed":
            t, err = data
            if t is not None:
                t.stream_url = None
            if t is not None and t is self.side_track:
                asyncio.create_task(self.notify(f"⚠️ 데크에 올린 **{t.display}** 재생 실패: {err[:200]}"))

    def _on_auto_advance(self, track: Track) -> None:
        """믹서가 갭리스/크로스페이드로 다음 곡에 넘어갔을 때 대기열 정리."""
        cur = self.current
        if not (self.repeat == "track" and track is cur):
            if cur is not None:
                self.history.append(cur)
                if self.repeat == "queue":
                    self.queue.append(cur)
            if track in self.queue:
                self.queue.remove(track)
            if track is self._auto_pick:
                self._auto_pick = None
        self.current = track
        self._next_gen += 1
        asyncio.create_task(self.refresh_panel(force=True, announce=True))

    async def _on_ended(self, track: Track | None, failed: bool, err: str, pos: float = 0.0) -> None:
        if track is None or track is not self.current:
            return
        if not failed and self.mixer.side_playing() and self.side_track is not None:
            self._promote_side()   # 반대쪽 데크가 돌고 있으면 그 곡이 이어받음
            return
        end = track.trim_end or track.duration
        # 곡 중간에 유튜브 연결이 끊긴 경우 (오류와 함께 곡 끝보다 한참 앞에서 끝남)
        cut = not failed and bool(err) and not track.is_live and bool(end) and pos < end - 15
        if failed or cut:
            if await self._recover(track, err, pos):
                return
            if track is not self.current:
                return
            track.stream_url = None
            await self.notify(f"⚠️ **{track.display}** 재생 실패: {err[:200]}")
        await self.play_next(skip=failed or cut)

    async def _on_pending_failed(self, track: Track | None, err: str, pos: float = 0.0) -> None:
        if track is not None:
            track.resolved_at = 0.0   # 다음에 쓸 때 새 주소를 받게 (주소를 비우지는 않음 → 곡 시작 중인 쪽이 안 멈춤)
        if track is None or track is not self.current:
            return
        if await self._recover(track, err, pos):
            return
        if track is not self.current:
            return
        m = self.mixer.current
        if m is not None and m.track is track:
            await self.notify(f"⚠️ 효과/탐색 적용 실패: {err[:200]}")
        else:
            await self.notify(f"⚠️ **{track.display}** 재생 실패: {err[:200]}")
            await self.play_next(skip=True)

    async def _recover(self, track: Track, err: str, pos: float) -> bool:
        """유튜브가 스트림 주소를 거부(403)하거나 연결이 끊기면, 주소를 새로 받아
        그 자리부터 다시 튼다. 곡마다 두 번까지 → 그래도 안 되면 다음 곡."""
        if track.fails >= 2 or track is not self.current:
            return False
        track.fails += 1
        track.resolved_at = 0.0
        pos = 0.0 if track.is_live else max(0.0, pos)
        log.info("스트림 거부/끊김 → 주소 새로 받아 %.0f초부터 다시 (%d번째): %s · %s",
                 pos, track.fails, track.title[:40], err[:120])
        try:
            await self.resolver.ensure_stream(track, alt=track.fails == 1)
        except Exception as e:
            log.info("주소 다시 받기 실패: %s", e)
            return False
        if track is not self.current:
            return True   # 그 사이 다른 곡으로 넘어감
        if not await self._start(track, seek=pos) and self.current is None:
            await self.play_next(skip=True)   # _start 가 이미 알림을 보냄
        return True

    # ------------------------------------------------------------------ 대기열 로직
    def _peek_next(self, skip: bool = False) -> Track | None:
        if self.repeat == "track" and self.current and not skip:
            return self.current
        if self.queue:
            return self.queue[0]
        if self.repeat == "queue" and self.current:
            return self.current
        if self._auto_pick is not None and self.autoplay:
            return self._auto_pick
        return None

    def _take_next(self, skip: bool = False) -> Track | None:
        cur = self.current
        if self.repeat == "track" and cur and not skip:
            return cur
        if cur is not None:
            self.history.append(cur)
            if self.repeat == "queue":
                self.queue.append(cur)
        self.current = None
        if self.queue:
            return self.queue.pop(0)
        t, self._auto_pick = self._auto_pick, None
        return t if t is not None and self.autoplay and self.repeat != "queue" else None

    async def _fill_autoplay(self) -> None:
        seed = self.current or (self.history[-1] if self.history else None)
        if not seed:
            return
        if not seed.video_id:
            try:
                await self.resolver.ensure_stream(seed)
            except Exception:
                return
        exclude = {t.video_id for t in [*self.history, *self.queue, seed] if t and t.video_id}
        rel = (await self.resolver.related(seed, exclude, n=3))[:1]
        for t in rel:
            t.requester_id = None
            t.auto = True
        # 대기열에 넣지 않고 골라만 둠 → 대기열이 비어 있을 때 지금 곡이 끝나면 그 곡이 이어서 나옴
        if rel and not self.queue and self._auto_pick is None and self.autoplay:
            self._auto_pick = rel[0]

    def _invalidate_next(self) -> None:
        self._next_gen += 1
        self.mixer.clear_next()

    async def _prepare_next(self) -> None:
        gen, cur = self._next_gen, self.current
        if cur is None:
            return
        t = self._peek_next()
        if t is None and self.autoplay and self.repeat != "queue":
            await self._fill_autoplay()
            if gen != self._next_gen or cur is not self.current:
                return
            t = self._peek_next()
            await self.refresh_panel()
        if t is None:
            return
        n = self.mixer.next
        if n is not None and n.track is t and not n.failed and time.time() - n.born < NEXT_MAX_AGE:
            return   # 이미 열어 둔 스트림이 있음
        try:
            await self.resolver.ensure_stream(t)
        except Exception as e:
            log.info("다음 곡 준비 실패: %s", e)
            return
        await self._sb_segments(t)
        if gen != self._next_gen or cur is not self.current:
            return
        self.mixer.set_next(self._make_stream(t, self._start_at(t)))

    def _start_at(self, t: Track) -> float:
        """곡 시작 위치: SponsorBlock 으로 건너뛸 인트로, 또는 곡 앞쪽 무음."""
        return max(self._sb_start(t), t.trim_start)

    async def _keep_next_loop(self) -> None:
        """다음 곡을 늘 미리 열어 둔다 → 다음 곡 / 건너뛰기가 바로 나옴.
        열어 둔 스트림은 오래 두면 유튜브 연결이 끊길 수 있어서 1분마다 새로 연다 (곡 끝 30초 전부터는 그대로)."""
        while True:
            await asyncio.sleep(3)
            try:
                await self._keep_next()
            except Exception:
                log.debug("다음 곡 미리 열기 실패", exc_info=True)

    async def _keep_next(self) -> None:
        cur, m = self.current, self.mixer
        if cur is None or self.loading or m.side_playing() or m.pending is not None:
            return
        c = m.current
        if c is None or c.track is not cur or c.frames_read < 100:
            return   # 곡이 막 시작했으면 2초 뒤에
        if c.frames_read > 1500:
            cur.fails = 0   # 30초 넘게 잘 나오면 다시 시도 횟수 초기화
        if self._peek_next() is None and self.autoplay and self.repeat != "queue":
            await self._fill_autoplay()
            if cur is not self.current:
                return
            asyncio.create_task(self.refresh_panel())
        t = self._peek_next()
        if t is None or t is cur:
            return
        if self.ab is not None:   # 구간 반복 중엔 소리를 계속 갈아 끼우니 주소만 받아 둠
            await self._prefetch(t)
            return
        end = cur.trim_end or cur.duration
        n = m.next
        if n is not None and n.track is t and not n.failed:
            if time.time() - n.born < NEXT_MAX_AGE or (end and end - c.position < 30):
                return
            m.clear_next()
        if not t.is_live and track_key(t) not in self.manager.ana_cache:
            await self.full_analyze(t)   # 앞뒤 무음 · BPM 미리 (캐시) → 시작 위치가 정해진 뒤에 스트림을 연다
            if cur is not self.current:
                return
        await self._prepare_next()
        if len(self.queue) > 1 and self.queue[1] is not t:
            await self._prefetch(self.queue[1])

    def _make_stream(self, track: Track, seek: float = 0.0) -> PCMStream:
        return PCMStream(
            self.cfg.ffmpeg, track.stream_url, af=self.effects.build(),
            seek=0.0 if track.is_live else seek, headers=track.headers,
            tempo=self.effects.tempo(), track=track,
        )

    async def _start(self, track: Track, *, seek: float = 0.0, fade: float = 0.0, align: bool = False,
                     stream: PCMStream | None = None) -> bool:
        self._start_gen += 1
        gen = self._start_gen
        self.current = track
        self.loading = True
        self._invalidate_next()
        self._cancel_idle()
        asyncio.create_task(self.refresh_panel(force=True, announce=True))
        if stream is not None:   # 미리 열어 둔 스트림 → 바로
            self.loading = False
            self.mixer.swap(stream, fade, False)
            self._ensure_playing()
            asyncio.create_task(self.full_analyze(track))
            return True
        # SponsorBlock 조회는 스트림 주소 얻기와 동시에 (예전엔 차례로 해서 최대 2초 더 늦었음)
        sb = asyncio.create_task(self._sb_segments(track)) if seek == 0 and self.sponsorblock and track.video_id else None
        try:
            for _ in range(2):
                await self.resolver.ensure_stream(track)
                if track.stream_url:
                    break
                track.resolved_at = 0.0   # 그 사이 다른 곳에서 주소가 지워졌으면 다시 받기
            if not track.stream_url:
                raise ResolveError("오디오 스트림을 찾지 못했어요.")
        except Exception as e:
            if sb:
                sb.cancel()
            if gen == self._start_gen:
                self.loading = False
                self.current = None
                await self.notify(f"⚠️ **{track.display}** 을(를) 재생할 수 없어요: {e}")
            return False
        if gen != self._start_gen:
            return True  # 그 사이 다른 곡이 시작됨
        if sb is None and seek == 0 and self.sponsorblock and track.video_id:
            sb = asyncio.create_task(self._sb_segments(track))   # 스포티파이 곡 등: 이제야 영상 ID를 앎
        if sb is not None:
            if not sb.done():
                try:   # 스트림이 먼저 준비됐으면 아주 잠깐만 더 기다림
                    await asyncio.wait_for(asyncio.shield(sb), 0.5)
                except (asyncio.TimeoutError, Exception):
                    pass
            if gen != self._start_gen:
                return True
            seek = self._sb_start(track)
        if seek == 0 and track.trim_start:
            seek = track.trim_start
        stream_url = track.stream_url
        if not stream_url:
            await self.notify(f"⚠️ **{track.display}** 을(를) 재생할 수 없어요: 스트림 주소가 사라졌어요.")
            self.loading = False
            self.current = None
            return False
        self.loading = False
        self.mixer.swap(self._make_stream(track, seek), fade, align)
        self._ensure_playing()
        asyncio.create_task(self.full_analyze(track))
        return True

    async def play_next(self, *, skip: bool = False, fade: float = 0.0) -> None:
        for _ in range(8):
            if self._peek_next(skip) is None and self.autoplay and self.repeat != "queue":
                await self._fill_autoplay()
            t = self._take_next(skip)
            if t is None:
                self._go_idle()
                return
            if await self._start(t, fade=fade, stream=self.mixer.take_next(t)):
                return
            skip = True
        self._go_idle()

    def _go_idle(self) -> None:
        self.current = None
        self.loading = False
        self.mixer.stop(0.4)
        self._cancel_idle()
        self._idle_task = asyncio.create_task(self._idle_disconnect())
        asyncio.create_task(self.refresh_panel(force=True))

    async def _idle_disconnect(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.idle_timeout)
            # 노래는 없어도 런치패드로 놀고 있으면 나가지 않음
            if self.beat.active or time.time() - self.last_pad < self.cfg.idle_timeout:
                continue
            if self.current is None and not self.queue:
                await self.disconnect("💤 한동안 재생이 없어 음성 채널에서 나갔어요.")
            return

    def _cancel_idle(self) -> None:
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
        self._idle_task = None

    # ------------------------------------------------------------------ 공개 조작
    async def enqueue(self, tracks: list[Track], *, front: bool = False) -> int:
        """대기열에 추가하고, 아무것도 안 나오고 있으면 바로 재생. 대기열 위치(1-based) 반환."""
        before = self._peek_next() if self.current is not None else None
        if any(not t.auto for t in tracks):
            self._auto_pick = None   # 사람이 곡을 넣으면 자동재생이 골라 둔 곡은 버림 (대기열이 끝나면 새로 고름)
        if any(not t.auto for t in tracks) and any(q.auto for q in self.queue):
            self.queue = [q for q in self.queue if not q.auto]   # 자동재생이 골라 둔 곡은 빼고 (다음에 새로 고름)
        if front:
            self.queue[0:0] = tracks
            pos = 1
        else:
            self.queue.extend(tracks)
            pos = len(self.queue) - len(tracks) + 1
        if self.current is None:
            await self.play_next()
            pos = 0
        else:
            if self._peek_next() is not before:
                self._invalidate_next()   # 다음 곡이 바뀐 경우만 (끝에 추가하면 미리 열어 둔 다음 곡은 그대로)
            if self.queue:   # 다음 곡 주소를 미리 받아 둠 → 건너뛰기/다음 곡이 바로 시작
                asyncio.create_task(self._prefetch(self.queue[0]))
            await self.refresh_panel()
        return pos

    async def _prefetch(self, t: Track) -> None:
        try:
            await self.resolver.ensure_stream(t)
            await self._sb_segments(t)
        except Exception:
            pass

    def _skip_fade(self) -> float:
        return min(self.crossfade, 1.0) if self.crossfade > 0 else 0.15

    async def skip(self) -> None:
        if self.vc and self.vc.is_paused():
            self.vc.resume()
        await self.play_next(skip=True, fade=self._skip_fade())

    async def previous(self) -> bool:
        if not self.history:
            return False
        t = self.history.pop()
        if self.current is not None:
            self.queue.insert(0, self.current)
        self.current = None
        if self.vc and self.vc.is_paused():
            self.vc.resume()
        await self._start(t, fade=self._skip_fade())
        return True

    async def stop(self) -> None:
        self._start_gen += 1
        self.queue.clear()
        self._auto_pick = None
        self._invalidate_next()
        if self.vc and self.vc.is_paused():
            self.vc.resume()
        self._go_idle()

    def pause(self) -> bool:
        if self.vc and self.vc.is_playing():
            self.vc.pause()
            return True
        return False

    def resume(self) -> bool:
        if self.vc and self.vc.is_paused():
            self.vc.resume()
            return True
        return False

    async def seek(self, sec: float, keep_ab: bool = False) -> None:
        cur = self.current
        if not keep_ab and self.ab and not (self.ab[0] - 0.5 <= sec <= self.ab[1]):
            self.ab = None       # 구간 밖으로 탐색하면 구간 반복 해제
        if cur is None:
            raise ValueError("재생 중인 곡이 없어요.")
        if cur.is_live:
            raise ValueError("라이브 방송은 탐색할 수 없어요.")
        if cur.duration:
            sec = min(sec, max(0.0, cur.duration - 1))
        self.mixer.looper.cancel()
        self._start_gen += 1
        self._invalidate_next()
        await self.resolver.ensure_stream(cur)
        self.mixer.swap(self._make_stream(cur, sec), 0.12, align=False)
        self._ensure_playing()

    # ---- 구간 반복 (A-B) ----
    def set_ab(self, a: float | None, b: float | None, snap: bool = False) -> tuple[float, float] | None:
        cur = self.current
        if cur is None or cur.is_live or a is None or b is None:
            self.ab = None
            return None
        dur = cur.duration or 1e9
        a, b = max(0.0, min(a, b)), min(max(a, b), dur - 0.05)
        g = self.song_grid() if snap else None
        if g is not None:   # 박자에 딱 맞게: 시작점은 가장 가까운 박, 길이는 박 단위로
            per = 60.0 / g[0]
            a2 = g[1] + round((a - g[1]) / per) * per
            nb = max(1, round((b - a2) / per))
            if a2 >= 0 and a2 + nb * per <= dur - 0.05:
                a, b = a2, a2 + nb * per
        if b - a < 0.5:
            raise ValueError("구간이 너무 짧아요 (0.5초 이상).")
        self.ab = (a, b)
        self._ab_track = cur
        if self._ab_task is None or self._ab_task.done():
            self._ab_task = asyncio.create_task(self._ab_loop())
        if self.position() > b + 0.3:
            asyncio.create_task(self.seek(a, keep_ab=True))
        return self.ab

    async def _ab_loop(self) -> None:
        """끝점 1.5초 전에 시작점부터의 소리를 미리 준비해 두고, 끝점에 닿는 순간 갈아 끼운다."""
        while self.ab is not None:
            await asyncio.sleep(0.1)
            cur, ab = self.current, self.ab
            if ab is None:
                break
            if cur is None or cur is not getattr(self, "_ab_track", None):
                self.ab = None       # 곡이 바뀌면 구간 반복 끝
                break
            a, b = ab
            pos = self.position()
            m = self.mixer
            if m.pending is not None or self.loading or not cur.stream_url:
                continue
            if pos > b + 0.6:        # 끝점을 그냥 지나쳤으면 (탐색 등) 시작점으로
                await self.seek(a, keep_ab=True)
            elif pos >= b - 1.5:
                m.swap(self._make_stream(cur, a), 0.03, at=b)
        self._ab_task = None

    def shuffle(self) -> None:
        random.shuffle(self.queue)
        self._invalidate_next()

    def set_repeat(self, mode: str) -> None:
        self.repeat = mode
        self._invalidate_next()

    def cycle_repeat(self) -> str:
        order = ["off", "queue", "track"]
        self.set_repeat(order[(order.index(self.repeat) + 1) % 3])
        return self.repeat

    def set_autoplay(self, on: bool) -> None:
        self.autoplay = on
        self._auto_pick = None
        self.store.set_setting(self.guild.id, "autoplay", on)
        self._invalidate_next()

    def set_volume(self, vol: int) -> int:
        vol = max(0, min(200, int(vol)))
        self.mixer.volume = vol / 100
        self.store.set_setting(self.guild.id, "volume", vol)
        return vol

    def set_headroom(self, db: float) -> float:
        """출력 여유 (dB). 0에 가까울수록 크게 나오지만 여러 소리가 겹치면 깨질 수 있음. 기본 -6dB."""
        db = round(max(-24.0, min(0.0, float(db))), 1)
        self.headroom = db
        self.mixer.master_gain = 10 ** (db / 20)
        self.store.set_setting(self.guild.id, "headroom", db)
        return db

    def set_crossfade(self, sec: float) -> float:
        sec = max(0.0, min(12.0, float(sec)))
        self.mixer.crossfade = sec
        self.store.set_setting(self.guild.id, "crossfade", sec)
        self._invalidate_next()
        return sec

    def remove(self, index: int) -> Track:
        t = self.queue.pop(index)
        self._invalidate_next()
        return t

    def move(self, src: int, dst: int) -> Track:
        t = self.queue.pop(src)
        self.queue.insert(dst, t)
        self._invalidate_next()
        return t

    def clear_queue(self) -> int:
        n = len(self.queue)
        self.queue.clear()
        self._auto_pick = None
        self._invalidate_next()
        return n

    def toggle_scene(self, key: str) -> bool:
        """씬 켜기. 지금 그 씬이 켜져 있으면 끄고 씬을 켜기 전 소리로 되돌린다. 켜졌으면 True."""
        target = EffectState.from_dict(BUILTIN_SCENES[key]).to_dict()
        cur = self.effects.to_dict()
        if cur == target:
            pre, self._pre_scene = self._pre_scene, None
            self.effects = EffectState.from_dict(pre) if pre else EffectState()
            return False
        if not any(cur == EffectState.from_dict(v).to_dict() for v in BUILTIN_SCENES.values()):
            self._pre_scene = cur           # 씬 → 다른 씬으로 바꿀 땐 맨 처음 소리를 그대로 기억
        self.effects = EffectState.from_dict(target)
        return True

    async def apply_effects(self, *, panel: bool = True) -> None:
        """현재 이펙트 상태를 지금 나오는 곡에 끊김 없이 적용."""
        cur = self.current
        m = self.mixer
        if cur is not None and cur.stream_url and not self.loading:
            with m.lock:
                p = m.pending
                if p is not None and p.track is cur and not m.pending_align:
                    m.swap(self._make_stream(cur, p.start_pos), m.pending_fade * FRAME_SEC, False)
                elif m.current is not None and m.current.track is cur:
                    live = cur.is_live
                    m.swap(self._make_stream(cur, m.current.position), 0.25 if not live else 0.1, align=not live)
        self._invalidate_next()
        await self.refresh_panel(force=panel)

    # ------------------------------------------------------------------ DJ 도구
    # 데크 번호(side): 0 = A(왼쪽), 1 = B(오른쪽). 대기열이 도는 쪽이 mixer.main ("ON AIR").
    def _fx_sig(self) -> tuple:
        e = self.effects
        rate = self.mixer.chs[self.mixer.main].pitch
        return (round(e.tempo() * rate, 4), e.pitch, tuple(k for k in e.active if k in ("nightcore", "vaporwave", "daycore")))

    def _side(self, side: int | None) -> int:
        return self.mixer.main if side is None else (1 if side else 0)

    def deck_track(self, side: int | None = None) -> Track | None:
        side = self._side(side)
        return self.current if side == self.mixer.main else self.side_track

    def deck_pos(self, side: int | None = None) -> float:
        side = self._side(side)
        return self.position() if side == self.mixer.main else self.mixer.side_position()

    def _deck_tempo(self, side: int) -> float:
        s = self.mixer.stream_of(side)
        return s.tempo if s is not None else self.effects.tempo()

    def deck_base_bpm(self, side: int | None = None) -> tuple[float | None, str | None]:
        """곡 자체의 BPM (속도 이펙트·피치 적용 전)."""
        side = self._side(side)
        t = self.deck_track(side)
        if t is None:
            return None, None
        k = track_key(t)
        if k in self._bpm_tap:
            return self._bpm_tap[k], "tap"
        fa = self.manager.ana_cache.get(k)
        if fa and fa.get("bpm"):
            return fa["bpm"], "grid"
        a = self._ana
        if side == self.mixer.main and a and a[0] is t and a[2].bpm:
            return a[2].bpm / a[1][0], "auto"
        return None, None

    def deck_bpm(self, side: int | None = None) -> tuple[float | None, str | None]:
        """지금 들리는 BPM (속도 이펙트·피치 페이더 반영)."""
        side = self._side(side)
        base, src = self.deck_base_bpm(side)
        if base is None:
            return None, None
        return round(base * self._deck_tempo(side) * self.mixer.chs[side].pitch, 1), src

    def dj_bpm(self) -> tuple[float | None, str | None]:
        return self.deck_bpm(None)

    def deck_key(self, side: int | None = None) -> tuple[str | None, str | None]:
        side = self._side(side)
        t = self.deck_track(side)
        if t is None:
            return None, None
        fa = self.manager.ana_cache.get(track_key(t))
        if fa and fa.get("key"):
            return fa["key"], fa["camelot"]
        a = self._ana
        if side == self.mixer.main and a and a[0] is t and a[1] == self._fx_sig():
            return a[2].key, a[2].camelot
        return None, None

    def dj_key(self) -> tuple[str | None, str | None]:
        return self.deck_key(None)

    def set_bpm(self, bpm: float | None, side: int | None = None) -> float | None:
        side = self._side(side)
        t = self.deck_track(side)
        if t is None:
            raise ValueError("재생 중인 곡이 없어요.")
        k = track_key(t)
        if bpm is None:
            self._bpm_tap.pop(k, None)
            return None
        bpm = max(40.0, min(250.0, float(bpm)))
        self._bpm_tap[k] = bpm / (self._deck_tempo(side) * self.mixer.chs[side].pitch)
        while len(self._bpm_tap) > 300:
            self._bpm_tap.pop(next(iter(self._bpm_tap)))
        return bpm

    def scale_bpm(self, factor: float, side: int | None = None) -> float | None:
        bpm, _ = self.deck_bpm(side)
        if bpm is None:
            raise ValueError("아직 BPM을 몰라요. TAP을 박자에 맞춰 눌러 주세요.")
        return self.set_bpm(bpm * factor, side)

    def loop_on(self, beats: float, slip: bool = False, side: int | None = None) -> None:
        side = self._side(side)
        if beats not in deck.LOOP_BEATS:
            raise ValueError("루프 길이가 이상해요.")
        self.mixer.loop_on(beats, self.deck_bpm(side)[0], slip, side)
        self._ensure_playing()

    def loop_off(self, side: int | None = None) -> None:
        self.mixer.loop_off(self._side(side))

    async def deck_seek(self, side: int | None, sec: float) -> None:
        side = self._side(side)
        if side == self.mixer.main:
            await self.seek(sec)
            return
        t = self.side_track
        if t is None:
            raise ValueError("데크가 비어 있어요.")
        if t.is_live:
            raise ValueError("라이브 방송은 탐색할 수 없어요.")
        if t.duration:
            sec = min(sec, max(0.0, t.duration - 1))
        await self.resolver.ensure_stream(t)
        if self.side_track is t:
            self.mixer.side_seek(self._make_stream(t, max(0.0, sec)))
            self._ensure_playing()

    async def beat_jump(self, beats: float, side: int | None = None) -> bool:
        """박자 단위로 앞/뒤로 건너뛰기. BPM을 모르면 120 기준 (False 반환)."""
        side = self._side(side)
        if self.deck_track(side) is None:
            raise ValueError("재생 중인 곡이 없어요.")
        base = self.deck_base_bpm(side)[0]
        # 곡 시간 기준 한 박 = 60 / 곡 BPM
        sec_per_beat = 60.0 / (base or 120.0 / self._deck_tempo(side))
        await self.deck_seek(side, max(0.0, self.deck_pos(side) + beats * sec_per_beat))
        return base is not None

    async def transition(self, kind: str) -> None:
        if kind not in TRANSITIONS:
            raise ValueError("그런 전환 효과는 없어요.")
        if self.current is None or self.mixer.current is None:
            raise ValueError("재생 중인 곡이 없어요.")
        if self.vc and self.vc.is_paused():
            self.vc.resume()
        self.mixer.chs[self.mixer.main].paused = False
        self.mixer.transition(kind, self.dj_bpm()[0])
        self._ensure_playing()
        await self.play_next(skip=True, fade=0.0)

    # ---- 핫큐 ----
    def _cue_store(self) -> dict:
        return self.store.setting(self.guild.id, "cues", {}) or {}

    def cues(self, side: int | None = None) -> list[float | None]:
        t = self.deck_track(side)
        if t is None:
            return [None] * NCUES
        c = self._cue_store().get(track_key(t))
        return (list(c) + [None] * NCUES)[:NCUES] if c else [None] * NCUES

    def _save_cues(self, t: Track, cues: list[float | None]) -> None:
        all_c = dict(self._cue_store())
        k = track_key(t)
        all_c.pop(k, None)
        if any(x is not None for x in cues):
            all_c[k] = cues
        while len(all_c) > 300:
            all_c.pop(next(iter(all_c)))
        self.store.set_setting(self.guild.id, "cues", all_c)

    async def cue(self, i: int, side: int | None = None) -> str:
        side = self._side(side)
        t = self.deck_track(side)
        if not 0 <= i < NCUES:
            raise ValueError(f"핫큐는 1~{NCUES}번이에요.")
        if t is None:
            raise ValueError("재생 중인 곡이 없어요.")
        if t.is_live:
            raise ValueError("라이브 방송엔 핫큐를 쓸 수 없어요.")
        cues = self.cues(side)
        if cues[i] is None:
            cues[i] = round(self.deck_pos(side), 2)
            self._save_cues(t, cues)
            return "set"
        await self.deck_seek(side, cues[i])
        return "jump"

    def cue_clear(self, i: int, side: int | None = None) -> None:
        t = self.deck_track(side)
        if t is None or not 0 <= i < NCUES:
            return
        cues = self.cues(side)
        cues[i] = None
        self._save_cues(t, cues)

    # ---- DJ 테이블: 데크 A/B ----
    async def load_deck(self, side: int, track: Track) -> None:
        """곡을 데크에 올림 (멈춘 상태로 대기 → PLAY). 방송 중인 데크에는 못 올림."""
        side = self._side(side)
        m = self.mixer
        if side == m.main:
            if self.current is not None:
                raise ValueError("이 데크는 지금 방송 중(ON AIR)이에요. 반대쪽 데크에 올려 주세요.")
            m.chs[side].paused = True
            if not await self._start(track):
                m.chs[side].paused = False
                raise ValueError("곡을 불러오지 못했어요.")
            asyncio.create_task(self.full_analyze(track))
            return
        self._side_gen += 1
        gen = self._side_gen
        self.side_track = track
        self.side_loading = True
        m.eject_side()
        try:
            await self.resolver.ensure_stream(track)
            if self.sponsorblock:
                try:
                    await asyncio.wait_for(self._sb_segments(track), 2.0)
                except asyncio.TimeoutError:
                    pass
        except Exception as e:
            if gen == self._side_gen:
                self.side_track = None
                self.side_loading = False
            raise ValueError(f"곡을 불러오지 못했어요: {e}")
        if gen != self._side_gen:
            return
        self.side_loading = False
        self._sync[side] = False
        m.load_side(self._make_stream(track, self._sb_start(track)), paused=True)
        self._cancel_idle()
        asyncio.create_task(self.full_analyze(track))

    def eject_deck(self, side: int) -> None:
        side = self._side(side)
        if side == self.mixer.main:
            raise ValueError("방송 중인 데크는 꺼낼 수 없어요. 정지(⏹)를 쓰세요.")
        self._side_gen += 1
        self.mixer.eject_side()
        self.side_track = None
        self.side_loading = False
        self._sync[side] = False

    async def deck_play(self, side: int, play: bool | None = None) -> bool:
        side = self._side(side)
        m = self.mixer
        ch = m.chs[side]
        if self.deck_track(side) is None:
            raise ValueError("데크가 비어 있어요. 곡을 먼저 올려 주세요.")
        want = ch.paused if play is None else play
        if want and m.stream_of(side) is None and side != m.main and not m.side_pending:
            await self.deck_seek(side, self._cue_pt.get(track_key(self.side_track), 0.0))  # 끝난 곡 → 큐 지점부터
        ch.paused = not want
        if want and self._sync[side] and not m.chs[1 - side].paused and m.stream_of(1 - side) is not None:
            self._phase_align(side)     # CDJ 비트 싱크처럼: SYNC 켠 데크를 틀면 박자 위치도 맞춰서 시작
        if want:
            if self.vc and self.vc.is_paused():
                self.vc.resume()
            self._ensure_playing()
        return want

    async def deck_cue_btn(self, side: int) -> str:
        """CDJ의 CUE: 멈춰 있으면 지금 위치를 큐 지점으로, 재생 중이면 큐 지점으로 돌아가 멈춤."""
        side = self._side(side)
        t = self.deck_track(side)
        if t is None:
            raise ValueError("데크가 비어 있어요.")
        ch = self.mixer.chs[side]
        k = track_key(t)
        if ch.paused:
            self._cue_pt[k] = round(self.deck_pos(side), 3)
            while len(self._cue_pt) > 200:
                self._cue_pt.pop(next(iter(self._cue_pt)))
            return "set"
        ch.paused = True
        await self.deck_seek(side, self._cue_pt.get(k, self._sb_start(t)))
        return "back"

    def set_pitch(self, side: int, pitch: float) -> None:
        side = self._side(side)
        self.mixer.chs[side].pitch = max(0.75, min(1.25, float(pitch)))
        self._sync[side] = False

    def set_bend(self, side: int, bend: float) -> None:
        self.mixer.chs[self._side(side)].bend = max(-0.12, min(0.12, float(bend)))

    def _sync_pitch(self, side: int) -> float | None:
        other = 1 - side
        target, _ = self.deck_bpm(other)
        base, _ = self.deck_base_bpm(side)
        if not target or not base:
            return None
        tempo = self._deck_tempo(side)
        best = None
        for f in (1.0, 2.0, 0.5):   # 반/두 배 BPM도 맞춰 봄
            p = target * f / (base * tempo)
            if best is None or abs(p - 1) < abs(best - 1):
                best = p
        return best

    def sync(self, side: int, on: bool = True) -> str:
        side = self._side(side)
        if not on:
            self._sync[side] = False
            return "SYNC 끔"
        if self.deck_track(side) is None or self.deck_track(1 - side) is None:
            raise ValueError("두 데크에 모두 곡이 있어야 SYNC할 수 있어요.")
        p = self._sync_pitch(side)
        if p is None:
            raise ValueError("BPM을 아직 몰라요. 분석이 끝나거나 TAP으로 맞춘 뒤에 눌러 주세요.")
        if not 0.75 <= p <= 1.25:
            raise ValueError("두 곡의 BPM 차이가 너무 커요 (±25% 넘음).")
        self.mixer.chs[side].pitch = p
        self._sync[side] = True
        self._sync[1 - side] = False
        aligned = self._phase_align(side)
        return "🔗 SYNC: BPM" + (" + 박자 위치까지 맞췄어요" if aligned else " 맞춤 (박자 위치는 넛지로 맞춰 주세요)")

    def _phase_align(self, side: int) -> bool:
        """두 곡의 비트 그리드로 박자 위치(위상)를 맞춤 — 이 데크를 조금 앞으로 건너뛰어서."""
        other = 1 - side
        ts, to = self.deck_track(side), self.deck_track(other)
        fs = self.manager.ana_cache.get(track_key(ts)) if ts else None
        fo = self.manager.ana_cache.get(track_key(to)) if to else None
        bs, bo = self.deck_base_bpm(side)[0], self.deck_base_bpm(other)[0]
        if not (fs and fo and bs and bo) or fs.get("offset") is None or fo.get("offset") is None:
            return False
        m = self.mixer
        with m.lock:
            ps, po = self.deck_pos(side), self.deck_pos(other)
            ph_s = ((ps - fs["offset"]) * bs / 60.0) % 1.0
            ph_o = ((po - fo["offset"]) * bo / 60.0) % 1.0
            delta = (ph_o - ph_s) % 1.0       # 이 데크가 앞으로 가야 할 박자 (0~1)
            sec = delta * 60.0 / bs           # 곡 시간
            m.phase_skip(side, int(sec / self._deck_tempo(side) * deck.SR))
        return True

    def deck_hp(self, side: int, on: bool) -> None:
        self.mixer.chs[self._side(side)].cue = bool(on)

    def _promote_side(self) -> None:
        """반대쪽 데크가 방송을 이어받음: 크로스페이더를 넘겼거나, 방송 중이던 곡이 끝났을 때."""
        m = self.mixer
        old, new = self.current, self.side_track
        if new is None:
            return
        self._start_gen += 1
        m.swap_roles()
        self.loading = False
        self.current = new
        self.side_track = old if m.side is not None else None
        self.side_loading = False
        self._sync[m.main] = False          # 방송을 이어받은 곡이 새로 올린 곡을 따라가지 않게
        if old is not None:
            self.history.append(old)
            if self.repeat == "queue":
                self.queue.append(old)
        self._next_gen += 1
        self._cancel_idle()
        log.info("🎚️ 데크 %s 가 방송을 이어받음: %s", "AB"[m.main], new.title[:40])
        asyncio.create_task(self.refresh_panel(force=True, announce=True))

    def _dj_table_tick(self) -> None:
        m = self.mixer
        for side in (0, 1):
            if self._sync[side]:
                if self.deck_track(side) is None or self.deck_track(1 - side) is None:
                    self._sync[side] = False
                    continue
                p = self._sync_pitch(side)
                if p is not None and 0.75 <= p <= 1.25 and abs(p - m.chs[side].pitch) > 1e-4:
                    m.chs[side].pitch = p
        main_ch = m.chs[m.main]
        handover = (m.side_playing() and self.side_track is not None and not self.side_loading
                    and (self.current is None or main_ch.paused or m.xf_gain(m.main) * main_ch.fader < 0.03))
        self._promo_ticks = self._promo_ticks + 1 if handover else 0
        if self._promo_ticks >= 6:   # 1.5초 동안 반대쪽만 들리면
            self._promo_ticks = 0
            self._promote_side()

    async def full_analyze(self, t: Track) -> dict | None:
        """곡 전체를 한 번 받아서 파형·BPM·비트 그리드·키를 계산 (곡마다 한 번, 캐시)."""
        k = track_key(t)
        mgr = self.manager
        if k in mgr.ana_cache:
            res = mgr.ana_cache[k]
            t.trim_start = float(res.get("lead") or 0.0)
            t.trim_end = res.get("end")
            return res
        if t.is_live or (t.duration and t.duration > 20 * 60) or k in mgr.ana_busy:
            return None
        mgr.ana_busy.add(k)
        res = None
        try:
            for attempt in range(2):
                try:
                    await self.resolver.ensure_stream(t, alt=attempt > 0)
                    async with mgr.ana_sem:
                        res = await self.loop.run_in_executor(None, _decode_analyze, self.cfg.ffmpeg,
                                                              t.stream_url, t.headers)
                    break
                except Exception as e:
                    msg = str(e)
                    if attempt == 0 and ("403" in msg or "Forbidden" in msg):
                        # 이 주소는 유튜브가 거부함 → 새 주소로 바꿔 다시 (주소를 비워 두지는 않음:
                        # 그 사이 곡을 시작하는 쪽이 빈 주소를 보면 곡이 멈춘 것처럼 됨)
                        log.info("곡 분석: 스트림 주소 거부(403) → 새 주소로 다시: %s", t.title[:40])
                        continue
                    log.info("곡 분석 실패 (%s): %s", t.title[:40], msg[-160:])
                    res = None
                    break
        finally:
            mgr.ana_busy.discard(k)
        if res:
            t.trim_start = float(res.get("lead") or 0.0)
            t.trim_end = res.get("end")
            mgr.ana_cache[k] = res
            while len(mgr.ana_cache) > 40:
                mgr.ana_cache.pop(next(iter(mgr.ana_cache)))
            log.info("🎼 분석 완료: %s · BPM %s · 키 %s", t.title[:40], res.get("bpm"), res.get("key"))
        return res

    def deck_state(self, side: int) -> dict:
        m = self.mixer
        ch = m.chs[side]
        main = side == m.main
        t = self.deck_track(side)
        s = m.stream_of(side)
        k = track_key(t) if t else None
        fa = self.manager.ana_cache.get(k) if k else None
        bpm, src = self.deck_bpm(side)
        base, _ = self.deck_base_bpm(side)
        key, cam = self.deck_key(side)
        playing = bool(t and s is not None and not ch.paused and not (main and self.is_paused))
        lp = ch.looper
        pos = self.deck_pos(side) if t else 0.0
        speed = self._deck_tempo(side) * ch.rate if playing else 0.0
        buf = lp.buf
        if lp.active and not lp.slip and buf is not None and t:
            # 루프 중엔 스트림이 멈춰 있으니, 화면 재생 위치는 루프 안에서 도는 위치로
            pos -= (len(buf) - lp.idx) / 2 / deck.SR * self._deck_tempo(side) * ch.rate
        return {
            "track": {"title": t.title, "author": t.author, "duration": t.duration, "thumb": t.thumbnail,
                      "live": t.is_live} if t else None,
            "main": main, "loading": (self.loading if main else self.side_loading) and t is not None,
            "playing": playing, "pos": round(max(0.0, pos), 3),
            "speed": round(speed, 5),
            "pitch": round(ch.pitch, 5), "bend": ch.bend, "sync": self._sync[side],
            "bpm": bpm, "bpm_src": src, "base_bpm": base, "offset": fa.get("offset") if fa else None,
            "tempo": self._deck_tempo(side), "key": key, "camelot": cam,
            "wave": k if fa else None, "analyzing": bool(k and k in self.manager.ana_busy),
            "cues": self.cues(side), "cue_pt": self._cue_pt.get(k) if k else None,
            "loop": {"on": lp.active, "beats": lp.beats if lp.active else None, "slip": lp.slip,
                     "end": round(self.deck_pos(side), 3) if lp.active and not lp.slip and t else None},
            "filter": ch.bus.filter, "iso": ch.bus.iso, "kill": ch.bus.kill,
            "fader": ch.fader, "hp": ch.cue, "gain": round(ch.gain, 3),
        }

    # ---- 녹음 ----
    @property
    def rec_dir(self) -> Path:
        d = self.cfg.data_dir / "recordings"
        d.mkdir(exist_ok=True)
        return d

    def start_recording(self) -> Path:
        name = re.sub(r"[^\w-]+", "_", self.guild.name)[:24].strip("_") or "mix"
        path = self.rec_dir / f"{name}-{datetime.now():%Y%m%d-%H%M%S}.mp3"
        self.mixer.start_recording(self.cfg.ffmpeg, path)
        self.rec_file = path
        self._ensure_playing()
        return path

    def stop_recording(self) -> tuple[Path, float] | None:
        r = self.mixer.stop_recording()
        self.rec_file = None
        return (r.path, r.seconds) if r else None

    # ---- 재생목록 저장 ----
    def save_playlist(self, name: str) -> int:
        name = name.strip()[:40]
        if not name:
            raise ValueError("이름을 넣어 주세요.")
        tracks = ([self.current] if self.current else []) + self.queue
        if not tracks:
            raise ValueError("저장할 곡이 없어요.")
        if name not in self.store.playlists(self.guild.id) and len(self.store.playlists(self.guild.id)) >= 50:
            raise ValueError("재생목록은 50개까지 저장할 수 있어요.")
        self.store.save_playlist(self.guild.id, name, [track_to_dict(t) for t in tracks[:500]])
        return len(tracks[:500])

    async def load_playlist(self, name: str) -> int:
        data = self.store.playlists(self.guild.id).get(name)
        if not data:
            raise ValueError("그런 재생목록이 없어요.")
        await self.enqueue([track_from_dict(d) for d in data])
        return len(data)

    # ---- SponsorBlock: 노래가 아닌 구간 건너뛰기 ----
    async def _sb_segments(self, t: Track) -> list[tuple[float, float]]:
        vid = t.video_id
        if not self.sponsorblock or not vid or t.is_live:
            return []
        cache: dict = self.manager.sb_cache
        if vid in cache:
            return cache[vid]
        if vid in self._sb_tried:
            return []
        self._sb_tried.add(vid)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as s:
                async with s.get(SB_URL, params={"videoID": vid, "categories": json.dumps(SB_CATS)}) as r:
                    if r.status == 404:
                        segs = []
                    elif r.status == 200:
                        data = await r.json(content_type=None)
                        segs = sorted((float(x["segment"][0]), float(x["segment"][1])) for x in data
                                      if x.get("actionType", "skip") == "skip")
                    else:
                        return []
        except Exception as e:
            log.info("SponsorBlock 조회 실패: %s", e)
            return []
        cache[vid] = segs
        while len(cache) > 1000:
            cache.pop(next(iter(cache)))
        if segs:
            log.info("SponsorBlock: %s 에서 건너뛸 구간 %d개", t.title[:40], len(segs))
        return segs

    def _sb_start(self, t: Track) -> float:
        if not self.sponsorblock or not t.video_id:
            return 0.0
        segs = self.manager.sb_cache.get(t.video_id) or []
        pos = 0.0
        for a, b in segs:
            if a <= pos + 1.0:
                pos = max(pos, b)
        if t.duration and pos >= t.duration - 3:
            return 0.0
        return pos

    def set_sponsorblock(self, on: bool) -> None:
        self.sponsorblock = on
        self.store.set_setting(self.guild.id, "sponsorblock", on)

    async def _sb_check(self) -> None:
        cur, m = self.current, self.mixer
        if (not self.sponsorblock or cur is None or not cur.video_id or self.loading or self.is_paused
                or m.pending is not None or m.looper.active or m.current is None or m.current.track is not cur):
            return
        segs = self.manager.sb_cache.get(cur.video_id)
        if segs is None:
            if cur.video_id not in self._sb_tried:
                asyncio.create_task(self._sb_segments(cur))
            return
        pos = self.position()
        for a, b in segs:
            if a <= pos < b - 1.0 and (id(cur), a) not in self._sb_done:
                self._sb_done.add((id(cur), a))
                log.info("⏭️ 노래가 아닌 구간 건너뜀 (%s → %s초)", round(pos), round(b))
                if cur.duration and b >= cur.duration - 1:
                    await self.skip()
                else:
                    await self.seek(b)
                return

    # ---- BPM / 키 분석 ----
    async def _analyze(self) -> None:
        cur, m = self.current, self.mixer
        if (cur is None or self.loading or self.is_paused or m.current is None or m.current.track is not cur
                or m.looper.active or m.cur_frames < 300 or m.outgoing):
            return
        sig = self._fx_sig()
        a = self._ana
        if a is None or a[0] is not cur or a[1] != sig:
            na = deck.TrackAnalysis()
            if a and a[0] is cur and a[2].bpm:  # 속도만 바뀌었으면 이전 값을 환산해 둠
                na.bpm = round(a[2].bpm * sig[0] / a[1][0], 1)
            a = self._ana = (cur, sig, na)
        if a[2].windows >= 12:
            return
        with m.lock:
            snap = m.hist.last(deck.SR * 8)
        self._ana_busy = True
        try:
            await self.loop.run_in_executor(None, a[2].add, snap)
        finally:
            self._ana_busy = False

    async def _dj_loop(self) -> None:
        n = 0
        try:
            while True:
                await asyncio.sleep(0.25)
                n += 1
                try:
                    await self._sb_check()
                    self._dj_table_tick()
                    if n % 16 == 0 and not self._ana_busy:
                        await self._analyze()
                    r = self.mixer.recorder
                    if r is not None and r.seconds > REC_MAX_SEC:
                        self.stop_recording()
                        await self.notify("⏺️ 녹음이 3시간을 넘어서 자동으로 멈췄어요.")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("DJ 루프 오류")
        except asyncio.CancelledError:
            pass

    def dj_state(self) -> dict:
        bpm, src = self.dj_bpm()
        key, cam = self.dj_key()
        m = self.mixer
        lp = m.looper
        r = m.recorder
        a = self._ana
        return {
            "bpm": bpm, "bpm_src": src, "key": key, "camelot": cam,
            "analyzing": bool(self.current and not bpm and not (a and a[0] is self.current and a[2].windows >= 3)),
            "filter": m.bus.filter, "iso": m.bus.iso, "kill": m.bus.kill,
            "loop": {"on": lp.active, "beats": lp.beats if lp.active else None, "slip": lp.slip},
            "cues": self.cues(),
            "rec": {"on": r is not None, "sec": round(r.seconds, 1) if r else 0,
                    "file": self.rec_file.name if r and self.rec_file else None},
            "sponsorblock": self.sponsorblock,
            "main": m.main, "decks": [self.deck_state(0), self.deck_state(1)],
            "xf": m.xf, "xf_curve": m.xf_curve, "hp_mix": m.hp_mix, "level": round(m.level, 3),
            "playlists": [{"name": k, "count": len(v)} for k, v in sorted(self.store.playlists(self.guild.id).items())],
        }

    # ------------------------------------------------------------------ 효과음
    def sfx_names(self) -> dict[str, str]:
        """{키: 표시이름}"""
        out = {k: v[0] for k, v in BUILTIN_SFX.items()}
        try:
            for p in sorted(Path(self.cfg.sfx_dir).iterdir()):
                if p.suffix.lower() in SFX_EXTS:
                    out[f"file:{p.name}"] = f"🔈 {p.stem}"
        except FileNotFoundError:
            pass
        return out

    def play_sfx(self, key: str) -> str:
        if key in BUILTIN_SFX:
            label, graph = BUILTIN_SFX[key]
            stream = PCMStream(self.cfg.ffmpeg, graph, lavfi=True, max_frames=1500)
        elif key.startswith("file:"):
            p = (Path(self.cfg.sfx_dir) / key[5:]).resolve()
            if p.parent != Path(self.cfg.sfx_dir).resolve() or not p.is_file():
                raise ValueError("그런 효과음이 없어요.")
            label = p.stem
            stream = PCMStream(self.cfg.ffmpeg, str(p), max_frames=3000)
        else:
            raise ValueError("그런 효과음이 없어요.")
        if sum(not isinstance(x, BufferStream) for x in self.mixer.sfx) >= 4:
            raise ValueError("효과음이 너무 많이 겹쳤어요. 잠깐 뒤에 다시!")
        self.mixer.play_sfx(stream)
        self._ensure_playing()
        return label

    async def play_pad(self, kit: str, idx: int) -> None:
        """런치패드 한 칸 치기. 메모리에 렌더링된 소리를 바로 얹는다 (최대 12개 동시, 넘치면 오래된 것부터 끊음)."""
        bank: PadBank = self.manager.pads
        data = bank.cached(kit, idx)
        if data is None:   # 아직 안 만들어진 소리만 FFmpeg로 (전용 스레드, 곡 분석 작업과 안 겹치게)
            data = await self.loop.run_in_executor(bank.pool, bank.render, kit, idx)
        pads = [x for x in self.mixer.sfx if isinstance(x, BufferStream)]
        for old in pads[: max(0, len(pads) - 11)]:
            old.close()
        self.mixer.play_sfx(BufferStream(data))
        self.mixer.keep_awake(90)
        self.beat.record_hit(data, {"kit": kit, "i": idx})
        self.last_pad = time.time()
        self._ensure_playing()

    # ---- 가상악기 ----
    def note_on(self, note: int, vel: int, inst: str | None = None) -> None:
        v = self.keys.note_on(note, vel, inst)
        if v is None:
            return
        self.mixer.play_sfx(v)
        self.mixer.keep_awake(90)
        self.last_pad = time.time()
        self._ensure_playing()

    def note_off(self, note: int) -> None:
        rv = self.keys.note_off(note)
        if rv is not None:   # 샘플 악기의 뗄 때 소리 (피아노 댐퍼 등)
            self.mixer.play_sfx(rv)

    def keys_state(self) -> dict:
        k = self.keys
        return {"inst": k.inst, "pedal": k.pedal, "held": sorted(k.held), "vol": round(k.gain * 100)}

    def pad_ready(self) -> None:
        """런치패드 화면을 열면 미리 송출을 켜 둔다 → 첫 패드부터 바로 나옴."""
        if self.vc and self.vc.is_connected():
            self.mixer.keep_awake(90)
            self._ensure_playing()

    def beat_state(self) -> dict:
        return self.beat.state()

    # ---- 비트: 노래 박자 따라가기 · 자동 비트 · 프리셋 ----
    def song_grid(self, pos: float | None = None) -> tuple[float, float] | None:
        """지금 곡의 (원곡 BPM, 박 위치 초). 분석 전이면 None.
        pos 를 주면 곡 중간에 BPM이 바뀌는 곡은 그 위치 구간의 BPM · 박 위치."""
        t = self.current
        if t is None or t.is_live:
            return None
        fa = self.manager.ana_cache.get(track_key(t))
        if not fa or not fa.get("bpm") or fa.get("offset") is None:
            return None
        if pos is not None and fa.get("tempo"):
            seg = None
            for s in fa["tempo"]:
                if s[0] > pos:
                    break
                seg = s
            if seg:
                return float(seg[1]), float(seg[2])
        return float(fa["bpm"]), float(fa["offset"])

    def beat_sync(self, force: bool = False) -> bool:
        """비트 루프를 노래의 박자 위치에 맞춤 (믹서와 같은 잠금 안에서 → 프레임 단위로 정확)."""
        if self.song_grid() is None:
            return False
        m = self.mixer
        with m.lock:
            c = m.current
            if c is None or c.track is not self.current or m.pending is not None:
                return False
            if m.looper.active and not m.looper.slip:
                return False
            g = self.song_grid(c.position)   # 곡 중간에 BPM이 바뀌면 그 구간 BPM으로 (조금 늦게 따라감)
            if g is None:
                return False
            base, off = g
            nb = self.beat.bars * 4
            beats = (c.position - off) * base / 60.0
            self.beat.set_speed(c.tempo * m.chs[m.main].rate)
            self.beat.follow_to((beats % nb) / nb, base, force)   # 속도 배율은 루프가 따로 곱함
        return True

    def set_beat_follow(self, on: bool) -> bool:
        self.beat.follow = on
        if on:
            self.beat_sync(force=True)
            if self._follow_task is None or self._follow_task.done():
                self._follow_task = asyncio.create_task(self._follow_loop())
        return on

    async def _follow_loop(self) -> None:
        while self.beat.follow:
            await asyncio.sleep(0.25)
            if self.beat.playing:
                t = self.current
                if t is not None and not t.is_live and self.song_grid() is None                         and track_key(t) not in self.manager.ana_busy                         and (self._follow_ana[0] != track_key(t) or time.time() - self._follow_ana[1] > 60):
                    self._follow_ana = (track_key(t), time.time())
                    asyncio.create_task(self.full_analyze(t))   # 새 곡 BPM을 아직 모르면 분석부터 (곡마다 1분에 한 번)
                try:
                    self.beat_sync()
                except Exception:
                    log.debug("비트 맞추기 실패", exc_info=True)
        self._follow_task = None

    def _valid_src(self, src: dict) -> dict:
        if not isinstance(src, dict):
            raise ValueError("패턴 형식이 이상해요.")
        g = float(src.get("g", 1.0))
        g = min(2.0, max(0.0, g))
        if "kit" in src:
            kit, i = str(src["kit"]), int(src["i"])
            if not (0 <= i < 64):
                raise ValueError("패드 번호가 이상해요.")
            return {"kit": kit, "i": i, "g": g}
        inst = str(src.get("inst", ""))
        if inst not in INSTRUMENTS:
            raise ValueError(f"모르는 악기예요: {inst[:20]}")
        notes = [int(n) for n in list(src.get("notes") or [])[:8] if 0 <= int(n) <= 127]
        if not notes:
            raise ValueError("음이 없어요.")
        dur = min(8.0, max(0.05, float(src.get("dur", 0.5))))
        return {"inst": inst, "notes": notes, "dur": round(dur, 3), "g": g}

    async def render_src(self, src: dict) -> np.ndarray:
        from . import instrument
        ver = instrument.BANK.version if instrument.BANK is not None and "inst" in src else 0
        key = json.dumps({**{k: v for k, v in src.items() if k != "g"}, "_v": ver}, sort_keys=True)
        data = self._src_cache.get(key)
        if data is None:
            if "kit" in src:
                bank: PadBank = self.manager.pads
                data = bank.cached(src["kit"], src["i"])
                if data is None:
                    data = await self.loop.run_in_executor(bank.pool, bank.render, src["kit"], src["i"])
            else:
                data = await self.loop.run_in_executor(
                    None, Keyboard().render_chord, src["inst"], src["notes"], src["dur"])
            self._src_cache[key] = data
            while len(self._src_cache) > 300:
                self._src_cache.pop(next(iter(self._src_cache)))
        pcm = np.frombuffer(data, np.int16).astype(np.float32)
        g = src.get("g", 1.0)
        return pcm * g if g != 1.0 else pcm

    async def beat_load(self, data: dict, label: str = "") -> int:
        """저장해 둔 비트 패턴 불러오기 → 바로 반복 재생."""
        hits_in = list(data.get("hits") or [])[:512]
        if not hits_in:
            raise ValueError("빈 패턴이에요.")
        bars = int(data.get("bars", 4))
        bpm = float(data.get("bpm", self.beat.bpm))
        hits = []
        for h in hits_in:
            src = self._valid_src(h)
            f = float(h.get("f", 0.0)) % 1.0
            hits.append((f, await self.render_src(src), src))
        self.beat.load(bpm, bars, hits, label or str(data.get("label", ""))[:40])
        if self.beat.follow:
            self.beat_sync(force=True)
        self.mixer.keep_awake(90)
        self._ensure_playing()
        return len(hits)

    async def beat_grid(self, data: dict) -> int:
        """웹의 '비트 찍기' 칸에서 보낸 패턴으로 바꿔 끼움. 돌고 있던 루프는 멈추지 않고 그 자리에서 이어짐."""
        b = self.beat
        hits_in = list(data.get("hits") or [])[:512]
        bars = int(data.get("bars", b.bars))
        if not hits_in:
            b.clear()
            return 0
        was = b.playing
        hits = []
        for h in hits_in:
            src = self._valid_src(h)
            hits.append((float(h.get("f", 0.0)) % 1.0, await self.render_src(src), src))
        b.load(b.bpm, bars, hits, "직접 찍은 비트")
        if not was and not b.follow and self.song_grid():
            self.set_beat_follow(True)      # 노래가 나오고 있으면 처음부터 노래 박자에 맞춰
        elif b.follow:
            self.beat_sync(force=True)
        self.mixer.keep_awake(90)
        self._ensure_playing()
        return len(hits)

    async def beat_auto(self, style: str = "auto", *, drums: bool = True, bass: bool = True,
                        chords: bool = True, bars: int = 4) -> str:
        t = self.current
        if t is None:
            raise ValueError("노래가 나오고 있을 때 쓸 수 있어요.")
        if t.is_live:
            raise ValueError("라이브 방송은 박자를 분석할 수 없어요.")
        if not (drums or bass or chords):
            raise ValueError("드럼 · 베이스 · 코드 중 하나는 켜 주세요.")
        fa = await self.full_analyze(t)
        if t is not self.current:
            raise ValueError("곡이 바뀌었어요. 다시 눌러 주세요.")
        if not fa or not fa.get("bpm"):
            raise ValueError("이 곡은 박자를 찾지 못했어요.")
        bpm = self.deck_base_bpm()[0] or fa["bpm"]   # 원곡 BPM (속도 이펙트는 루프가 따로 따라감)
        st = autobeat.pick_style(style, bpm * self.beat.speed)
        pat = autobeat.make_pattern(st, fa.get("key"), bpm, bars, drums, bass, chords)
        n = bars * 16
        hits = [(step / n, await self.render_src(src), src) for step, src in pat]
        label = f"자동 · {autobeat.STYLES[st].split(' ')[0]} · {fa.get('key') or '?'}"
        self.beat.load(bpm, bars, hits, label)
        self.set_beat_follow(True)
        self.mixer.keep_awake(90)
        self._ensure_playing()
        return f"🤖 자동 비트: {autobeat.STYLES[st]} · {bpm:g} BPM · 키 {fa.get('key') or '모름'} — 노래 박자에 맞춰 돌아요"

    def set_sfx_volume(self, vol: int) -> int:
        vol = max(0, min(200, int(vol)))
        self.mixer.sfx_volume = vol / 100
        self.store.set_setting(self.guild.id, "sfx_volume", vol)
        return vol

    # ------------------------------------------------------------------ 메시지 / 패널
    async def notify(self, text: str) -> None:
        if self.text_channel:
            try:
                await self.text_channel.send(text, delete_after=30, silent=True)
            except discord.HTTPException:
                pass

    async def refresh_panel(self, *, force: bool = False, announce: bool = False) -> None:
        from .panel import PanelView, build_embed

        if self.text_channel is None:
            return
        if not force and time.monotonic() - self._panel_last < 4:
            return
        async with self._panel_lock:
            self._panel_last = time.monotonic()
            embed = build_embed(self)
            alive = self.vc is not None
            msg = self.panel_msg
            # 곡이 바뀌었는데 패널이 채팅 위로 밀려났으면 맨 아래로 다시 띄움
            if msg is not None and announce and alive:
                last_id = getattr(self.text_channel, "last_message_id", None)
                if last_id and last_id != msg.id:
                    try:
                        await msg.delete()
                    except discord.HTTPException:
                        pass
                    msg = self.panel_msg = None
            if msg is None:
                if not alive or (self.current is None and not announce):
                    return
                if self.panel_view:
                    self.panel_view.stop()
                self.panel_view = PanelView(self)
                try:
                    self.panel_msg = await self.text_channel.send(embed=embed, view=self.panel_view, silent=True)
                except discord.HTTPException:
                    pass
                return
            if self.panel_view is None:
                self.panel_view = PanelView(self)
            self.panel_view.sync()
            try:
                await msg.edit(embed=embed, view=self.panel_view if alive else None)
            except discord.NotFound:
                self.panel_msg = None
            except discord.HTTPException:
                pass

    async def resend_panel(self, channel: discord.abc.Messageable) -> None:
        self.text_channel = channel
        if self.panel_msg:
            try:
                await self.panel_msg.delete()
            except discord.HTTPException:
                pass
            self.panel_msg = None
        await self.refresh_panel(force=True, announce=True)

    def voice_info(self) -> dict:
        """음성 송출 상태 (진단용): 종단간 암호화(DAVE) 준비 여부, 핑, 믹서 처리 시간."""
        vc = self.vc
        if not vc or not vc.is_connected():
            return {"on": False}
        st = getattr(vc, "_connection", None)
        dave = int(getattr(st, "dave_protocol_version", 0) or 0)
        ready = bool(getattr(st, "can_encrypt", False)) if dave else True
        try:
            lat = vc.average_latency
        except Exception:
            lat = float("inf")
        m = self.mixer
        humans = [x for x in getattr(vc.channel, "members", []) if not x.bot]
        return {"on": True, "e2ee": dave, "ready": ready, "sending": vc.is_playing(),
                "ping": round(lat * 1000) if math.isfinite(lat) else None,
                "mix_ms": round(m.read_ms, 2), "mix_max": round(m.read_max, 1), "slow": m.slow_reads,
                "listeners": len(humans)}

    def _voice_line(self, v: dict) -> str:
        enc = (f"E2EE v{v['e2ee']} {'준비됨' if v['ready'] else '❌ 준비 안 됨'}" if v["e2ee"] else "암호화 없음")
        return (f"{enc} · 듣는 사람 {v['listeners']}명 · 송출 {'중' if v['sending'] else '멈춤'} · 핑 {v['ping']}ms"
                f" · 프레임 평균 {v['mix_ms']}ms 최대 {v['mix_max']}ms · 20ms 초과 {v['slow']}번")

    async def _tick_loop(self) -> None:
        """재생 중엔 10초마다 진행바 갱신 + 음성 송출 상태 점검."""
        n = 0
        last_key = None
        not_ready = 0
        try:
            while True:
                await asyncio.sleep(5)
                n += 1
                try:
                    v = self.voice_info()
                    if v.get("on"):
                        key = (v["e2ee"], v["ready"])
                        if key != last_key or n % 60 == 0:   # 바뀌었을 때 + 5분마다
                            log.info("🔊 음성 상태 [%s]: %s", self.guild.name, self._voice_line(v))
                            last_key = key
                            self.mixer.read_max = 0.0
                        bad = v["e2ee"] and not v["ready"] and v["listeners"] > 0 and self.current is not None
                        not_ready = not_ready + 1 if bad else 0
                        if not_ready == 4:   # 20초 넘게 암호화가 안 되면 → 다른 사람에게 안 들림
                            log.warning("E2EE(DAVE) 세션이 준비되지 않아 소리가 안 들릴 수 있어요 → 음성 재연결")
                            await self.reconnect_voice()
                            not_ready = 0
                except Exception:
                    log.exception("voice health")
                if n % 2 == 0 and self.current is not None and self.panel_msg is not None and not self.is_paused:
                    await self.refresh_panel()
        except asyncio.CancelledError:
            pass

    async def reconnect_voice(self) -> bool:
        """대기열·재생 위치는 그대로 두고 음성 연결만 새로 맺는다."""
        vc = self.vc
        if vc is None or vc.channel is None:
            return False
        ch = vc.channel
        self._reconnecting = True
        try:
            try:
                vc.stop()
            except Exception:
                pass
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass
            await asyncio.sleep(1.0)
            self.vc = await ch.connect(self_deaf=True, timeout=20)
            self._ensure_playing()
            log.info("🔁 음성 재연결: %s", ch.name)
            return True
        finally:
            self._reconnecting = False


class PlayerManager:
    def __init__(self, bot: discord.Client, cfg: "Config", store: "Store", pads: PadBank | None = None) -> None:
        self.bot = bot
        self.cfg = cfg
        self.store = store
        self.resolver = Resolver(cfg)
        self.pads = pads or PadBank(cfg.ffmpeg, Path(cfg.sfx_dir) / "launchpad")
        self.players: dict[int, GuildPlayer] = {}
        self.sb_cache: dict[str, list[tuple[float, float]]] = {}
        self.ana_cache: dict[str, dict] = {}       # 곡 키 → 전체 분석 (파형·BPM·비트 그리드·키)
        self.ana_busy: set[str] = set()
        self.ana_sem = asyncio.Semaphore(1)        # 분석은 한 번에 하나 (라즈베리파이 배려)

    def get(self, guild: discord.Guild) -> GuildPlayer:
        p = self.players.get(guild.id)
        if p is None:
            p = self.players[guild.id] = GuildPlayer(self, guild)
        return p

    def peek(self, guild_id: int) -> GuildPlayer | None:
        return self.players.get(guild_id)
