"""런치패드 비트 녹음 / 반복 재생 (루프 스테이션).

패드를 친 '시점'을 루프 안의 위치(0~1)로 기억해 두고, 오디오 스레드가 20ms마다 그 위치에 오면
샘플 단위로 정확하게 다시 쳐 준다. 위치로 저장하니까 BPM을 바꿔도 패턴이 그대로 따라간다.

- 퀀타이즈: 1/16(또는 1/8) 칸에 자동으로 맞춤 → 손이 조금 늦거나 빨라도 박자가 딱 맞음
- 지연 보정: 디스코드로 듣는 소리는 실제보다 늦게 들리므로, 그만큼 앞당겨 기록
- 메트로놈: 녹음하는 동안 박자마다 '틱' (첫 박은 높은 소리)
"""
from __future__ import annotations

import threading
from dataclasses import dataclass

import numpy as np

from .audio import FRAME_SAMPLES, SAMPLE_RATE

SR = SAMPLE_RATE
MAX_EVENTS = 512
MAX_VOICES = 24


@dataclass
class Hit:
    frac: float           # 루프 안의 위치 0~1
    pcm: np.ndarray       # float32 스테레오 인터리브
    take: int             # 몇 번째 녹음에서 들어왔는지 (되돌리기용)
    skip_pass: int = -1   # 이 바퀴에서는 건너뜀 (방금 라이브로 친 소리와 겹치지 않게)
    src: dict | None = None   # 소리 출처 {"kit","i"} 또는 {"inst","notes","dur"} → 프리셋으로 저장할 때


def _click(f: float, dur: float = 0.035, amp: float = 0.35) -> np.ndarray:
    t = np.arange(int(SR * dur), dtype=np.float32) / SR
    mono = np.sin(2 * np.pi * f * t) * np.exp(-t * 90) * amp * 32767
    return np.repeat(mono.astype(np.float32), 2)


CLICK_HI = _click(1760)
CLICK_LO = _click(1100, amp=0.25)


