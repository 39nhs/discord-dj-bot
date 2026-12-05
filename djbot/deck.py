"""실시간 DJ 도구 (FFmpeg 재시작 없이 믹서 안에서 바로 처리).

History  : 최근 16초 음악 기록 (루프 / 전환 효과 / BPM·키 분석 재료)
BusFX    : DJ 필터 노브(LPF↔HPF) + 3밴드 아이솔레이터(킬) — FFT 오버랩-애드, 지연 20ms
Looper   : 비트 루프(트랙 멈춤) / 루프 롤(트랙은 뒤에서 계속 흐름)
render_* : 브레이크(턴테이블 정지) / 스핀백 / 에코 아웃 전환 소리 만들기
Recorder : 나가는 소리를 그대로 MP3로 녹음
analyze  : BPM / 키(Camelot) 추정
"""
from __future__ import annotations

import logging
import math
import os
import queue
import subprocess
import threading
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

SR = 48000
FS = 960                      # 프레임당 샘플 (20ms)
FN = FS * 2                   # 인터리브드 스테레오 float 개수

# 프레임 하나 길이의 등파워 크로스페이드 곡선 (인터리브드)
_t = (np.arange(FS, dtype=np.float32) + 0.5) / FS
FADE_IN = np.repeat(np.sin(_t * np.pi / 2), 2).astype(np.float32)
FADE_OUT = np.repeat(np.cos(_t * np.pi / 2), 2).astype(np.float32)


