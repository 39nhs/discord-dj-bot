"""오디오 엔진.

PCMStream : FFmpeg 프로세스를 띄워 48kHz/스테레오/16bit PCM을 백그라운드에서 미리 버퍼링.
Mixer     : 디스코드로 나가는 단일 AudioSource. 여러 스트림을 실시간으로 섞는다.
            - 곡 사이 크로스페이드 / 갭리스 전환
            - 이펙트 변경 시 끊김 없이 같은 위치로 갈아끼우기 (위치 정렬 + 짧은 크로스페이드)
            - 효과음(SFX) 오버레이
            - 부드러운 볼륨 변화
            - 실시간 DJ 도구: 필터/아이솔레이터, 비트 루프·롤, 브레이크·스핀백·에코 아웃, 녹음 (deck.py)
            - DJ 테이블: 데크 A/B 두 채널, 크로스페이더, 채널 페이더, 피치(가변 속도)·넛지, 헤드폰 큐 출력
"""
from __future__ import annotations

import collections
import logging
import math
import os
import queue
import subprocess
import threading
import time
from typing import Any, Callable

import discord
import numpy as np

from . import deck

log = logging.getLogger(__name__)

SAMPLE_RATE = 48000
FRAME_SAMPLES = 960            # 20ms
FRAME_BYTES = FRAME_SAMPLES * 2 * 2
FRAME_SEC = 0.02
SILENCE = b"\x00" * FRAME_BYTES


