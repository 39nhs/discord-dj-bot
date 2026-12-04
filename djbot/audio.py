"""오디오 엔진.

PCMStream : FFmpeg 프로세스를 띄워 48kHz/스테레오/16bit PCM을 백그라운드에서 미리 버퍼링.
Mixer     : 디스코드로 나가는 단일 AudioSource. 여러 스트림을 실시간으로 섞는다.
            - 곡 사이 크로스페이드 / 갭리스 전환
            - 이펙트 변경 시 끊김 없이 같은 위치로 갈아끼우기 (위치 정렬 + 짧은 크로스페이드)
            - 효과음(SFX) 오버레이
            - 부드러운 볼륨 변화
            - 실시간 DJ 도구: 필터/아이솔레이터, 비트 루프·롤, 브레이크·스핀백·에코 아웃, 녹음 (deck.py)
"""
from __future__ import annotations

import collections
import logging
import math
import os
import queue
import subprocess
import threading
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
        self.start_pos = seek
        self.tempo = tempo
        self.frames_read = 0
        self.frames_produced = 0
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
        try:
            f = self._q.get_nowait()
        except queue.Empty:
            return None
        self.frames_read += 1
        return f

    def discard_frame(self) -> bool:
        return self.read_frame() is not None

    @property
    def buffered(self) -> int:
        return self._q.qsize()

    @property
    def finished(self) -> bool:
        return self._eof and self._q.empty()

    @property
    def failed(self) -> bool:
        return self._eof and self.frames_produced == 0

    @property
    def position(self) -> float:
        """원곡 기준 현재 위치(초)."""
        return self.start_pos + self.frames_read * FRAME_SEC * self.tempo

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
        # ---- DJ 도구 ----
        self.hist = deck.History(16.0)
        self.bus = deck.BusFX()
        self.looper = deck.Looper()
        self.tails: list[deck.Tail] = []
        self.gate = 0             # 전환 효과가 끝날 때까지 다음 곡 진입을 늦추는 프레임 수
        self.recorder: deck.Recorder | None = None
        self.cur_frames = 0       # 지금 곡이 나온 프레임 수 (분석용)

    # ================= 플레이어(이벤트 루프)에서 호출 =================
    def swap(self, stream: PCMStream, fade_sec: float = 0.0, align: bool = False) -> None:
        """새 스트림으로 교체. 새 스트림이 준비될 때까지 기존 소리를 유지하다가 크로스페이드."""
        with self.lock:
            if self.pending:
                self.pending.close()
            self.pending = stream
            self.pending_fade = _frames(fade_sec)
            self.pending_align = align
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

    def position(self) -> float:
        with self.lock:
            if self.pending and not self.pending_align:
                return self.pending.start_pos
            return self.current.position if self.current else 0.0

    def has_sound(self) -> bool:
        with self.lock:
            return bool(self.current or self.pending or self.outgoing or self.sfx or self.tails)

    # ---- DJ 도구 ----
    def loop_on(self, beats: float, bpm: float | None, slip: bool) -> None:
        with self.lock:
            if self.current is None:
                raise ValueError("재생 중인 곡이 없어요.")
            n = deck.beat_samples(beats, bpm)
            snap = self.looper.snap if self.looper.active else self.hist.last(self.hist.n * deck.FS)
            if len(snap) < deck.FS * 4:
                raise ValueError("조금 더 재생된 뒤에 루프를 걸 수 있어요.")
            self.looper.engage(snap, n, beats, slip)
            self._idle = 0

    def loop_off(self) -> None:
        with self.lock:
            self.looper.release()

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
            self.tails.clear()
            self.looper.cancel()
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
            self.emit("pending_failed", (p.track, p.error_text()))
            return
        c = self.current
        if c is None:
            if self.gate > 0 and not p.finished:
                return  # 전환 효과가 끝날 때까지 기다림
            self.pending = None
            self._promote(p, 0)
            return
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
        dur = getattr(c.track, "duration", None)
        if not dur:
            return
        remaining = (dur - c.position) / max(c.tempo, 0.01)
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
        if n and not n.failed:  # 갭리스 전환
            self.next = None
            self._promote(n, 0)
            s.close()
            self.emit("track_changed", n.track)
            return
        self._drop_next()
        failed = s.failed
        err = s.error_text() if failed else ""
        s.close()
        self.emit("ended", (s.track, failed, err))

    @staticmethod
    def _arr(frame: bytes) -> np.ndarray:
        return np.frombuffer(frame, dtype=np.int16).astype(np.float32)

    # ================= discord.AudioSource =================
    def is_opus(self) -> bool:
        return False

    def read(self) -> bytes:
        with self.lock:
            try:
                return self._read()
            except Exception:  # 오디오 스레드가 죽지 않도록
                log.exception("mixer error")
                return SILENCE

    def _read(self) -> bytes:
        self._handle_pending()
        self._auto_transition()

        if self.gate > 0:
            self.gate -= 1
        lp = self.looper
        out = np.zeros(FRAME_SAMPLES * 2, dtype=np.float32)
        busy = False

        c = self.current
        read_cur = not lp.active or lp.slip or lp.xf_in > 0
        if c is not None and read_cur:
            busy = True
            self.cur_frames += 1
            f = c.read_frame()
            if f is None and c.finished:
                self._current_finished()  # 다음 스트림으로 넘어갔다면 같은 틱에 바로 이어 읽기 (갭 0)
                c = self.current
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
            f = fd.stream.read_frame()
            if f is not None and not fd.done:
                out += self._arr(f) * fd.ramp()
            if fd.done or fd.stream.finished:
                fd.stream.close()
                self.outgoing.remove(fd)

        # ---- 루프 / 롤 ----
        if lp.active:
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
            self.hist.push(out)
        else:
            self.hist.push(out)

        # ---- 전환 효과 꼬리 ----
        for t in list(self.tails):
            busy = True
            tf = t.frame()
            if tf is None:
                self.tails.remove(t)
            else:
                out += tf

        # ---- 필터 / 아이솔레이터 (FFmpeg 재시작 없이 즉시) ----
        out = self.bus.process(out)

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

        if self.pending is not None:
            busy = True

        if not busy:
            self._idle += 1
            self.level = 0.0
            if self._idle == 2:
                self.bus.reset()
            if self._idle > self.IDLE_STOP_FRAMES:
                return b""  # 송출 중단 (다시 재생 시 플레이어가 vc.play)
            return SILENCE
        self._idle = 0

        np.clip(out, -32768, 32767, out=out)
        peak = float(np.max(np.abs(out))) / 32768.0
        self.level = max(peak, self.level * 0.85)
        pcm = out.astype(np.int16).tobytes()
        if self.recorder is not None:
            self.recorder.write(pcm)
        return pcm

    def cleanup(self) -> None:
        # discord.py가 송출 종료 시 호출. 믹서는 재사용하므로 스트림을 닫지 않는다.
        pass