# ====================================================================== 기록 버퍼
class History:
    def __init__(self, sec: float = 16.0) -> None:
        self.n = int(sec / 0.02)
        self.buf = np.zeros((self.n, FN), dtype=np.float32)
        self.i = 0
        self.filled = 0

    def push(self, frame: np.ndarray) -> None:
        self.buf[self.i] = frame
        self.i = (self.i + 1) % self.n
        self.filled = min(self.n, self.filled + 1)

    def last(self, samples: int) -> np.ndarray:
        """최근 samples 개 (samples, 2). 기록이 모자라면 있는 만큼."""
        frames = min(self.filled, -(-samples // FS))
        if frames <= 0:
            return np.zeros((0, 2), dtype=np.float32)
        idx = (self.i - frames + np.arange(frames)) % self.n
        a = self.buf[idx].reshape(-1, 2)
        return a[-samples:].copy()

    def clear(self) -> None:
        self.filled = 0


# ====================================================================== 필터 + 아이솔레이터
class BusFX:
    N = FS * 2

    def __init__(self) -> None:
        self.win = np.sqrt(0.5 - 0.5 * np.cos(2 * np.pi * np.arange(self.N) / self.N)).astype(np.float32)
        self.hann_tail = (self.win[FS:] ** 2).astype(np.float32)
        self.f = np.fft.rfftfreq(self.N, 1 / SR).astype(np.float32)
        lf = np.maximum(self.f, 1.0)
        self._low = 1 / (1 + (lf / 220.0) ** 4)
        self._high = (lf / 2800.0) ** 4 / (1 + (lf / 2800.0) ** 4)
        self._mid = np.clip(1 - self._low - self._high, 0, 1)
        self.filter = 0.0                     # -1(로우패스) ~ 0 ~ +1(하이패스)
        self.iso = [1.0, 1.0, 1.0]            # 저/중/고 (0~1.5)
        self.kill = [False, False, False]
        self._gain: np.ndarray | None = None
        self._dirty = True
        self.reset()

    def reset(self) -> None:
        self.prev = np.zeros((FS, 2), dtype=np.float32)
        self.tail = np.zeros((FS, 2), dtype=np.float32)

    def set(self, *, filter: float | None = None, iso: list[float] | None = None,
            kill: list[bool] | None = None) -> None:
        if filter is not None:
            self.filter = float(max(-1.0, min(1.0, filter)))
        if iso is not None:
            self.iso = [float(max(0.0, min(1.5, x))) for x in iso]
        if kill is not None:
            self.kill = [bool(x) for x in kill]
        self._dirty = True

    @property
    def flat(self) -> bool:
        return abs(self.filter) < 0.02 and not any(self.kill) and all(abs(x - 1) < 1e-3 for x in self.iso)

    def _build(self) -> None:
        self._dirty = False
        if self.flat:
            self._gain = None
            return
        g = [0.0 if k else v for v, k in zip(self.iso, self.kill)]
        gain = g[0] * self._low + g[1] * self._mid + g[2] * self._high
        x = self.filter
        f = np.maximum(self.f, 1.0)
        if x <= -0.02:     # 로우패스: 20kHz → 60Hz
            fc = 20000 * (60 / 20000) ** (-x)
            r = f / fc
            gain = gain / np.sqrt(1 + r ** 6) * (1 + 0.7 * np.exp(-(np.log(r) / 0.25) ** 2))
        elif x >= 0.02:    # 하이패스: 30Hz → 10kHz
            fc = 30 * (10000 / 30) ** x
            r = fc / f
            gain = gain / np.sqrt(1 + r ** 6) * (1 + 0.7 * np.exp(-(np.log(r) / 0.25) ** 2))
            gain[0] = 0.0
        self._gain = gain.astype(np.float32)[:, None]

    def process(self, frame: np.ndarray) -> np.ndarray:
        """인터리브드 프레임 → 처리된 프레임 (한 프레임 늦게 나옴)."""
        if self._dirty:
            self._build()
        cur = frame.reshape(FS, 2)
        if self._gain is None:
            out = self.prev
            self.tail = cur * self.hann_tail[:, None]
        else:
            buf = np.concatenate([self.prev, cur]) * self.win[:, None]
            spec = np.fft.rfft(buf, axis=0) * self._gain
            y = np.fft.irfft(spec, n=self.N, axis=0).astype(np.float32) * self.win[:, None]
            out = self.tail + y[:FS]
            self.tail = y[FS:]
        self.prev = cur.copy()
        return out.reshape(-1)


# ====================================================================== 루프
LOOP_BEATS = [0.125, 0.25, 0.5, 1, 2, 4, 8, 16]


class Looper:
    XF = 240  # 루프 이음새 크로스페이드 (5ms)

    def __init__(self) -> None:
        self.active = False
        self.slip = False         # True = 롤 (손 떼면 원래 흐름 위치로)
        self.beats = 0.0
        self.snap: np.ndarray | None = None
        self.buf: np.ndarray | None = None
        self.idx = 0
        self.xf_in = 0
        self.release_frame: np.ndarray | None = None

    def _build(self, length: int) -> None:
        snap = self.snap
        length = max(FS // 4, min(length, len(snap)))
        seg = snap[-length:].copy()
        xf = min(self.XF, length // 4)
        pre = snap[-length - xf:-length] if len(snap) >= length + xf else None
        ramp = np.linspace(0, 1, xf, dtype=np.float32)[:, None]
        if pre is not None and len(pre) == xf:
            seg[-xf:] = seg[-xf:] * (1 - ramp) + pre * ramp
        else:
            seg[:xf] *= ramp
            seg[-xf:] *= 1 - ramp
        self.buf = seg.reshape(-1)
        self.idx %= len(self.buf)

    def engage(self, snap: np.ndarray, length: int, beats: float, slip: bool) -> None:
        if self.active:
            self.beats, self.slip = beats, slip
            self._build(length)
            return
        self.snap = snap
        self.idx = 0
        self.beats, self.slip = beats, slip
        self._build(length)
        self.active = True
        self.xf_in = 1
        self.release_frame = None

    def frame(self) -> np.ndarray:
        b = self.buf
        n = len(b)
        if self.idx + FN <= n:
            out = b[self.idx:self.idx + FN].copy()
        else:
            out = np.take(b, np.arange(self.idx, self.idx + FN) % n)
        self.idx = (self.idx + FN) % n
        return out

    def release(self) -> None:
        if not self.active:
            return
        self.release_frame = self.frame()
        self.active = False
        self.snap = self.buf = None

    def cancel(self) -> None:
        self.active = False
        self.snap = self.buf = None
        self.release_frame = None


def beat_samples(beats: float, bpm: float | None) -> int:
    return int(round(beats * 60.0 / (bpm or 120.0) * SR))


# ====================================================================== 전환 효과
def _interp(src: np.ndarray, pos: np.ndarray) -> np.ndarray:
    if len(src) < 2:
        return np.zeros((len(pos), 2), dtype=np.float32)
    pos = np.clip(pos, 0, len(src) - 1.001)
    i = pos.astype(np.int64)
    fr = (pos - i)[:, None].astype(np.float32)
    return src[i] * (1 - fr) + src[i + 1] * fr


def render_brake(fwd: np.ndarray, sec: float = 1.6) -> np.ndarray:
    """턴테이블 전원을 끈 것처럼 점점 느려지며 멈춤. fwd = 지금부터 이어질 소리."""
    n = int(sec * SR)
    t = np.arange(n, dtype=np.float64) / n
    pos = (n / 3.0) * (1 - (1 - t) ** 3)
    out = _interp(fwd, pos)
    env = np.clip((1 - t) / 0.3, 0, 1)[:, None]
    return (out * env).astype(np.float32)


def render_spinback(past: np.ndarray, sec: float = 1.2, peak: float = 4.0) -> np.ndarray:
    """판을 손으로 거꾸로 확 돌리는 소리. past = 최근 소리."""
    n = int(sec * SR)
    t = np.arange(n, dtype=np.float64) / n
    rate = peak * np.minimum(1.0, t / 0.05) * (1 - t) ** 1.3
    pos = np.cumsum(rate)
    out = _interp(past[::-1], pos)
    env = np.clip((1 - t) / 0.6, 0, 1) ** 1.5
    return (out * env[:, None]).astype(np.float32)


def render_echo(fwd: np.ndarray, beat: int, repeats: int = 8, fb: float = 0.55) -> np.ndarray:
    """마지막 한 박자를 메아리로 남기며 빠짐."""
    beat = max(FS, beat)
    seg = np.zeros((beat, 2), dtype=np.float32)
    seg[: min(beat, len(fwd))] = fwd[:beat]
    e = min(240, beat // 8)
    ramp = np.linspace(0, 1, e, dtype=np.float32)[:, None]
    out = np.zeros((beat * (repeats + 1), 2), dtype=np.float32)
    dry = seg.copy()
    dry[-e:] *= 1 - ramp
    out[:beat] += dry
    for k in range(1, repeats + 1):
        m = 1 + 4 * k  # 갈수록 먹먹하게
        kern = np.ones(m, dtype=np.float32) / m
        wet = np.stack([np.convolve(seg[:, c], kern, mode="same") for c in range(2)], axis=1)
        wet[:e] *= ramp
        wet[-e:] *= 1 - ramp
        out[k * beat:(k + 1) * beat] += wet * (fb ** k)
    return out


class Tail:
    """믹서 음악 버스에 얹히는 일회성 소리."""

    __slots__ = ("data", "pos")

    def __init__(self, data: np.ndarray) -> None:
        self.data = data.reshape(-1).astype(np.float32)
        self.pos = 0

    def frame(self) -> np.ndarray | None:
        if self.pos >= len(self.data):
            return None
        f = self.data[self.pos:self.pos + FN]
        self.pos += FN
        if len(f) < FN:
            f = np.concatenate([f, np.zeros(FN - len(f), dtype=np.float32)])
        return f

    @property
    def remaining_frames(self) -> int:
        return max(0, (len(self.data) - self.pos) // FN)


# ====================================================================== 녹음
class Recorder:
    def __init__(self, ffmpeg: str, path: Path) -> None:
        self.path = path
        self.frames = 0
        self.dropped = 0
        self._q: queue.Queue[bytes | None] = queue.Queue(maxsize=1500)
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "s16le", "-ar", str(SR), "-ac", "2",
             "-i", "pipe:0", "-c:a", "libmp3lame", "-b:a", "192k", "-y", str(path)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags,
        )
        self._th = threading.Thread(target=self._writer, name="recorder", daemon=True)
        self._th.start()

    @property
    def seconds(self) -> float:
        return self.frames * 0.02

    def write(self, pcm: bytes) -> None:
        try:
            self._q.put_nowait(pcm)
            self.frames += 1
        except queue.Full:
            self.dropped += 1

    def _writer(self) -> None:
        w = self.proc.stdin
        try:
            while True:
                b = self._q.get()
                if b is None:
                    break
                w.write(b)
        except Exception:
            pass
        finally:
            try:
                w.close()
            except Exception:
                pass

    def stop(self) -> None:
        self._q.put(None)
        self._th.join(timeout=5)
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()


# ====================================================================== BPM / 키 분석
NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
_MAJ = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
_MIN = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
ONSET_FPS = 200.0
_DS = 4                       # 48k → 12k
_SR2 = SR // _DS


def _mono_ds(x: np.ndarray) -> np.ndarray:
    m = x.mean(axis=1)
    m = m[: len(m) // _DS * _DS].reshape(-1, _DS).mean(axis=1)
    return m.astype(np.float32)


def onset_acf(x: np.ndarray) -> np.ndarray | None:
    """스테레오 PCM(float) → 온셋 자기상관 (지연 0..2.5초, 200fps)."""
    m = _mono_ds(x)
    hop, n = _SR2 // int(ONSET_FPS), 512
    if len(m) < n + hop * 400:
        return None
    frames = np.lib.stride_tricks.sliding_window_view(m, n)[::hop] * np.hanning(n).astype(np.float32)
    S = np.log1p(np.abs(np.fft.rfft(frames, axis=1)) * 0.05)
    flux = np.maximum(np.diff(S, axis=0), 0).sum(axis=1)
    k = 20
    flux = flux - np.convolve(flux, np.ones(k) / k, mode="same")
    flux = np.maximum(flux, 0)
    flux -= flux.mean()
    if not np.any(flux):
        return None
    L = len(flux)
    f = np.fft.rfft(flux, n=2 * L)
    ac = np.fft.irfft(f * np.conj(f))[: int(2.5 * ONSET_FPS)]
    return ac / (ac[0] + 1e-9)


def bpm_from_acf(ac: np.ndarray) -> tuple[float | None, float]:
    lags = np.arange(len(ac), dtype=np.float64)
    lo, hi = int(ONSET_FPS * 60 / 200), int(ONSET_FPS * 60 / 60)
    seg = ac[lo:hi]
    bpms = ONSET_FPS * 60 / np.maximum(lags[lo:hi], 1)
    prior = np.exp(-0.5 * (np.log2(bpms / 120.0) / 0.8) ** 2)
    score = np.maximum(seg, 0) * prior
    if not np.any(score > 0):
        return None, 0.0
    i = int(np.argmax(score)) + lo
    if 1 <= i < len(ac) - 1:  # 포물선 보간
        a, b, c = ac[i - 1], ac[i], ac[i + 1]
        d = 0.5 * (a - c) / (a - 2 * b + c) if (a - 2 * b + c) != 0 else 0.0
        lag = i + float(np.clip(d, -0.5, 0.5))
    else:
        lag = float(i)
    bpm = ONSET_FPS * 60 / lag
    while bpm < 75:
        bpm *= 2
    while bpm > 185:
        bpm /= 2
    conf = float(ac[i] / (np.mean(np.abs(ac[lo:hi])) + 1e-9))
    return bpm, conf


def chroma(x: np.ndarray) -> np.ndarray | None:
    m = _mono_ds(x)
    n, hop = 4096, 2048
    if len(m) < n * 2:
        return None
    frames = np.lib.stride_tricks.sliding_window_view(m, n)[::hop] * np.hanning(n).astype(np.float32)
    mag = np.abs(np.fft.rfft(frames, axis=1)).mean(axis=0)
    f = np.fft.rfftfreq(n, 1 / _SR2)
    sel = (f >= 65) & (f <= 2100)
    pc = (np.round(12 * np.log2(f[sel] / 440.0) + 69).astype(int)) % 12
    return np.bincount(pc, weights=np.sqrt(mag[sel]), minlength=12)


def key_from_chroma(c: np.ndarray) -> tuple[str, str] | None:
    if c is None or not np.any(c):
        return None
    c = (c - c.mean()) / (c.std() + 1e-9)
    best = (-9.0, 0, True)
    for k in range(12):
        for major, prof in ((True, _MAJ), (False, _MIN)):
            p = np.roll(prof, k)
            r = float(np.corrcoef(c, p)[0, 1])
            if r > best[0]:
                best = (r, k, major)
    _, k, major = best
    num = (7 * k + (8 if major else 5)) % 12 or 12
    name = NOTE_NAMES[k] + ("" if major else "m")
    return name, f"{num}{'B' if major else 'A'}"


class TrackAnalysis:
    """한 곡에 대해 조금씩 쌓아 가는 BPM / 키 추정."""

    def __init__(self) -> None:
        self.acf: np.ndarray | None = None
        self.chroma = np.zeros(12)
        self.windows = 0
        self.bpm: float | None = None
        self.key: str | None = None
        self.camelot: str | None = None

    def add(self, x: np.ndarray) -> None:
        ac = onset_acf(x)
        if ac is not None:
            self.acf = ac if self.acf is None else self.acf + ac
            self.windows += 1
            bpm, conf = bpm_from_acf(self.acf / self.windows)
            if bpm and conf > 1.3:
                self.bpm = round(bpm, 1)
        ch = chroma(x)
        if ch is not None:
            self.chroma += ch
            k = key_from_chroma(self.chroma)
            if k:
                self.key, self.camelot = k


# ====================================================================== 곡 전체 분석 (DJ 테이블: 파형 · 비트 그리드)
WAVE_FPS = 40               # 파형 해상도 (초당 칸 수)


def _spec(m: np.ndarray, n: int, hop: int, chunk: int = 1500):
    """메모리를 아끼려고 조각조각 STFT 크기를 계산 (라즈베리파이 고려)."""
    win = np.hanning(n).astype(np.float32)
    total = (len(m) - n) // hop + 1
    for a in range(0, max(0, total), chunk):
        b = min(total, a + chunk)
        seg = m[a * hop: (b - 1) * hop + n]
        fr = np.lib.stride_tricks.sliding_window_view(seg, n)[::hop] * win
        yield np.abs(np.fft.rfft(fr, axis=1)).astype(np.float32)


def _beat_comb(flux: np.ndarray, bpm: float) -> tuple[float, float]:
    """주어진 BPM으로 박자 위치(위상)를 찾아 (점수, 위상[flux 프레임]) 반환."""
    P = ONSET_FPS * 60.0 / bpm
    K = int((len(flux) - 2) / P) - 1
    if K < 8:
        return 0.0, 0.0
    ph = np.arange(0.0, P, 0.5)
    idx = (ph[:, None] + np.arange(K)[None, :] * P).astype(np.int64)
    sc = flux[idx].sum(axis=1)
    i = int(np.argmax(sc))
    return float(sc[i]) / K, float(ph[i])


TEMPO_WIN, TEMPO_HOP = 16.0, 4.0   # 곡 중간 BPM 변화 찾기: 16초 창을 4초씩 밀며


def _tempo_map(flux: np.ndarray, lowf: np.ndarray, G: float, off: float, to_time) -> list | None:
    """곡 안에서 BPM이 바뀌는 구간 찾기 → [[시작 초, BPM, 그 구간의 박 위치(초)], ...]. 한 템포면 None.
    창마다 BPM을 따로 재고(전체 BPM의 절반/두 배 착각은 전체 쪽으로 맞춤), 16초 넘게 이어지는 변화만 구간으로."""
    W, H = int(TEMPO_WIN * ONSET_FPS), int(TEMPO_HOP * ONSET_FPS)
    if len(flux) < W + 3 * H:
        return None
    est: list[float] = []
    for a in range(0, len(flux) - W + 1, H):
        z = flux[a:a + W] - flux[a:a + W].mean()
        b = None
        if np.any(z):
            F = np.fft.rfft(z, n=2 * W)
            ac = np.fft.irfft(F * np.conj(F))[: int(2.5 * ONSET_FPS)]
            b, conf = bpm_from_acf(ac / (ac[0] + 1e-9))
            if b and conf < 1.5:
                b = None                     # 박자가 흐린 구간(브레이크 등)은 앞 구간 따라감
        if b and any(abs(b * k - G) / G < 0.03 for k in (0.5, 1.0, 2.0)):
            b = G                            # 전체 BPM의 절반/두 배로 잘못 잰 것도 같은 템포
        est.append(b if b else (est[-1] if est else G))
    # 3개씩 가운데값 → 튀는 창 하나는 무시
    sm = [float(np.median(est[max(0, i - 1): i + 2])) for i in range(len(est))]
    segs: list[list] = []                    # [첫 창, 끝 창, BPM들]
    for i, b in enumerate(sm):
        if segs and abs(b - np.median(segs[-1][2])) / b < 0.015:
            segs[-1][1] = i
            segs[-1][2].append(b)
        else:
            segs.append([i, i, [b]])
    merged: list[list] = []
    for s in segs:                           # 너무 짧은 구간(창 4개 미만 ≈ 16초)은 앞 구간에 붙임
        if merged and (s[1] - s[0] + 1 < 4 or abs(np.median(s[2]) - np.median(merged[-1][2])) / G < 0.015):
            merged[-1][1] = s[1]
            if s[1] - s[0] + 1 >= 4:
                merged[-1][2] += s[2]
        else:
            merged.append(s)
    if len(merged) < 2 and (not merged or abs(np.median(merged[0][2]) - G) / G < 0.03):
        return None
    out: list[list] = []
    for k, (i0, i1, bs) in enumerate(merged):
        b = float(np.median(bs))
        a = 0 if k == 0 else i0 * H + W // 2  # 바뀐 걸 알아챈 창의 가운데부터
        e = len(flux) if k == len(merged) - 1 else merged[k + 1][0] * H + W // 2
        seg, segl = flux[a:e], lowf[a:e]
        anchor = None
        if abs(b - G) / G >= 0.03:
            # 그 구간 안에서 BPM 다듬기 → 전체 BPM보다 박자에 '확실히' 더 잘 맞을 때만 바뀐 걸로 (느린 발라드 등 오탐 방지)
            cands = np.arange(b * 0.98, b * 1.02, 0.05)
            sb, b = max((_beat_comb(seg, c)[0], float(c)) for c in cands)
            sg = _beat_comb(seg, G)[0]
            mean = float(seg.mean()) + 1e-9
            if sb > sg * 1.25 and sb / mean > 1.8:
                if abs(b - round(b)) <= 0.1:
                    b = float(round(b))
                _, ph = _beat_comb(segl if segl.sum() > 0 else seg, b)
                anchor = to_time(a + ph)
            else:
                b = G
        if anchor is None:
            b, anchor = G, off
        t = 0.0 if k == 0 else to_time(a)
        if out and abs(out[-1][1] - b) < 0.01:
            continue                         # 앞 구간과 같은 템포면 이어 붙임
        out.append([round(float(t), 2), round(float(b), 2), round(float(anchor), 4)])
    if all(abs(o[1] - G) / G < 0.03 for o in out):
        return None
    return out


def full_analysis(m: np.ndarray) -> dict | None:
    """12kHz 모노 float 신호(곡 전체) → BPM, 첫 박 위치, 키, 3밴드 파형."""
    sr = _SR2
    if len(m) < sr * 8:
        return None
    m = m.astype(np.float32)
    # ---- 3밴드 파형 (저음 / 중음 / 고음)
    n, hop = 1024, sr // WAVE_FPS
    f = np.fft.rfftfreq(n, 1 / sr)
    bands = [(f < 200), (f >= 200) & (f < 2000), (f >= 2000)]
    lows, mids, highs = [], [], []
    chroma_acc = None
    for mag in _spec(m, n, hop):
        p = mag * mag
        lows.append(np.sqrt(p[:, bands[0]].mean(axis=1)))
        mids.append(np.sqrt(p[:, bands[1]].mean(axis=1)))
        highs.append(np.sqrt(p[:, bands[2]].mean(axis=1)))
    wave = []
    for arr in (lows, mids, highs):
        v = np.concatenate(arr)
        v = np.clip(v / (np.percentile(v, 99.5) + 1e-9), 0, 1)
        wave.append((np.sqrt(v) * 255).astype(np.uint8))
    w = np.stack(wave, axis=1)   # (프레임, 3)
    # ---- 온셋 → BPM
    n2, hop2 = 512, sr // int(ONSET_FPS)
    flux_parts, low_parts, prev = [], [], None
    lowbins = int(160 / (sr / n2)) + 1          # 킥 대역 (~160Hz 아래) → 박자 위치는 킥으로
    for mag in _spec(m, n2, hop2, 4000):
        S = np.log1p(mag * 0.05)
        if prev is not None:
            S = np.vstack([prev, S])
        d = np.maximum(np.diff(S, axis=0), 0)
        flux_parts.append(d.sum(axis=1))
        low_parts.append(d[:, 1:lowbins].sum(axis=1))
        prev = S[-1:]

    def _hp(x: np.ndarray) -> np.ndarray:
        x = x - np.convolve(x, np.ones(20) / 20, mode="same")
        return np.maximum(x, 0)
    flux = _hp(np.concatenate(flux_parts))
    lowf = _hp(np.concatenate(low_parts))
    if lowf.sum() < flux.sum() * 0.02:          # 킥이 거의 없는 곡이면 전체로
        lowf = flux
    res: dict = {"wave": w.tobytes(), "fps": WAVE_FPS, "dur": len(m) / sr,
                 "bpm": None, "offset": None, "key": None, "camelot": None}
    # ---- 앞뒤 무음 (곡 사이 공백 줄이기): 절대 크기 기준 약 -55dB 아래가 이어지는 구간
    absmax = float(np.abs(m).max()) or 1.0
    frame_n = sr // WAVE_FPS
    k = len(m) // frame_n
    if k > 0:
        rms = np.sqrt((m[: k * frame_n].reshape(k, frame_n) ** 2).mean(axis=1)) / absmax
        loud = np.nonzero(rms > 10 ** (-55 / 20))[0]
        if len(loud):
            lead = loud[0] / WAVE_FPS
            end = (loud[-1] + 1) / WAVE_FPS
            res["lead"] = round(lead, 2) if 0.3 <= lead <= 20 else 0.0
            tail = res["dur"] - end
            res["end"] = round(end + 0.15, 2) if 0.6 <= tail <= 40 and end > res["dur"] * 0.5 else None
    fz = flux - flux.mean()
    if np.any(fz):
        L = len(fz)
        F = np.fft.rfft(fz, n=2 * L)
        ac = np.fft.irfft(F * np.conj(F))[: int(2.5 * ONSET_FPS)]
        bpm, conf = bpm_from_acf(ac / (ac[0] + 1e-9))
        if bpm:
            # 곡 전체에서 정밀하게 다듬기 (±0.6 BPM, 0.02 단위) → 정수 BPM에 가까우면 붙이기
            cands = np.arange(bpm - 0.6, bpm + 0.6, 0.02)
            scores = [(_beat_comb(flux, b)[0], b) for b in cands]
            best = max(scores)[1]
            r = round(best)
            if abs(best - r) <= 0.08:
                best = float(r)
            _, ph = _beat_comb(lowf, best)
            period = 60.0 / best
            # flux j 는 STFT 프레임 j→j+1 변화 → 시간 ≈ (j+1)*hop + n/2
            off = ((ph + 1) * hop2 + n2 / 2) / sr + 0.007   # 측정상 약 7ms 이르게 잡혀서 보정
            res["bpm"] = round(best, 2)
            res["offset"] = round(off % period, 4)
            res["conf"] = round(conf, 2)
            try:   # 곡 중간에 BPM이 바뀌는 곡 (비트 루프가 따라감)
                tm = _tempo_map(flux, lowf, best, res["offset"], lambda j: ((j + 1) * hop2 + n2 / 2) / sr + 0.007)
                if tm:
                    res["tempo"] = tm
            except Exception:
                pass
    # ---- 키
    acc = np.zeros(4096 // 2 + 1, np.float32)
    cnt = 0
    for mag in _spec(m, 4096, 2048, 600):
        acc += mag.sum(axis=0)
        cnt += len(mag)
    if cnt:
        fk = np.fft.rfftfreq(4096, 1 / sr)
        sel = (fk >= 65) & (fk <= 2100)
        pc = (np.round(12 * np.log2(fk[sel] / 440.0) + 69).astype(int)) % 12
        kk = key_from_chroma(np.bincount(pc, weights=np.sqrt(acc[sel] / cnt), minlength=12))
        if kk:
            res["key"], res["camelot"] = kk
    return res