class PCMStream:
    """FFmpeg → PCM 프레임 큐. read_frame()은 절대 블록하지 않는다."""

    def __init__(
        self,
        ffmpeg: str,
        source: str,
        *,
        af: str | None = None,
        seek: float = 0.0,
        headers: dict[str, str] | None = None,
        lavfi: bool = False,
        tempo: float = 1.0,
        track: Any = None,
        max_frames: int = 750,  # 15초 분량까지 미리 버퍼링
    ) -> None:
        self.track = track
        self.born = time.time()
        self.start_pos = seek
        self.tempo = tempo
        self.frames_read = 0
        self.frames_produced = 0
        # ---- 가변 속도 (턴테이블 피치 페이더처럼 속도와 음정이 같이 바뀜). 믹서가 매 프레임 정해 줌
        self.rate = 1.0
        self.in_samples = 0            # 지금까지 소비한 원본 샘플 수 (= 재생 위치)
        self._buf: np.ndarray | None = None
        self._frac = 0.0
        self._skip = 0                 # 다음 프레임에서 앞으로 건너뛸 샘플 수 (SYNC 위상 맞춤)
        self._q: queue.Queue[bytes] = queue.Queue(maxsize=max_frames)
        self._eof = False
        self._closed = False
        self._err: collections.deque[str] = collections.deque(maxlen=6)

        args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
        if lavfi:
            args += ["-f", "lavfi"]
        elif source.startswith(("http://", "https://")):
            args += ["-reconnect", "1", "-reconnect_streamed", "1",
                     "-reconnect_on_network_error", "1", "-reconnect_delay_max", "5"]
            if headers:
                args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
        if seek > 0:
            args += ["-ss", f"{seek:.3f}"]
        args += ["-i", source, "-vn", "-sn", "-dn"]
        if af:
            args += ["-af", af]
        args += ["-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "2", "pipe:1"]

        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=flags,
        )
        threading.Thread(target=self._reader, name="pcm-reader", daemon=True).start()
        threading.Thread(target=self._err_reader, name="pcm-stderr", daemon=True).start()

    # ---- 백그라운드 스레드 ----
    def _reader(self) -> None:
        out = self.proc.stdout
        try:
            while not self._closed:
                data = out.read(FRAME_BYTES)
                if not data:
                    break
                if len(data) < FRAME_BYTES:
                    data += b"\x00" * (FRAME_BYTES - len(data))
                while not self._closed:
                    try:
                        self._q.put(data, timeout=0.25)
                        self.frames_produced += 1
                        break
                    except queue.Full:
                        continue
        except Exception:  # 파이프 닫힘 등
            pass
        finally:
            self._eof = True

    def _err_reader(self) -> None:
        try:
            for line in self.proc.stderr:
                txt = line.decode(errors="ignore").strip()
                if txt:
                    self._err.append(txt)
        except Exception:
            pass

    # ---- 오디오 스레드에서 호출 ----
    def read_frame(self) -> bytes | None:
        r = self.rate
        if self._buf is None and self._skip == 0 and abs(r - 1.0) < 1e-6:
            try:
                f = self._q.get_nowait()
            except queue.Empty:
                return None
            self.frames_read += 1
            self.in_samples += FRAME_SAMPLES
            return f
        return self._read_var(min(2.0, max(0.5, r)))

    def _read_var(self, r: float) -> bytes | None:
        """속도 r로 재생 (선형 보간 리샘플). 건너뛰기가 있으면 한 프레임 동안 크로스페이드."""
        skip = self._skip
        need = int(self._frac + FRAME_SAMPLES * r + skip) + 2
        parts = [self._buf] if self._buf is not None else []
        have = 0 if self._buf is None else len(self._buf)
        while have < need:
            try:
                f = self._q.get_nowait()
            except queue.Empty:
                break
            self.frames_read += 1
            a = np.frombuffer(f, dtype=np.int16).astype(np.float32).reshape(-1, 2)
            parts.append(a)
            have += len(a)
        if not parts:
            return None
        buf = np.concatenate(parts) if len(parts) > 1 else parts[0]
        if have < need:
            if not self._eof:
                self._buf = buf
                return None  # 잠깐 버퍼 부족
            if have < 2:
                self._buf = None
                return None
            buf = np.concatenate([buf, np.zeros((need - have, 2), np.float32)])
        pos = self._frac + np.arange(FRAME_SAMPLES, dtype=np.float64) * r
        out = _lin(buf, pos)
        if skip:
            ramp = np.linspace(0.0, 1.0, FRAME_SAMPLES, dtype=np.float32)[:, None]
            out = out * (1 - ramp) + _lin(buf, pos + skip) * ramp
            self._skip = 0
        end = self._frac + FRAME_SAMPLES * r + skip
        used = int(end)
        self._frac = end - used
        self.in_samples += min(used, have)
        self._buf = buf[used:have] if used < have else None
        return out.reshape(-1).astype(np.int16).tobytes()

    def skip(self, samples: int) -> None:
        """앞으로 samples 만큼 건너뛰기 (다음 프레임에서 부드럽게)."""
        self._skip = max(0, int(samples))

    def discard_frame(self) -> bool:
        if self._buf is not None:
            return self.read_frame() is not None
        try:
            self._q.get_nowait()
        except queue.Empty:
            return False
        self.frames_read += 1
        self.in_samples += FRAME_SAMPLES
        return True

    @property
    def buffered(self) -> int:
        return self._q.qsize()

    @property
    def finished(self) -> bool:
        return self._eof and self._q.empty() and (self._buf is None or len(self._buf) < 2)

    @property
    def failed(self) -> bool:
        return self._eof and self.frames_produced == 0

    @property
    def position(self) -> float:
        """원곡 기준 현재 위치(초)."""
        return self.start_pos + self.in_samples / SAMPLE_RATE * self.tempo

    def error_text(self) -> str:
        return " / ".join(self._err) or "알 수 없는 오류"

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.proc.kill()
        except Exception:
            pass
        try:
            while True:
                self._q.get_nowait()
        except queue.Empty:
            pass


def _lin(buf: np.ndarray, pos: np.ndarray) -> np.ndarray:
    i0 = pos.astype(np.int64)
    t = (pos - i0).astype(np.float32)[:, None]
    return buf[i0] * (1 - t) + buf[i0 + 1] * t


class Channel:
    """믹서의 한쪽 (물리적 데크 A 또는 B): EQ·필터, 루프, 피치, 채널 페이더, 헤드폰 큐."""

    def __init__(self) -> None:
        self.hist = deck.History(16.0)
        self.bus = deck.BusFX()
        self.looper = deck.Looper()
        self.tails: list[deck.Tail] = []
        self.pitch = 1.0      # 피치 페이더 (0.84 ~ 1.16)
        self.bend = 0.0       # 넛지 (누르는 동안 잠깐 빠르게/느리게)
        self.fader = 1.0      # 채널 페이더
        self.cue = False      # 헤드폰으로 미리 듣기
        self.paused = False   # 이 데크만 멈춤
        self.gain = 1.0       # 마지막으로 적용한 게인 (부드럽게 바꾸기용)
        self.idle = 0

    @property
    def rate(self) -> float:
        return max(0.5, min(2.0, self.pitch * (1.0 + self.bend)))


