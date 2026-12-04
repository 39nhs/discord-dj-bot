"""서버(길드)별 플레이어: 대기열, 반복, 자동재생, 이펙트, 크로스페이드, 효과음."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

import discord

from .audio import FRAME_SEC, Mixer, PCMStream
from .effects import EffectState
from .launchpad import BufferStream, PadBank
from .sources import Resolver, Track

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
        self.autoplay: bool = bool(self.store.setting(guild.id, "autoplay", False))
        self.effects = EffectState()

        vol = self.store.setting(guild.id, "volume", self.cfg.default_volume)
        self.mixer = Mixer(self._emit, volume=vol / 100)
        self.mixer.crossfade = float(self.store.setting(guild.id, "crossfade", self.cfg.default_crossfade))
        self.mixer.sfx_volume = float(self.store.setting(guild.id, "sfx_volume", 80)) / 100

        self.text_channel: discord.abc.Messageable | None = None
        self.panel_msg: discord.Message | None = None
        self.panel_view = None
        self._panel_last = 0.0
        self._panel_lock = asyncio.Lock()
        self._ticker: asyncio.Task | None = None
        self._idle_task: asyncio.Task | None = None
        self._start_gen = 0
        self._next_gen = 0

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
        self.current = None
        self.mixer.close_all()
        if self._ticker:
            self._ticker.cancel()
        self._cancel_idle()
        if self.vc:
            try:
                await self.vc.disconnect(force=True)
            except Exception:
                pass
        self.vc = None
        if reason:
            await self.notify(reason)
        await self.refresh_panel(force=True)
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
        self.current = track
        self._next_gen += 1
        asyncio.create_task(self.refresh_panel(force=True, announce=True))

    async def _on_ended(self, track: Track | None, failed: bool, err: str) -> None:
        if track is None or track is not self.current:
            return
        if failed:
            track.stream_url = None
            await self.notify(f"⚠️ **{track.display}** 재생 실패: {err[:200]}")
        await self.play_next(skip=failed)

    async def _on_pending_failed(self, track: Track | None, err: str) -> None:
        if track is not None:
            track.stream_url = None
        if track is None or track is not self.current:
            return
        m = self.mixer.current
        if m is not None and m.track is track:
            await self.notify(f"⚠️ 효과/탐색 적용 실패: {err[:200]}")
        else:
            await self.notify(f"⚠️ **{track.display}** 재생 실패: {err[:200]}")
            await self.play_next(skip=True)

    # ------------------------------------------------------------------ 대기열 로직
    def _peek_next(self, skip: bool = False) -> Track | None:
        if self.repeat == "track" and self.current and not skip:
            return self.current
        if self.queue:
            return self.queue[0]
        if self.repeat == "queue" and self.current:
            return self.current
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
        return self.queue.pop(0) if self.queue else None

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
        rel = await self.resolver.related(seed, exclude, n=3)
        for t in rel:
            t.requester_id = None
        if rel:
            self.queue.extend(rel)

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
        try:
            await self.resolver.ensure_stream(t)
        except Exception as e:
            log.info("다음 곡 준비 실패: %s", e)
            return
        if gen != self._next_gen or cur is not self.current:
            return
        self.mixer.set_next(self._make_stream(t))

    def _make_stream(self, track: Track, seek: float = 0.0) -> PCMStream:
        return PCMStream(
            self.cfg.ffmpeg, track.stream_url, af=self.effects.build(),
            seek=0.0 if track.is_live else seek, headers=track.headers,
            tempo=self.effects.tempo(), track=track,
        )

    async def _start(self, track: Track, *, seek: float = 0.0, fade: float = 0.0, align: bool = False) -> bool:
        self._start_gen += 1
        gen = self._start_gen
        self.current = track
        self.loading = True
        self._invalidate_next()
        self._cancel_idle()
        asyncio.create_task(self.refresh_panel(force=True, announce=True))
        try:
            await self.resolver.ensure_stream(track)
        except Exception as e:
            if gen == self._start_gen:
                self.loading = False
                self.current = None
                await self.notify(f"⚠️ **{track.display}** 을(를) 재생할 수 없어요: {e}")
            return False
        if gen != self._start_gen:
            return True  # 그 사이 다른 곡이 시작됨
        self.loading = False
        self.mixer.swap(self._make_stream(track, seek), fade, align)
        self._ensure_playing()
        return True

    async def play_next(self, *, skip: bool = False, fade: float = 0.0) -> None:
        for _ in range(8):
            if self._peek_next(skip) is None and self.autoplay and self.repeat != "queue":
                await self._fill_autoplay()
            t = self._take_next(skip)
            if t is None:
                self._go_idle()
                return
            if await self._start(t, fade=fade):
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
        await asyncio.sleep(self.cfg.idle_timeout)
        if self.current is None and not self.queue:
            await self.disconnect("💤 한동안 재생이 없어 음성 채널에서 나갔어요.")

    def _cancel_idle(self) -> None:
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
        self._idle_task = None

    # ------------------------------------------------------------------ 공개 조작
    async def enqueue(self, tracks: list[Track], *, front: bool = False) -> int:
        """대기열에 추가하고, 아무것도 안 나오고 있으면 바로 재생. 대기열 위치(1-based) 반환."""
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
            self._invalidate_next()
            await self.refresh_panel()
        return pos

    def _skip_fade(self) -> float:
        return min(self.crossfade, 3.0) if self.crossfade > 0 else 0.3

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

    async def seek(self, sec: float) -> None:
        cur = self.current
        if cur is None:
            raise ValueError("재생 중인 곡이 없어요.")
        if cur.is_live:
            raise ValueError("라이브 방송은 탐색할 수 없어요.")
        if cur.duration:
            sec = min(sec, max(0.0, cur.duration - 1))
        self._start_gen += 1
        self._invalidate_next()
        await self.resolver.ensure_stream(cur)
        self.mixer.swap(self._make_stream(cur, sec), 0.12, align=False)
        self._ensure_playing()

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
        self.store.set_setting(self.guild.id, "autoplay", on)
        self._invalidate_next()

    def set_volume(self, vol: int) -> int:
        vol = max(0, min(200, int(vol)))
        self.mixer.volume = vol / 100
        self.store.set_setting(self.guild.id, "volume", vol)
        return vol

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
        self._invalidate_next()
        return n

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
        data = await self.loop.run_in_executor(None, bank.render, kit, idx)
        pads = [x for x in self.mixer.sfx if isinstance(x, BufferStream)]
        for old in pads[: max(0, len(pads) - 11)]:
            old.close()
        self.mixer.play_sfx(BufferStream(data))
        self._ensure_playing()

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

    async def _tick_loop(self) -> None:
        """재생 중엔 10초마다 진행바 갱신."""
        try:
            while True:
                await asyncio.sleep(10)
                if self.current is not None and self.panel_msg is not None and not self.is_paused:
                    await self.refresh_panel()
        except asyncio.CancelledError:
            pass


class PlayerManager:
    def __init__(self, bot: discord.Client, cfg: "Config", store: "Store", pads: PadBank | None = None) -> None:
        self.bot = bot
        self.cfg = cfg
        self.store = store
        self.resolver = Resolver(cfg)
        self.pads = pads or PadBank(cfg.ffmpeg, Path(cfg.sfx_dir) / "launchpad")
        self.players: dict[int, GuildPlayer] = {}

    def get(self, guild: discord.Guild) -> GuildPlayer:
        p = self.players.get(guild.id)
        if p is None:
            p = self.players[guild.id] = GuildPlayer(self, guild)
        return p

    def peek(self, guild_id: int) -> GuildPlayer | None:
        return self.players.get(guild_id)
