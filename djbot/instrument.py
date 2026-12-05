"""가상악기: 웹 건반 / MIDI 키보드로 치는 실시간 신스.

음 하나(Voice)는 오디오 스레드가 20ms마다 그 자리에서 합성한다 (미리 만든 소리가 아니라서
누르고 있는 동안 계속 이어지고, 떼는 순간 릴리즈로 자연스럽게 사라짐).
모든 소리는 사인파 합으로 만들어서 높은 음에서도 지글거리는 소리(에일리어싱)가 없다.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Callable

import numpy as np

from .audio import FRAME_SAMPLES, SAMPLE_RATE

SR = SAMPLE_RATE
TWO_PI = 2 * np.pi
MAX_VOICES = 16
NYQ = SR * 0.45


def midi_hz(n: float) -> float:
    return 440.0 * 2 ** ((n - 69) / 12)


def _partials(t: np.ndarray, f: float, amps: list[float] | np.ndarray, mult=None, decays=None,
              phase_mod: np.ndarray | None = None) -> np.ndarray:
    """배음 합. mult[k] = 주파수 배수, decays[k] = 감쇠 속도."""
    out = np.zeros_like(t)
    for k, a in enumerate(amps):
        m = (k + 1) if mult is None else mult[k]
        fk = f * m
        if fk >= NYQ or a == 0:
            continue
        ph = TWO_PI * fk * t
        if phase_mod is not None:
            ph = ph + phase_mod * m
        s = np.sin(ph) * a
        if decays is not None:
            s *= np.exp(-decays[k] * t)
        out += s
    return out


WT_LEN = 2048
_WT: dict[tuple, np.ndarray] = {}
_NSTEPS = (1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 40)


def _table(tilt: float, n: int, odd: bool) -> np.ndarray:
    """한 주기짜리 파형표 (배음 n개까지만 → 고음에서도 깨끗). 끝에 첫 값을 붙여 보간용."""
    key = (round(tilt, 3), n, odd)
    tb = _WT.get(key)
    if tb is None:
        x = np.arange(WT_LEN) / WT_LEN
        tb = np.zeros(WT_LEN)
        for k in range(1, n + 1):
            if odd and k % 2 == 0:
                continue
            tb += np.sin(TWO_PI * k * x) / k ** tilt
        tb = np.append(tb, tb[0]).astype(np.float64)
        _WT[key] = tb
    return tb


def _wt(t: np.ndarray, f: float, tilt: float, nmax: int, odd: bool = False, phase_mod=None) -> np.ndarray:
    lim = max(1, int(NYQ / (f * 1.08)))
    n = max(s for s in _NSTEPS if s <= min(nmax, lim)) if min(nmax, lim) >= 1 else 1
    tb = _table(tilt, n, odd)
    ph = f * t
    if phase_mod is not None:
        ph = ph + phase_mod / TWO_PI
    ph = (ph % 1.0) * WT_LEN
    i0 = ph.astype(np.int64)
    fr = ph - i0
    return tb[i0] * (1 - fr) + tb[i0 + 1] * fr


def _saw(t: np.ndarray, f: float, tilt: float = 1.0, n: int = 24, phase_mod=None) -> np.ndarray:
    """대역 제한 톱니파. tilt 가 클수록 고음이 줄어 부드러움 (필터 대신)."""
    return _wt(t, f, tilt, n, False, phase_mod) * 0.55


def _square(t: np.ndarray, f: float, n: int = 15) -> np.ndarray:
    return _wt(t, f, 1.0, n, True) * 0.7


def _vib(t: np.ndarray, f: float, rate=5.5, depth=0.004, delay=0.25) -> np.ndarray:
    """비브라토 → 위상 변조 (delay 초 뒤부터 서서히)."""
    ramp = np.clip((t - delay) / 0.4, 0, 1)
    return ramp * depth * f / rate * np.sin(TWO_PI * rate * t)


# ---------------------------------------------------------------- 악기 소리 (t = 음 시작부터 초, f = Hz)
def piano(t, f):
    k = np.arange(1, 11)
    B = 0.00035
    mult = k * np.sqrt(1 + B * k * k)
    amps = (1.0 / k ** 1.1) * np.where(k == 1, 1.0, 0.8)
    loud = (f / 261.6) ** 0.35
    decays = (0.55 + 0.45 * k) * loud
    s = _partials(t, f, amps.tolist(), mult.tolist(), decays.tolist())
    hammer = np.sin(TWO_PI * f * 7.1 * t) * np.exp(-60 * t) * 0.15
    return (s + hammer) * 0.5


def epiano(t, f):
    idx = 1.4 * np.exp(-3.5 * t) + 0.25
    mod = idx * np.sin(TWO_PI * f * t)
    s = np.sin(TWO_PI * f * t + mod) * np.exp(-1.1 * t)
    tine = np.sin(TWO_PI * f * 14 * t) * np.exp(-30 * t) * 0.08 if f * 14 < NYQ else 0
    trem = 1 + 0.12 * np.sin(TWO_PI * 4.5 * t)
    return (s + tine) * trem * 0.6


def organ(t, f):
    leslie = 0.002 * f / 6 * np.sin(TWO_PI * 6.2 * t)
    amps = [0.8, 1.0, 0.6, 0.5, 0.0, 0.3, 0.0, 0.25]          # 드로바 16' 8' 5⅓' 4' … 2'
    mult = [0.5, 1, 1.5, 2, 2.5, 3, 3.5, 4]
    return _partials(t, f, amps, mult, phase_mod=leslie) * 0.33


def lead(t, f):
    vm = _vib(t, f, 5.5, 0.006, 0.3)
    s = _saw(t, f * 0.997, 1.0, 22, vm) + _saw(t, f * 1.003, 1.0, 22, vm)
    return s * 0.42


def synth_pad(t, f):
    vm = _vib(t, f, 0.3, 0.004, 0.0)
    s = _saw(t, f * 0.993, 1.7, 16, vm) + _saw(t, f, 1.7, 16) + _saw(t, f * 1.007, 1.7, 16, -vm)
    return s * 0.36


def strings(t, f):
    vm = _vib(t, f, 5.2, 0.005, 0.2)
    s = _saw(t, f * 0.996, 1.35, 20, vm) + _saw(t, f * 1.004, 1.35, 20, vm)
    return s * 0.4


def bass(t, f):
    s = np.sin(TWO_PI * f * t) + 0.35 * np.sin(TWO_PI * 2 * f * t) * np.exp(-3 * t) + 0.15 * np.sin(TWO_PI * 3 * f * t) * np.exp(-6 * t)
    return s * 0.65


def bass808(t, f):
    drop = f * 0.25 * (1 - np.exp(-28 * t)) / 28
    s = np.sin(TWO_PI * (f * t + drop))
    return np.tanh(s * 1.8) * 0.75


def pluck(t, f):
    k = np.arange(1, 16)
    decays = (2.5 + 1.6 * k) * (f / 261.6) ** 0.3
    return _partials(t, f, (1.0 / k).tolist(), decays=decays.tolist()) * 0.55


def bell(t, f):
    mod = 2.2 * np.exp(-2.2 * t) * np.sin(TWO_PI * f * 3.5 * t)
    return np.sin(TWO_PI * f * t + mod) * np.exp(-1.3 * t) * 0.55


def marimba(t, f):
    s = np.sin(TWO_PI * f * t) * np.exp(-4.5 * t) + 0.25 * np.sin(TWO_PI * f * 4 * t) * np.exp(-14 * t)
    return s * 0.7


def chip(t, f):
    return _square(t, f, 13) * 0.4


def brass(t, f):
    vm = _vib(t, f, 5, 0.004, 0.35)
    bright = float(np.clip(t[0] / 0.08, 0, 1))   # 처음 80ms 동안 밝아짐 (프레임 단위로 충분)
    return _wt(t, f, 2.2 - 1.0 * bright, 16, False, vm) * 0.5


@dataclass(frozen=True)
class Inst:
    key: str
    label: str
    emoji: str
    hue: int
    fn: Callable
    attack: float = 0.004
    release: float = 0.25
    sustain: bool = True      # False = 피아노처럼 누르고 있어도 저절로 사라짐 (fn 안에 감쇠가 있음)
    max_sec: float = 30.0
    gain: float = 1.0


# 이름 옆 괄호 = 실제 녹음 샘플 (sfx/instruments/ 에 샘플이 있으면 그걸로, 없으면 아래 합성음으로)
INSTRUMENTS: dict[str, Inst] = {i.key: i for i in [
    Inst("piano", "그랜드 피아노", "🎹", 210, piano, release=0.35, sustain=False, max_sec=8),
    Inst("epiano", "일렉 피아노 (우를리처)", "🎵", 30, epiano, release=0.4, sustain=False, max_sec=7),
    Inst("cp80", "일렉 그랜드 (CP80)", "🎼", 260, piano, release=0.35, sustain=False, max_sec=8),
    Inst("organ", "오르간", "⛪", 45, organ, attack=0.01, release=0.08),
    Inst("lead", "신스 리드", "⚡", 290, lead, attack=0.006, release=0.18),
    Inst("pad", "신스 패드", "🌌", 250, synth_pad, attack=0.45, release=1.2, gain=1.1),
    Inst("strings", "스트링 (바이올린 · 첼로)", "🎻", 15, strings, attack=0.18, release=0.6),
    Inst("brass", "브라스 (트럼펫 · 호른)", "🎺", 50, brass, attack=0.03, release=0.15),
    Inst("bass", "일렉 베이스", "🎸", 180, bass, attack=0.005, release=0.1),
    Inst("808", "808 베이스", "💣", 0, bass808, attack=0.003, release=0.25, sustain=False, max_sec=4),
    Inst("pluck", "하프", "🪕", 140, pluck, release=0.2, sustain=False, max_sec=3),
    Inst("bell", "글로켄슈필", "🔔", 190, bell, release=0.8, sustain=False, max_sec=5),
    Inst("marimba", "마림바", "🪵", 25, marimba, release=0.15, sustain=False, max_sec=2),
    Inst("chip", "8비트", "👾", 120, chip, attack=0.002, release=0.05, gain=2.6),
]}


# 실제 녹음 샘플 악기 (봇이 켜질 때 web.BotRunner 가 채움). 없으면 합성음
BANK = None


def _make_voice(key: str, note: int, vel: int, gain: float) -> "Voice | None":
    """샘플이 있으면 샘플 음, 없으면 합성음."""
    sb = BANK.get(key) if BANK is not None else None
    if sb is not None:
        v = sb.voice(note, vel, gain)
        if v is not None:
            v.vel = vel
            v.inst_key = key
            return v
    ins = INSTRUMENTS.get(key)
    if ins is None:
        return None
    v = Voice(ins, note, vel, gain)
    v.vel = vel
    v.inst_key = key
    return v


def catalog() -> list[dict]:
    return [{"key": i.key, "label": i.label, "emoji": i.emoji, "hue": i.hue} for i in INSTRUMENTS.values()]


class Voice:
    """믹서 sfx 목록에 들어가는 한 음. read_frame() 은 오디오 스레드에서 불림."""

    def __init__(self, inst: Inst, note: int, vel: int, gain: float = 1.0) -> None:
        self.inst = inst
        self.note = note
        self.f = midi_hz(note)
        v = max(1, min(127, vel)) / 127
        self.amp = (0.25 + 0.75 * v ** 1.4) * inst.gain * gain * 0.42 * 32767
        self.n = 0
        self.rel_at: int | None = None     # 뗀 시점 (샘플)
        self.rel_level = 1.0
        self.track = None
        self._done = False
        self._max = int(inst.max_sec * SR)

    def release(self, fast: bool = False) -> None:
        if self.rel_at is None:
            self.rel_at = self.n
            self._fast = fast

    def read_frame(self) -> bytes | None:
        if self._done:
            return None
        i = self.inst
        idx = np.arange(self.n, self.n + FRAME_SAMPLES)
        t = idx / SR
        s = i.fn(t, self.f)
        env = np.minimum(1.0, t / i.attack) if i.attack > 0 else np.ones_like(t)
        if self.rel_at is not None:
            rel = 0.03 if getattr(self, "_fast", False) else i.release
            dt = (idx - self.rel_at) / SR
            env = env * np.exp(-np.maximum(dt, 0) * (6.9 / rel))      # rel 초 뒤 -60dB
            if dt[-1] > rel:
                self._done = True
        if self.n + FRAME_SAMPLES >= self._max:
            env = env * np.clip((self._max - idx) / (SR * 0.3), 0, 1)
            if self.n + FRAME_SAMPLES >= self._max:
                self._done = True
        self.n += FRAME_SAMPLES
        mono = np.clip(s * env * self.amp, -32767, 32767).astype(np.int16)
        return np.repeat(mono, 2).tobytes()

    @property
    def finished(self) -> bool:
        return self._done

    def close(self) -> None:
        self._done = True


class Keyboard:
    """서버 하나의 건반 상태: 누르고 있는 음, 서스테인 페달."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.inst = "piano"
        self.gain = 1.0
        self.held: dict[int, Voice] = {}
        self.sustained: list[Voice] = []
        self.pedal = False
        self.voices: list[Voice] = []
        self.last = 0.0

    def note_on(self, note: int, vel: int, inst: str | None = None) -> Voice | None:
        key = inst or self.inst
        if key not in INSTRUMENTS or not 0 <= note <= 127:
            return None
        with self.lock:
            old = self.held.pop(note, None)
            if old:
                old.release(fast=True)
            self.voices = [v for v in self.voices if not v.finished]
            while len(self.voices) >= MAX_VOICES:      # 오래된 음부터 빨리 정리
                self.voices.pop(0).release(fast=True)
            v = _make_voice(key, note, vel, self.gain)
            if v is None:
                return None
            self.held[note] = v
            self.voices.append(v)
            return v

    def note_off(self, note: int):
        """건반을 뗌. 샘플 악기에 '뗄 때 소리'(피아노 댐퍼 등)가 있으면 그 음을 돌려줌 (믹서에 넣어 틀기)."""
        with self.lock:
            v = self.held.pop(note, None)
            if v is None:
                return None
            if self.pedal:
                self.sustained.append(v)
                return None
            v.release()
            sb = BANK.get(getattr(v, "inst_key", "")) if BANK is not None else None
            if sb is not None:
                rv = sb.voice(note, getattr(v, "vel", 100), self.gain, "release", held=v.n / SR)
                if rv is not None:
                    self.voices.append(rv)
                    return rv
            return None

    def set_pedal(self, down: bool) -> None:
        with self.lock:
            self.pedal = down
            if not down:
                for v in self.sustained:
                    v.release()
                self.sustained.clear()

    def all_off(self) -> None:
        with self.lock:
            for v in self.voices:
                v.release(fast=True)
            self.held.clear()
            self.sustained.clear()
            self.voices.clear()
            self.pedal = False

    def render_chord(self, inst: str, notes: list[int], dur: float, vel: int = 100) -> bytes:
        """패드용: 화음을 dur 초 동안 누른 소리를 PCM으로 (런치패드 코드 패드에 씀)."""
        ins = INSTRUMENTS[inst]
        vs = [v for v in (_make_voice(inst, n, vel, 1.0 / max(1.0, len(notes) ** 0.6)) for n in notes) if v is not None]
        hold = int(dur * SR / FRAME_SAMPLES)
        out: list[np.ndarray] = []
        for i in range(hold + int((ins.release + 0.1) * SR / FRAME_SAMPLES) + 1):
            if i == hold:
                for v in vs:
                    v.release()
            acc = np.zeros(FRAME_SAMPLES * 2, np.float32)
            alive = False
            for v in vs:
                f = v.read_frame()
                if f is not None:
                    acc += np.frombuffer(f, np.int16)
                    alive = True
            if not alive:
                break
            out.append(acc)
        a = np.concatenate(out) if out else np.zeros(FRAME_SAMPLES * 2, np.float32)
        return np.clip(a, -32768, 32767).astype(np.int16).tobytes()