class Fade:
    """동일 파워(equal-power) 페이드 곡선."""

    __slots__ = ("stream", "i", "n", "fade_in")

    def __init__(self, stream: PCMStream, frames: int, fade_in: bool) -> None:
        self.stream = stream
        self.i = 0
        self.n = max(1, frames)
        self.fade_in = fade_in

    def _g(self, t: float) -> float:
        t = min(1.0, max(0.0, t))
        return math.sin(t * math.pi / 2) if self.fade_in else math.cos(t * math.pi / 2)

    def ramp(self) -> np.ndarray:
        g0 = self._g(self.i / self.n)
        g1 = self._g((self.i + 1) / self.n)
        self.i += 1
        return np.repeat(np.linspace(g0, g1, FRAME_SAMPLES, endpoint=False, dtype=np.float32), 2)

    @property
    def done(self) -> bool:
        return self.i >= self.n


def _frames(sec: float) -> int:
    return max(0, int(round(sec / FRAME_SEC)))


EventCallback = Callable[[str, Any], None]


class Mixer(discord.AudioSource):
    """디스코드 음성으로 나가는 최종 믹서. read()는 오디오 스레드에서 20ms마다 호출된다."""

    PREPARE_LEAD = 25.0   # 곡 끝나기 이 시간(초) 전에 다음 곡 준비 요청
    IDLE_STOP_FRAMES = 100  # 2초간 아무 소리 없으면 송출 중단
    MASTER_GAIN = 0.5       # 전체 출력 -6dB: 볼륨 100 = 예전 50, 200 = 예전 100. 노래·패드·효과음 모두에 적용

    def __init__(self, emit: EventCallback, volume: float = 0.7) -> None:
        self.lock = threading.RLock()
        self.emit = emit
        self.current: PCMStream | None = None
        self.cur_fade: Fade | None = None
        self.outgoing: list[Fade] = []
        self.pending: PCMStream | None = None
        self.pending_fade = 0
        self.pending_align = False
        self.next: PCMStream | None = None
        self.sfx: list[PCMStream] = []
        self.volume = volume
        self.sfx_volume = 0.8
        self.crossfade = 0.0
        self._vol_now = volume
        self._prep_fired = False
        self._idle = 0
        self.level = 0.0  # 최근 출력 레벨 (0~1), 패널 VU 미터용
        self.beat = None          # 런치패드 비트 루퍼 (beat.BeatLooper)
        self.master_gain = self.MASTER_GAIN   # 출력 여유 (웹 믹서의 '출력 여유'로 조절, 기본 -6dB)
        self.keep_alive = 0       # 이 프레임 수만큼은 조용해도 송출을 끊지 않음 (패드가 바로 나오게)
        self.read_ms = 0.0        # 프레임 하나 만드는 평균 시간(ms), 진단용
        self.read_max = 0.0
        self.slow_reads = 0
        # ---- DJ 도구 ----
        self.gate = 0             # 전환 효과가 끝날 때까지 다음 곡 진입을 늦추는 프레임 수
        self.recorder: deck.Recorder | None = None
        self.cur_frames = 0       # 지금 곡이 나온 프레임 수 (분석용)
        # ---- DJ 테이블: 물리적 데크 A(0) / B(1). 대기열이 도는 쪽이 main, 반대쪽이 side 데크
        self.chs = [Channel(), Channel()]
        self.main = 0
        self.side: PCMStream | None = None
        self.side_fade: Fade | None = None
        self.side_out: list[Fade] = []
        self.side_pending: PCMStream | None = None
        self.side_pos = 0.0
        self.side_frames = 0
        self.xf = 0.0             # 크로스페이더 -1(A) ~ +1(B)
        self.xf_curve = "smooth"  # smooth | sharp
        self.hp_sink: Callable[[bytes], None] | None = None
        self.hp_mix = 0.0         # 헤드폰: 0 = 큐만, 1 = 마스터만

    # 지금 대기열이 도는 쪽(main) 채널의 상태 (기존 단일 데크 코드와 호환)
    @property
    def hist(self) -> deck.History:
        return self.chs[self.main].hist

    @property
    def bus(self) -> deck.BusFX:
        return self.chs[self.main].bus

    @property
    def looper(self) -> deck.Looper:
        return self.chs[self.main].looper

    @property
    def tails(self) -> list[deck.Tail]:
        return self.chs[self.main].tails

    # ================= 플레이어(이벤트 루프)에서 호출 =================
    def swap(self, stream: PCMStream, fade_sec: float = 0.0, align: bool = False, at: float | None = None) -> None:
        """새 스트림으로 교체. 새 스트림이 준비될 때까지 기존 소리를 유지하다가 크로스페이드.
        at 을 주면 지금 곡이 그 위치(초)에 닿는 순간 바꾼다 (구간 반복을 끊김 없이)."""
        with self.lock:
            if self.pending:
                self.pending.close()
            self.pending = stream
            self.pending_fade = _frames(fade_sec)
            self.pending_align = align
            self.pending_at = at
            self._drop_next()
            self._idle = 0

    def set_next(self, stream: PCMStream) -> None:
        with self.lock:
            if self.next:
                self.next.close()
            self.next = stream

    def clear_next(self) -> None:
        with self.lock:
            self._drop_next()

    def take_next(self, track) -> PCMStream | None:
        """미리 열어 둔 다음 곡 스트림을 꺼냄 (건너뛰기 → 다시 받을 필요 없이 바로 재생)."""
        with self.lock:
            n = self.next
            if n is None or n.track is not track or n.failed or (n.finished and n.frames_produced == 0):
                return None
            if n.frames_produced == 0:
                # 아직 소리가 한 번도 안 나온 스트림(열리는 중 · 유튜브가 거부했는데 아직 안 끝남)은 쓰지 않음
                # → 새로 열어서 시작 (그대로 쓰면 곡이 0초에서 멈춘 채 재생바가 안 움직일 수 있음)
                return None
            self.next = None
            self._prep_fired = False
            return n

    def stop(self, fade_sec: float = 0.4) -> None:
        with self.lock:
            if self.pending:
                self.pending.close()
                self.pending = None
            self._drop_next()
            if self.current:
                if fade_sec > 0:
                    self.outgoing.append(Fade(self.current, _frames(fade_sec), False))
                else:
                    self.current.close()
            self.current = None
            self.cur_fade = None

    def play_sfx(self, stream: PCMStream) -> None:
        with self.lock:
            self.sfx.append(stream)
            self._idle = 0

    def keep_awake(self, sec: float) -> None:
        """조용해도 sec초 동안은 송출을 이어 간다. 송출이 끊겼다 다시 시작되면 디스코드에서 첫 소리가 늦게/잘려 들림."""
        self.keep_alive = max(self.keep_alive, int(sec / FRAME_SEC))

    def position(self) -> float:
        with self.lock:
            if self.pending and not self.pending_align:
                return self.pending.start_pos
            return self.current.position if self.current else 0.0

    def has_sound(self) -> bool:
        with self.lock:
            return bool(self.current or self.pending or self.outgoing or self.sfx or self.side
                        or any(ch.tails for ch in self.chs))

    # ---- DJ 도구 ----
    def stream_of(self, side: int) -> PCMStream | None:
        return self.current if side == self.main else self.side

    def loop_on(self, beats: float, bpm: float | None, slip: bool, side: int | None = None) -> None:
        with self.lock:
            side = self.main if side is None else side
            ch = self.chs[side]
            if self.stream_of(side) is None:
                raise ValueError("재생 중인 곡이 없어요.")
            n = deck.beat_samples(beats, bpm)
            snap = ch.looper.snap if ch.looper.active else ch.hist.last(ch.hist.n * deck.FS)
            if len(snap) < deck.FS * 4:
                raise ValueError("조금 더 재생된 뒤에 루프를 걸 수 있어요.")
            ch.looper.engage(snap, n, beats, slip)
            self._idle = 0

    def loop_off(self, side: int | None = None) -> None:
        with self.lock:
            self.chs[self.main if side is None else side].looper.release()

    # ---- DJ 테이블: side 데크 ----
    def load_side(self, stream: PCMStream, paused: bool = True) -> None:
        with self.lock:
            if self.side_pending:
                self.side_pending.close()
                self.side_pending = None
            if self.side is not None:
                self.side_out.append(Fade(self.side, 5, False))
            ch = self.chs[1 - self.main]
            ch.looper.cancel()
            ch.paused = paused
            self.side = stream
            self.side_fade = None
            self.side_pos = stream.start_pos
            self.side_frames = 0
            self._idle = 0

    def side_seek(self, stream: PCMStream) -> None:
        with self.lock:
            if self.side_pending:
                self.side_pending.close()
            self.chs[1 - self.main].looper.cancel()
            self.side_pending = stream
            self._idle = 0

    def eject_side(self) -> None:
        with self.lock:
            for s in [self.side, self.side_pending, *(f.stream for f in self.side_out)]:
                if s:
                    s.close()
            self.side = self.side_pending = self.side_fade = None
            self.side_out.clear()
            self.side_pos = 0.0
            self.chs[1 - self.main].looper.cancel()

    def side_position(self) -> float:
        with self.lock:
            if self.side_pending:
                return self.side_pending.start_pos
            return self.side.position if self.side else self.side_pos

    def side_playing(self) -> bool:
        return self.side is not None and not self.chs[1 - self.main].paused

    def swap_roles(self) -> None:
        """side 데크가 대기열을 이어받음 (소리는 그대로, 역할만 바꿈)."""
        with self.lock:
            if self.pending:
                self.pending.close()
                self.pending = None
            if self.side_pending:
                self.side_pending.close()
                self.side_pending = None
            self._drop_next()
            self.current, self.side = self.side, self.current
            self.cur_fade, self.side_fade = self.side_fade, self.cur_fade
            self.outgoing, self.side_out = self.side_out, self.outgoing
            self.side_pos = self.side.position if self.side else 0.0
            self.cur_frames, self.side_frames = self.side_frames, self.cur_frames
            self.main = 1 - self.main
            self.gate = 0

    def phase_skip(self, side: int, samples: int) -> None:
        with self.lock:
            s = self.stream_of(side)
            if s is not None:
                s.skip(samples)

    def xf_gain(self, side: int) -> float:
        away = max(0.0, self.xf if side == 0 else -self.xf)   # 반대쪽으로 민 정도 0~1
        if self.xf_curve == "sharp":
            return 1.0 if away < 0.9 else max(0.0, (1.0 - away) / 0.1)
        return math.cos(away * math.pi / 2)

    def transition(self, kind: str, bpm: float | None) -> None:
        """지금 곡을 전환 효과로 끝낸다 (이어서 플레이어가 다음 곡을 시작)."""
        with self.lock:
            self.looper.cancel()
            c = self.current
            fwd = []
            if c is not None:
                for _ in range(150):
                    f = c.read_frame()
                    if f is None:
                        break
                    fwd.append(self._arr(f))
            fwd_a = np.concatenate(fwd).reshape(-1, 2) if fwd else np.zeros((0, 2), np.float32)
            beat = deck.beat_samples(1, bpm)
            if kind == "brake":
                data, gate = deck.render_brake(fwd_a), None
            elif kind == "spinback":
                data, gate = deck.render_spinback(self.hist.last(deck.SR * 3)), None
            elif kind == "echo":
                data, gate = deck.render_echo(fwd_a, beat), beat // deck.FS
            else:
                raise ValueError("그런 전환 효과는 없어요.")
            t = deck.Tail(data)
            self.tails.append(t)
            self.gate = gate if gate is not None else max(0, t.remaining_frames - 5)
            if self.pending:
                self.pending.close()
                self.pending = None
            self._drop_next()
            if c is not None:
                c.close()
            self.current = None
            self.cur_fade = None
            self._idle = 0

    def start_recording(self, ffmpeg: str, path) -> None:
        with self.lock:
            if self.recorder is not None:
                raise ValueError("이미 녹음 중이에요.")
            self.recorder = deck.Recorder(ffmpeg, path)

    def stop_recording(self):
        with self.lock:
            r, self.recorder = self.recorder, None
        if r is not None:
            r.stop()
        return r

    def close_all(self) -> None:
        with self.lock:
            for s in [self.current, self.pending, self.next, *self.sfx, *(f.stream for f in self.outgoing)]:
                if s:
                    s.close()
            self.current = self.pending = self.next = None
            self.cur_fade = None
            self.outgoing.clear()
            self.sfx.clear()
            self.eject_side()
            for ch in self.chs:
                ch.tails.clear()
                ch.looper.cancel()
                ch.paused = False
            self.gate = 0

    # ================= 내부 =================
    def _drop_next(self) -> None:
        if self.next:
            self.next.close()
            self.next = None
        self._prep_fired = False

    def _promote(self, stream: PCMStream, fade_frames: int) -> None:
        if self.current is not None and self.current is not stream:
            if fade_frames > 0:
                self.outgoing.append(Fade(self.current, fade_frames, False))
            else:
                self.current.close()
        self.current = stream
        self.cur_fade = Fade(stream, fade_frames, True) if fade_frames > 0 else None
        self._prep_fired = False
        self.cur_frames = 0

    def _handle_pending(self) -> None:
        p = self.pending
        if p is None:
            return
        if p.failed:
            self.pending = None
            p.close()
            self.emit("pending_failed", (p.track, p.error_text(), p.position))
            return
        c = self.current
        if c is None:
            if self.gate > 0 and not p.finished:
                return  # 전환 효과가 끝날 때까지 기다림
            self.pending = None
            self._promote(p, 0)
            return
        if getattr(self, "pending_at", None) is not None and c.position < self.pending_at and not c.finished:
            return   # 예약된 위치까지는 지금 소리 그대로
        if self.pending_align:
            # 새 스트림을 기존 스트림 위치까지 빨리감기 (FFmpeg가 실시간보다 빨리 만들어줌)
            target = c.position
            while p.position + FRAME_SEC * p.tempo * 0.5 < target and p.discard_frame():
                pass
            if p.position + FRAME_SEC * p.tempo < target and not p.finished:
                return
        if p.buffered < 5 and not p.finished:
            return
        self.pending = None
        self._promote(p, self.pending_fade)

    def _auto_transition(self) -> None:
        c = self.current
        if c is None or self.pending is not None or c.track is None or (self.looper.active and not self.looper.slip):
            return
        if self.side_playing() or self.chs[self.main].paused:
            return  # 두 데크로 직접 믹스하는 중엔 자동 전환 안 함
        dur = getattr(c.track, "trim_end", None) or getattr(c.track, "duration", None)
        if not dur:
            return
        remaining = (dur - c.position) / max(c.tempo * self.chs[self.main].rate, 0.01)
        if getattr(c.track, "trim_end", None) and remaining <= 0 and self.crossfade <= 0:
            self._current_finished()   # 곡 뒤쪽 무음은 건너뛰고 바로 다음 곡
            return
        if not self._prep_fired and remaining <= self.crossfade + self.PREPARE_LEAD:
            self._prep_fired = True
            self.emit("prepare_next", c.track)
        n = self.next
        if n and self.crossfade > 0 and remaining <= self.crossfade and n.buffered >= 3:
            self.next = None
            self._promote(n, _frames(min(self.crossfade, max(remaining, 0.5))))
            self.emit("track_changed", n.track)

    def _current_finished(self) -> None:
        s = self.current
        self.current = None
        self.cur_fade = None
        if self.pending:  # 교체 대기 중이던 스트림으로 즉시
            p, self.pending = self.pending, None
            self._promote(p, 0)
            s.close()
            return
        n = self.next
        if n and not n.failed and not self.side_playing():  # 갭리스 전환
            self.next = None
            self._promote(n, 0)
            s.close()
            self.emit("track_changed", n.track)
            return
        self._drop_next()
        failed = s.failed
        err = s.error_text() if failed else " / ".join(s._err)
        pos = s.position
        s.close()
        self.emit("ended", (s.track, failed, err, pos))

    @staticmethod
    def _arr(frame: bytes) -> np.ndarray:
        return np.frombuffer(frame, dtype=np.int16).astype(np.float32)

    # ================= discord.AudioSource =================
    def is_opus(self) -> bool:
        return False

    def read(self) -> bytes:
        t0 = time.perf_counter()
        with self.lock:
            try:
                out = self._read()
            except Exception:  # 오디오 스레드가 죽지 않도록
                log.exception("mixer error")
                out = SILENCE
        # 한 프레임(20ms) 만드는 데 걸린 시간 — 20ms를 넘으면 소리가 끊긴다
        ms = (time.perf_counter() - t0) * 1000
        self.read_ms += (ms - self.read_ms) * 0.02
        if ms > self.read_max:
            self.read_max = ms
        if ms > 20:
            self.slow_reads += 1
        return out

    def _handle_side_pending(self) -> None:
        p = self.side_pending
        if p is None:
            return
        if p.failed:
            self.side_pending = None
            p.close()
            self.emit("side_failed", (p.track, p.error_text()))
            return
        if p.buffered < 5 and not p.finished:
            return
        self.side_pending = None
        old = self.side
        if old is not None:
            self.side_out.append(Fade(old, 5, False))
        self.side = p
        self.side_fade = Fade(p, 5, True) if old is not None else None

    def _read(self) -> bytes:
        self._handle_pending()
        self._handle_side_pending()
        self._auto_transition()

        if self.gate > 0:
            self.gate -= 1
        mi = self.main
        main_sig, busy = self._main_chain(self.chs[mi])
        side_sig, side_busy = self._side_chain(self.chs[1 - mi])
        busy = busy or side_busy

        # ---- 채널 페이더 × 크로스페이더 → 마스터, 큐 켠 채널 → 헤드폰
        out = np.zeros(FRAME_SAMPLES * 2, dtype=np.float32)
        cue = None
        for i, sig in ((mi, main_sig), (1 - mi, side_sig)):
            ch = self.chs[i]
            target = ch.fader * self.xf_gain(i)
            if sig is None:
                ch.gain = target
                continue
            if abs(target - ch.gain) > 1e-4:
                out += sig * np.repeat(np.linspace(ch.gain, target, FRAME_SAMPLES, endpoint=False, dtype=np.float32), 2)
            elif target > 0:
                out += sig * target
            ch.gain = target
            if ch.cue:
                cue = sig if cue is None else cue + sig

        vol_now, vol_target = self._vol_now, self.volume
        if abs(vol_target - vol_now) > 1e-4:
            out *= np.repeat(np.linspace(vol_now, vol_target, FRAME_SAMPLES, endpoint=False, dtype=np.float32), 2)
            self._vol_now = vol_target
        else:
            out *= vol_target

        for s in list(self.sfx):
            busy = True
            f = s.read_frame()
            if f is not None:
                out += self._arr(f) * self.sfx_volume
            elif s.finished:
                s.close()
                self.sfx.remove(s)

        bl = self.beat
        if bl is not None and bl.active:
            c = self.current
            if c is not None:   # 비트 루프도 노래와 같은 속도로 (나이트코어 · 속도 설정 · 피치 페이더)
                bl.set_speed(c.tempo * self.chs[self.main].rate)
            f = bl.frame()
            if f is not None:
                out += f * self.sfx_volume
                busy = True

        if self.pending is not None or self.side_pending is not None:
            busy = True

        if not busy:
            self._idle += 1
            self.level = 0.0
            if self._idle == 2:
                for ch in self.chs:
                    ch.bus.reset()
            if self.keep_alive > 0:
                self.keep_alive -= 1
                return SILENCE
            if self._idle > self.IDLE_STOP_FRAMES:
                return b""  # 송출 중단 (다시 재생 시 플레이어가 vc.play)
            return SILENCE
        self._idle = 0

        out *= self.master_gain
        np.clip(out, -32768, 32767, out=out)
        peak = float(np.max(np.abs(out))) / 32768.0
        self.level = max(peak, self.level * 0.85)
        pcm = out.astype(np.int16).tobytes()
        if self.recorder is not None:
            self.recorder.write(pcm)
        sink = self.hp_sink
        if sink is not None:
            h = out if cue is None else cue * (1.0 - self.hp_mix) + out * self.hp_mix
            h = np.clip(h, -32768, 32767).reshape(-1, 2, 2).mean(axis=1)   # 48k → 24k (데이터 절반)
            try:
                sink(h.astype(np.int16).tobytes())
            except Exception:
                pass
        return pcm

    def _loop_and_tails(self, ch: Channel, out: np.ndarray, busy: bool) -> tuple[np.ndarray, bool]:
        lp = ch.looper
        if lp.active:
            if not ch.paused:
                busy = True
                lf = lp.frame()
                if lp.xf_in > 0:
                    lp.xf_in -= 1
                    out = out * deck.FADE_OUT + lf * deck.FADE_IN
                else:
                    out = lf
        elif lp.release_frame is not None:
            out = out * deck.FADE_IN + lp.release_frame * deck.FADE_OUT
            lp.release_frame = None
            ch.hist.push(out)
        elif not ch.paused:
            ch.hist.push(out)
        for t in list(ch.tails):
            busy = True
            tf = t.frame()
            if tf is None:
                ch.tails.remove(t)
            else:
                out = out + tf
        return out, busy

    def _main_chain(self, ch: Channel) -> tuple[np.ndarray, bool]:
        lp = ch.looper
        out = np.zeros(FRAME_SAMPLES * 2, dtype=np.float32)
        busy = False
        rate = ch.rate
        c = self.current
        read_cur = not ch.paused and (not lp.active or lp.slip or lp.xf_in > 0)
        if c is not None and read_cur:
            busy = True
            self.cur_frames += 1
            c.rate = rate
            f = c.read_frame()
            if f is None and c.finished:
                self._current_finished()  # 다음 스트림으로 넘어갔다면 같은 틱에 바로 이어 읽기 (갭 0)
                c = self.current
                if c is not None:
                    c.rate = rate
                f = c.read_frame() if c is not None else None
            if f is not None:
                a = self._arr(f)
                if self.cur_fade is not None:
                    a *= self.cur_fade.ramp()
                    if self.cur_fade.done:
                        self.cur_fade = None
                out += a

        for fd in list(self.outgoing):
            busy = True
            fd.stream.rate = rate
            f = fd.stream.read_frame()
            if f is not None and not fd.done:
                out += self._arr(f) * fd.ramp()
            if fd.done or fd.stream.finished:
                fd.stream.close()
                self.outgoing.remove(fd)

        out, busy = self._loop_and_tails(ch, out, busy)
        # ---- 필터 / 아이솔레이터 (FFmpeg 재시작 없이 즉시) ----
        return ch.bus.process(out), busy

    def _side_chain(self, ch: Channel) -> tuple[np.ndarray | None, bool]:
        lp = ch.looper
        s = self.side
        if s is None and not self.side_out and not ch.tails and not lp.active:
            ch.idle += 1
            if ch.idle == 2:
                ch.bus.reset()
                ch.hist.clear()
            return None, False
        ch.idle = 0
        out = np.zeros(FRAME_SAMPLES * 2, dtype=np.float32)
        busy = False
        rate = ch.rate
        if s is not None and not ch.paused and (not lp.active or lp.slip or lp.xf_in > 0):
            busy = True
            s.rate = rate
            f = s.read_frame()
            if f is None and s.finished:
                self.side_pos = s.position
                self.side = None
                self.side_fade = None
                s.close()
                self.emit("side_ended", s.track)
            elif f is not None:
                self.side_frames += 1
                a = self._arr(f)
                if self.side_fade is not None:
                    a *= self.side_fade.ramp()
                    if self.side_fade.done:
                        self.side_fade = None
                out += a
        for fd in list(self.side_out):
            busy = True
            fd.stream.rate = rate
            f = fd.stream.read_frame()
            if f is not None and not fd.done:
                out += self._arr(f) * fd.ramp()
            if fd.done or fd.stream.finished:
                fd.stream.close()
                self.side_out.remove(fd)
        out, busy = self._loop_and_tails(ch, out, busy)
        return ch.bus.process(out), busy

    def cleanup(self) -> None:
        # discord.py가 송출 종료 시 호출. 믹서는 재사용하므로 스트림을 닫지 않는다.
        pass