class BeatLooper:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.bpm = 90.0
        self.bars = 2
        self.quant = 16          # 한 마디를 몇 칸으로 맞출지 (0 = 끔)
        self.comp = 0.20         # 지연 보정(초)
        self.metro = True        # 녹음 중 메트로놈
        self.gain = 1.0
        self.hits: list[Hit] = []
        self.playing = False
        self.recording = False
        self.pos = 0             # 루프 안 현재 위치(샘플)
        self.passes = 0          # 몇 바퀴 돌았는지
        self.take = 0
        self._voices: list[list] = []   # [pcm, 읽은 위치]
        self.follow = False      # 노래 박자(비트 그리드)에 루프를 맞춰 따라가기
        self.label = ""          # 지금 패턴 이름 (자동 비트 · 불러온 프리셋)
        self.rev = 0             # 패턴이 바뀔 때마다 +1 → 웹의 비트 찍기 화면이 새 패턴을 받아 감
        # 노래 재생 속도 배율 (나이트코어 · 속도 설정 · 피치 페이더). bpm 은 1배속 기준이고 실제로는 bpm × speed 로 돎
        self.speed = 1.0

    # ---- 길이 ----
    @property
    def length(self) -> int:
        return max(FRAME_SAMPLES, int(round(self.bars * 4 * 60.0 / (self.bpm * self.speed) * SR)))

    def set_speed(self, s: float) -> None:
        """노래 속도가 바뀌면 루프도 같은 배율로 (루프 안 위치는 그대로). 믹서가 20ms마다 부름."""
        s = float(min(4.0, max(0.25, s)))
        if abs(s - self.speed) < 1e-4:
            return
        with self.lock:
            old = self.length
            frac = self.pos / old if old else 0.0
            self.speed = s
            self.pos = int(frac * self.length) % self.length

    @property
    def active(self) -> bool:
        return self.playing or self.recording or bool(self._voices)

    # ---- 조작 (이벤트 루프 쪽) ----
    def set_tempo(self, bpm: float | None = None, bars: int | None = None) -> None:
        with self.lock:
            old = self.length
            frac = self.pos / old if old else 0.0
            if bpm is not None:
                self.bpm = float(min(200.0, max(50.0, bpm)))
            if bars is not None and bars in (1, 2, 4, 8):
                if self.hits and bars != self.bars:
                    # 마디 수를 늘리면 기존 패턴을 반복 복사, 줄이면 앞부분만 남김
                    if bars > self.bars:
                        k = bars // self.bars
                        self.hits = [Hit((h.frac + i) / k, h.pcm, h.take, src=h.src) for i in range(k) for h in self.hits]
                    else:
                        k = self.bars // bars
                        self.hits = [Hit(h.frac * k, h.pcm, h.take, src=h.src) for h in self.hits if h.frac * k < 1.0]
                    frac = (frac * self.bars / bars) % 1.0
                    self.rev += 1
                self.bars = bars
            self.pos = int(frac * self.length) % self.length

    def toggle_record(self) -> bool:
        with self.lock:
            if self.recording:
                self.recording = False
                return False
            if not self.playing:
                self.pos = 0
                self.passes = 0
            self.take += 1
            self.recording = True
            self.playing = True
            return True

    def toggle_play(self) -> bool:
        with self.lock:
            self.playing = not self.playing
            if not self.playing:
                self.recording = False
                self._voices.clear()
            else:
                self.pos = 0
                self.passes = 0
            return self.playing

    def undo(self) -> int:
        with self.lock:
            if not self.hits:
                return 0
            last = max(h.take for h in self.hits)
            before = len(self.hits)
            self.hits = [h for h in self.hits if h.take != last]
            self.rev += 1
            return before - len(self.hits)

    def load(self, bpm: float, bars: int, hits: list[tuple[float, np.ndarray, dict]], label: str = "") -> None:
        """패턴을 통째로 바꿔 끼우고 반복 재생 (자동 비트 · 프리셋 불러오기)."""
        with self.lock:
            self.bpm = float(min(200.0, max(50.0, bpm)))
            self.bars = bars if bars in (1, 2, 4, 8) else 4
            self.take += 1
            self.hits = [Hit(f % 1.0, pcm, self.take, src=src) for f, pcm, src in hits[:MAX_EVENTS]]
            self.recording = False
            self.label = label
            self.rev += 1
            if not self.playing:
                self.playing = True
                self.pos = 0
                self.passes = 0

    def export(self) -> dict:
        with self.lock:
            return {"v": 1, "bpm": round(self.bpm, 2), "bars": self.bars, "quant": self.quant, "label": self.label,
                    "hits": [{**h.src, "f": round(h.frac, 5)} for h in self.hits if h.src]}

    def follow_to(self, frac: float, bpm: float, force: bool = False) -> bool:
        """노래의 박자 위치(루프 안 0~1)와 원곡 BPM에 맞춤 (속도 배율은 speed 로 따로). 10ms 넘게 어긋났을 때만 옮김."""
        with self.lock:
            bpm = float(min(200.0, max(50.0, bpm)))
            if abs(bpm - self.bpm) > 0.01:
                self.bpm = bpm
                force = True
            L = self.length
            want = int(frac * L) % L
            d = (self.pos - want + L // 2) % L - L // 2
            if force or abs(d) > int(0.010 * SR):
                if want < self.pos and self.pos - want > L // 2:
                    self.passes += 1
                self.pos = want
                return True
            return False

    def clear(self) -> None:
        with self.lock:
            self.rev += 1
            self.label = ""
            self.hits.clear()
            self._voices.clear()
            self.recording = False
            self.playing = False
            self.pos = 0

    def record_hit(self, pcm_bytes: bytes, src: dict | None = None) -> bool:
        """녹음 중이면 지금 친 패드를 패턴에 넣는다 (소리는 호출한 쪽에서 라이브로 이미 냄)."""
        with self.lock:
            if not self.recording or len(self.hits) >= MAX_EVENTS:
                return False
            L = self.length
            at = (self.pos - int(self.comp * SR)) % L
            frac = at / L
            if self.quant:
                steps = self.quant * self.bars
                frac = (round(frac * steps) / steps) % 1.0
            h = Hit(frac, np.frombuffer(pcm_bytes, np.int16).astype(np.float32), self.take, src=src)
            if int(frac * L) >= self.pos:      # 이번 바퀴에서 아직 안 지나간 자리 → 이번엔 건너뜀
                h.skip_pass = self.passes
            self.hits.append(h)
            self.rev += 1
            return True

    def state(self) -> dict:
        with self.lock:
            return {"rec": self.recording, "play": self.playing, "bpm": round(self.bpm, 1), "bars": self.bars,
                    "speed": round(self.speed, 3),
                    "quant": self.quant, "comp": round(self.comp * 1000), "metro": self.metro,
                    "n": len(self.hits), "pos": self.pos / self.length, "len": self.length / SR,
                    "follow": self.follow, "label": self.label, "rev": self.rev,
                    "steps": [round(h.frac * self.bars * 16) % (self.bars * 16) for h in self.hits]}

    # ---- 오디오 스레드 ----
    def frame(self) -> np.ndarray | None:
        with self.lock:
            if not (self.playing or self._voices):
                return None
            out = np.zeros(FRAME_SAMPLES * 2, dtype=np.float32)
            if self.playing:
                L = self.length
                start, end = self.pos, self.pos + FRAME_SAMPLES
                # 이번 20ms 안에서 시작하는 소리들 (루프 끝을 넘어가면 두 구간)
                spans = [(start, min(end, L), 0)]
                if end > L:
                    spans.append((0, end - L, L - start))
                for a, b, base in spans:
                    wrapped = base > 0
                    p = self.passes + (1 if wrapped else 0)
                    for h in self.hits:
                        s = int(h.frac * L)
                        if a <= s < b and h.skip_pass != p:
                            if len(self._voices) >= MAX_VOICES:
                                self._voices.pop(0)
                            self._voices.append([h.pcm, -(base + s - a) * 2])
                    if self.recording and self.metro:
                        beat = L / (self.bars * 4)
                        for k in range(int(np.ceil(a / beat)), int(np.ceil(b / beat))):
                            s = int(round(k * beat))
                            if a <= s < b:
                                click = CLICK_HI if k % 4 == 0 else CLICK_LO
                                self._voices.append([click, -(base + s - a) * 2])
                self.pos = end % L
                if end >= L:
                    self.passes += 1
            n = FRAME_SAMPLES * 2
            keep = []
            for v in self._voices:
                pcm, rd = v
                if rd < 0:          # 이 프레임 중간에서 시작
                    off = -rd
                    seg = pcm[: n - off]
                    out[off: off + len(seg)] += seg
                    v[1] = len(seg)
                else:
                    seg = pcm[rd: rd + n]
                    out[: len(seg)] += seg
                    v[1] = rd + n
                if v[1] < len(pcm):
                    keep.append(v)
            self._voices = keep
            if self.gain != 1.0:
                out *= self.gain
            return out
