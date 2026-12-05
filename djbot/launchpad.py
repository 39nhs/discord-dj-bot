"""런치패드: 4x4(16칸) 또는 8x4(32칸) 패드 키트 (드럼/베이스/코드/효과음).

소리는 FFmpeg aevalsrc 수식으로 직접 합성하고, 한 번 렌더링한 PCM을 메모리에 보관해
패드를 누르는 순간 바로(FFmpeg 실행 없이) 믹서에 얹는다.
코드 패드는 가상악기(instrument.py)로 화음을 렌더링한다.
sfx/launchpad/<키트이름>/ 폴더에 wav/mp3를 넣으면 나만의 키트가 생긴다 (이름순 최대 32개).
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .audio import FRAME_BYTES

log = logging.getLogger(__name__)

SR = 48000
MAX_SEC = 8.0
MAX_PADS = 32
AUDIO_EXTS = {".wav", ".mp3", ".ogg", ".flac", ".m4a", ".opus", ".aiff", ".aif"}


# ====================================================================== 합성 도우미
NOTE_IDX = {"C": 0, "C#": 1, "Db": 1, "D": 2, "D#": 3, "Eb": 3, "E": 4, "F": 5, "F#": 6, "Gb": 6,
            "G": 7, "G#": 8, "Ab": 8, "A": 9, "A#": 10, "Bb": 10, "B": 11}


def hz(note: str) -> float:
    name, octave = note[:-1], int(note[-1])
    return 440.0 * 2 ** ((NOTE_IDX[name] + 12 * (octave + 1) - 69) / 12)


def chord(root: str, kind: str) -> list[float]:
    iv = {"maj": [0, 4, 7], "min": [0, 3, 7], "maj7": [0, 4, 7, 11], "m7": [0, 3, 7, 10], "7": [0, 4, 7, 10],
          "sus2": [0, 2, 7]}[kind]
    f = hz(root)
    return [f * 2 ** (i / 12) for i in iv]


def _n(x: float) -> str:
    return f"{x:.5g}"


ATK = "(1-exp(-300*t))"  # 클릭 방지용 아주 짧은 어택


def osc(f: float, wave: str = "sine", detune: float = 1.0) -> str:
    f = f * detune
    if wave == "sine":
        return f"sin(2*PI*{_n(f)}*t)"
    if wave == "square":
        return f"sgn(sin(2*PI*{_n(f)}*t))*0.6"
    if wave == "saw":
        return f"(2*({_n(f)}*t-floor({_n(f)}*t+0.5)))*0.7"
    if wave == "tri":
        return f"(asin(sin(2*PI*{_n(f)}*t))*2/PI)"
    raise ValueError(wave)


def env(decay: float, hold: float = 0.0) -> str:
    """지수 감쇠 엔벨로프 (hold 초 동안 유지 후 감쇠)."""
    if hold:
        return f"{ATK}*if(lt(t,{_n(hold)}),1,exp(-{_n(decay)}*(t-{_n(hold)})))"
    return f"{ATK}*exp(-{_n(decay)}*t)"


def NOISE(i: int = 0) -> str:
    return f"(random({i})*2-1)"


@dataclass(frozen=True)
class Pad:
    label: str
    expr: str          # aevalsrc 수식 (t = 초)
    dur: float
    post: str = ""     # 뒤에 붙일 FFmpeg 필터
    gain: float = 1.0
    synth: tuple | None = None   # (악기 키, [MIDI 음…]) → 가상악기로 화음 렌더링 (expr 대신)


def kick(hi=160.0, lo=45.0, sweep=30.0, decay=6.0, amp=0.95, label="킥", dur=0.6, post="") -> Pad:
    d = hi - lo
    e = f"{amp}*sin(2*PI*({_n(lo)}*t+{_n(d)}*(1-exp(-{_n(sweep)}*t))/{_n(sweep)}))*exp(-{_n(decay)}*t)"
    return Pad(label, e, dur, post)


def b808(note: str, decay=1.6, label=None, dur=2.2) -> Pad:
    f = hz(note)
    d = f * 1.2
    e = f"0.9*sin(2*PI*({_n(f)}*t+{_n(d)}*(1-exp(-25*t))/25))*{env(decay, 0.15)}"
    return Pad(label or f"808 {note[:-1]}", e, dur, "asoftclip=type=tanh,volume=1.5")


def snare(tone=185.0, ndecay=14.0, label="스네어", dur=0.45, post="highpass=f=120", amp=1.0) -> Pad:
    e = f"{amp}*(0.45*sin(2*PI*{_n(tone)}*t)*exp(-20*t)+0.55*{NOISE()}*exp(-{_n(ndecay)}*t))*{ATK}"
    return Pad(label, e, dur, post)


def hat(decay=45.0, label="하이햇", dur=0.25, hp=7000) -> Pad:
    return Pad(label, f"0.7*{NOISE()}*{env(decay)}", dur, f"highpass=f={hp},highpass=f={hp}")


def clap(label="클랩", dur=0.5) -> Pad:
    bursts = "+".join(f"gte(t,{o})*exp(-140*(t-{o}))" for o in (0, 0.011, 0.023))
    e = f"0.9*{NOISE()}*(({bursts})*0.8+gte(t,0.03)*exp(-11*(t-0.03))*0.6)"
    return Pad(label, e, dur, "highpass=f=700,lowpass=f=5000")


def roll(rate: float, decay: float, label: str, dur=1.6, hp=7000, crescendo=False) -> Pad:
    amp = f"(0.3+0.7*t/{_n(dur)})" if crescendo else "0.7"
    e = f"{amp}*{NOISE()}*exp(-{_n(decay)}*mod(t,{_n(1 / rate)}))*{ATK}"
    return Pad(label, e, dur, f"highpass=f={hp}")


def tone(f: float, wave="sine", decay=4.0, dur=1.0, label="", amp=0.5, hold=0.0, post="") -> Pad:
    return Pad(label, f"{amp}*{osc(f, wave)}*{env(decay, hold)}", dur, post)


def chord_pad(freqs: list[float], wave="saw", decay=2.5, dur=1.6, label="", amp=0.55, detune=True, post="",
              hold=0.0) -> Pad:
    parts = []
    for f in freqs:
        if detune and wave == "saw":
            parts += [osc(f, wave, 0.994), osc(f, wave, 1.0), osc(f, wave, 1.006)]
        else:
            parts.append(osc(f, wave))
    e = f"{amp}*({'+'.join(parts)})/{len(parts)}*{env(decay, hold)}"
    return Pad(label, e, dur, post)


def rhodes(freqs: list[float], label: str, dur=2.4) -> Pad:
    parts = [f"sin(2*PI*{_n(f)}*t+1.3*exp(-4*t)*sin(2*PI*{_n(f)}*t))" for f in freqs]
    return Pad(label, f"0.7*({'+'.join(parts)})/{len(parts)}*{env(1.6)}", dur, "lowpass=f=4000")


def bell(f: float, label: str, dur=1.8, ratio=3.5, index=3.0, decay=2.5, amp=0.55) -> Pad:
    e = f"{amp}*sin(2*PI*{_n(f)}*t+{_n(index)}*exp(-3*t)*sin(2*PI*{_n(f * ratio)}*t))*{env(decay)}"
    return Pad(label, e, dur)


def glide(f0: float, f1: float, dur: float, wave="sine", label="", amp=0.4, decay=0.0, post="") -> Pad:
    """f0 → f1 로 선형 피치 이동."""
    k = (f1 - f0) / dur
    ph = f"({_n(f0)}*t+{_n(k / 2)}*t*t)"
    if wave == "sine":
        o = f"sin(2*PI*{ph})"
    elif wave == "square":
        o = f"sgn(sin(2*PI*{ph}))*0.6"
    else:
        o = f"(2*({ph}-floor({ph}+0.5)))*0.7"
    e = f"{amp}*{o}*{ATK}" + (f"*exp(-{_n(decay)}*t)" if decay else f"*min(1,({_n(dur)}-t)*20)")
    return Pad(label, e, dur, post)


def ch(inst: str, notes: list[int], label: str, dur: float = 1.4) -> Pad:
    """가상악기 화음 패드."""
    return Pad(label, "", dur, synth=(inst, tuple(notes)))


TRIAD = {"": (0, 4, 7), "m": (0, 3, 7), "dim": (0, 3, 6), "maj7": (0, 4, 7, 11), "m7": (0, 3, 7, 10), "7": (0, 4, 7, 10),
         "sus4": (0, 5, 7), "m7b5": (0, 3, 6, 10), "add9": (0, 4, 7, 14)}


def voicing(root: int, kind: str) -> list[int]:
    return [root + i for i in TRIAD[kind]]


def seq(notes: list[float], step: float, wave="square", label="", amp=0.4, decay=10.0) -> Pad:
    """짧은 음을 차례로 (8비트 아르페지오 등)."""
    n = len(notes)
    sel = "+".join(f"between(t,{_n(i * step)},{_n((i + 1) * step - 1e-4)})*{osc(f, wave)}" for i, f in enumerate(notes))
    e = f"{amp}*({sel})*exp(-{_n(decay)}*mod(t,{_n(step)}))*{ATK}"
    return Pad(label, e, n * step + 0.05)


# ====================================================================== 키트
@dataclass(frozen=True)
class Kit:
    key: str
    label: str
    emoji: str
    hue: int
    pads: tuple[Pad, ...]


def _kits() -> list[Kit]:
    C = chord
    kits = [
        # 기본: 위 두 줄 드럼, 셋째 줄 베이스, 넷째 줄 코드. 베이스와 코드는 같은 세로줄끼리 맞아서
        # (C단조 Cm–A♭–E♭–B♭ 진행) 아무 줄이나 같이 쳐도 어울린다.
        # 기본 (8x4): 위 두 줄 드럼, 셋째 줄 베이스, 넷째 줄 코드 (C단조).
        # 베이스와 코드는 같은 세로줄끼리 같은 화음이라 아무 줄이나 같이 쳐도 어울린다.
        Kit("basic", "기본 비트", "🥁", 210, (
            kick(150, 48, 32, 6.5, 1.0, "킥", 0.55, post="lowpass=f=5000"),
            snare(190, 15, "스네어", post="highpass=f=140,lowpass=f=9000"),
            clap(), hat(55, "닫힌 햇", 0.2),
            hat(8, "오픈 햇", 0.6, 6500),
            Pad("림샷", f"0.6*(sin(2*PI*1700*t)*0.5+{NOISE()}*0.5)*{env(60)}", 0.15, "highpass=f=400"),
            Pad("탐 하이", f"0.85*sin(2*PI*(200*t-45*t*t))*{env(9)}", 0.5),
            Pad("크래시", f"0.5*{NOISE()}*{env(2.0)}", 2.5, "highpass=f=4000"),
            kick(120, 40, 18, 3.0, 1.0, "킥 (길게)", 1.0, post="asoftclip=type=tanh"),
            snare(230, 22, "스네어 2", 0.3, post="highpass=f=250"),
            Pad("셰이커", f"0.5*{NOISE()}*sin(PI*min(t*14,1))*exp(-18*t)", 0.25, "highpass=f=5000"),
            Pad("라이드", f"0.25*({NOISE()}+sin(2*PI*5200*t))*{env(4)}", 1.5, "highpass=f=5000"),
            Pad("탐 로우", f"0.85*sin(2*PI*(130*t-30*t*t))*{env(7)}", 0.6),
            Pad("카우벨", f"0.4*(sgn(sin(2*PI*545*t))+sgn(sin(2*PI*815*t)))*{env(9)}", 0.6, "bandpass=f=800:w=2:t=o"),
            roll(8, 50, "햇 롤", 1.0),
            roll(8, 14, "스네어 롤", 2.0, 300, crescendo=True),
            b808("C2", 2.5, "베이스 C", 1.2), b808("D2", 2.5, "베이스 D", 1.2), b808("D#2", 2.5, "베이스 E♭", 1.2),
            b808("F2", 2.5, "베이스 F", 1.2), b808("G2", 2.5, "베이스 G", 1.2), b808("G#1", 2.5, "베이스 A♭", 1.2),
            b808("A#1", 2.5, "베이스 B♭", 1.2), b808("C3", 2.5, "베이스 C↑", 1.2),
            ch("epiano", voicing(60, "m"), "Cm"), ch("epiano", voicing(62, "dim"), "Ddim"),
            ch("epiano", voicing(63, ""), "E♭"), ch("epiano", voicing(65, "m"), "Fm"),
            ch("epiano", voicing(67, "m"), "Gm"), ch("epiano", voicing(56, ""), "A♭"),
            ch("epiano", voicing(58, ""), "B♭"), ch("epiano", voicing(72, "m"), "Cm↑"),
        )),
        # 코드 (8x4): 세로줄 = 같은 화음. 1줄 피아노 · 2줄 일렉피아노(7th) · 3줄 신스 패드 · 4줄 베이스
        # C장조/A단조 대중가요 화음: C Dm Em F G Am E(→Am) G/B 대신 B♭(빌린 화음)
        Kit("chords", "코드 (C장조)", "🎹", 260, tuple(
            [ch("piano", voicing(r, k), lb) for r, k, lb in
             ((60, "", "C"), (62, "m", "Dm"), (64, "m", "Em"), (65, "", "F"), (67, "", "G"), (57, "m", "Am"), (64, "", "E"), (58, "", "B♭"))] +
            [ch("epiano", voicing(r, k), lb) for r, k, lb in
             ((60, "maj7", "Cmaj7"), (62, "m7", "Dm7"), (64, "m7", "Em7"), (65, "maj7", "Fmaj7"), (67, "7", "G7"), (57, "m7", "Am7"), (64, "7", "E7"), (58, "add9", "B♭add9"))] +
            [ch("pad", voicing(r, k), "패드 " + lb, 2.2) for r, k, lb in
             ((60, "", "C"), (62, "m", "Dm"), (64, "m", "Em"), (65, "", "F"), (67, "", "G"), (57, "m", "Am"), (64, "", "E"), (58, "", "B♭"))] +
            [ch("bass", [n], "베이스 " + lb, 0.9) for n, lb in
             ((36, "C"), (38, "D"), (40, "E"), (41, "F"), (43, "G"), (45, "A"), (40, "E"), (34, "B♭"))]
        )),
        Kit("hiphop", "붐뱁 힙합", "🎤", 28, (
            kick(150, 48, 28, 7, label="킥", post="lowpass=f=3000"), snare(200, 16, "스네어", post="highpass=f=150,lowpass=f=7000"),
            hat(50, "하이햇"), hat(7, "오픈햇", 0.7, 6000),
            clap(), Pad("림샷", f"0.6*(sin(2*PI*1700*t)*0.5+{NOISE()}*0.5)*{env(60)}", 0.15, "highpass=f=400"),
            Pad("스크래치", f"0.6*{NOISE()}*abs(sin(2*PI*7*t))*{ATK}*min(1,(0.5-t)*30)", 0.5, "bandpass=f=1600:w=1.5:t=o"),
            Pad("LP 지직", f"0.25*({NOISE()}*0.15+gt(random(1),0.9985)*{NOISE(2)})", 2.5, "highpass=f=1500"),
            b808("C2", 3.5, "베이스 C", 1.1), b808("D#2", 3.5, "베이스 E♭", 1.1), b808("F2", 3.5, "베이스 F", 1.1), b808("G2", 3.5, "베이스 G", 1.1),
            rhodes(C("C4", "m7"), "Cm7"), rhodes(C("F3", "m7"), "Fm7"), rhodes(C("G#3", "maj7"), "A♭maj7"), rhodes(C("G3", "7"), "G7"),
        )),
        Kit("trap", "트랩", "🔥", 8, (
            kick(170, 42, 35, 5, label="킥"), snare(210, 18, "스네어"), clap(), hat(60, "하이햇", 0.12),
            roll(8, 50, "햇 롤 1/16", 1.0), roll(16, 70, "햇 롤 1/32", 1.0), hat(6, "오픈햇", 0.8, 6000),
            Pad("퍼크", f"0.5*sin(2*PI*({_n(900)}*t-300*t*t))*{env(25)}", 0.2),
            b808("F1"), b808("G#1"), b808("C2"), b808("D#2"),
            bell(hz("F5"), "벨 F"), bell(hz("G#5"), "벨 A♭"), bell(hz("C6"), "벨 C"), bell(hz("D#6"), "벨 E♭"),
        )),
        Kit("edm", "EDM 페스티벌", "🎆", 285, (
            kick(180, 50, 32, 6, 1.0, "빅 킥", post="asoftclip=type=tanh"), clap(),
            roll(8, 14, "스네어 롤", 2.0, 300, crescendo=True),
            Pad("라이저", f"(0.25*sin(2*PI*(200*t+150*t*t))+0.25*{NOISE()})*(t/4)*{ATK}", 4.0, "highpass=f=200"),
            Pad("다운리프터", f"0.4*sin(2*PI*(900*t-200*t*t))*exp(-0.9*t)*{ATK}+0.15*{NOISE()}*exp(-1.2*t)", 3.0, "highpass=f=100"),
            Pad("임팩트", f"0.95*sin(2*PI*(60*t-12*t*t))*exp(-1.8*t)+0.35*{NOISE()}*exp(-5*t)", 2.5, "lowpass=f=6000"),
            Pad("크래시", f"0.5*{NOISE()}*{env(2.2)}", 2.5, "highpass=f=4000"),
            Pad("에어혼", "0.16*(sgn(sin(2*PI*440*t))+0.8*sgn(sin(2*PI*554*t))+0.6*sgn(sin(2*PI*659*t)))"
                "*(between(t,0,0.16)+between(t,0.22,0.38)+between(t,0.46,1.35))", 1.5, "lowpass=f=3200,afade=t=out:st=1.15:d=0.25"),
            chord_pad(C("A3", "min"), label="Am", hold=0.5, decay=3, post="lowpass=f=5000"),
            chord_pad(C("F3", "maj"), label="F", hold=0.5, decay=3, post="lowpass=f=5000"),
            chord_pad(C("C4", "maj"), label="C", hold=0.5, decay=3, post="lowpass=f=5000"),
            chord_pad(C("G3", "maj"), label="G", hold=0.5, decay=3, post="lowpass=f=5000"),
            tone(hz("A4"), "saw", 7, 0.6, "리드 A", 0.45, post="lowpass=f=4000"),
            tone(hz("C5"), "saw", 7, 0.6, "리드 C", 0.45, post="lowpass=f=4000"),
            tone(hz("E5"), "saw", 7, 0.6, "리드 E", 0.45, post="lowpass=f=4000"),
            tone(hz("G5"), "saw", 7, 0.6, "리드 G", 0.45, post="lowpass=f=4000"),
        )),
        Kit("house", "하우스", "🏠", 200, (
            kick(130, 50, 25, 5.5, label="909 킥"), clap(), hat(45, "하이햇", 0.2), hat(9, "오픈햇", 0.5, 7000),
            Pad("셰이커", f"0.5*{NOISE()}*sin(PI*min(t*14,1))*exp(-18*t)", 0.25, "highpass=f=5000"),
            Pad("림", f"0.5*sin(2*PI*1500*t)*{env(70)}", 0.12),
            Pad("탐", f"0.8*sin(2*PI*(160*t-40*t*t))*{env(9)}", 0.6),
            Pad("라이드", f"0.25*({NOISE()}+sin(2*PI*5200*t))*{env(4)}", 1.5, "highpass=f=5000"),
            chord_pad(C("C4", "m7"), "sine", 9, 0.5, "오르간 Cm7", 0.8, False),
            chord_pad(C("D#4", "maj7"), "sine", 9, 0.5, "오르간 E♭maj7", 0.8, False),
            chord_pad(C("F4", "m7"), "sine", 9, 0.5, "오르간 Fm7", 0.8, False),
            chord_pad(C("G4", "m7"), "sine", 9, 0.5, "오르간 Gm7", 0.8, False),
            tone(hz("C2"), "saw", 6, 0.5, "베이스 C", 0.6, post="lowpass=f=900"),
            tone(hz("D#2"), "saw", 6, 0.5, "베이스 E♭", 0.6, post="lowpass=f=900"),
            tone(hz("F2"), "saw", 6, 0.5, "베이스 F", 0.6, post="lowpass=f=900"),
            tone(hz("G2"), "saw", 6, 0.5, "베이스 G", 0.6, post="lowpass=f=900"),
        )),
        Kit("chip", "8비트 게임", "👾", 135, (
            tone(hz("C5"), "square", 6, 0.4, "도", 0.35), tone(hz("D5"), "square", 6, 0.4, "레", 0.35),
            tone(hz("E5"), "square", 6, 0.4, "미", 0.35), tone(hz("G5"), "square", 6, 0.4, "솔", 0.35),
            tone(hz("A5"), "square", 6, 0.4, "라", 0.35), tone(hz("C6"), "square", 6, 0.4, "높은 도", 0.35),
            seq([hz(n) for n in ("C5", "E5", "G5", "C6", "E6", "G6")], 0.05, label="아르페지오"),
            glide(220, 50, 0.3, "square", "8비트 킥", 0.6),
            Pad("8비트 스네어", f"0.5*sgn({NOISE()})*{env(18)}", 0.3, "highpass=f=1000"),
            seq([hz("B5"), hz("E6")], 0.08, label="코인", decay=4),
            glide(300, 900, 0.25, "square", "점프", 0.3),
            seq([hz(n) for n in ("C5", "G5", "C6", "E5", "B5", "E6", "G5", "D6", "G6")], 0.045, label="파워업", decay=3),
            glide(1800, 300, 0.25, "square", "레이저", 0.3),
            Pad("폭발", f"0.8*sgn({NOISE()})*{env(4)}", 1.2, "lowpass=f=1800"),
            Pad("맞음", f"0.5*sgn({NOISE()})*{env(30)}", 0.15, "lowpass=f=3000"),
            seq([hz(n) for n in ("G5", "E5", "C5", "G4")], 0.18, label="게임 오버", decay=3),
        )),
        Kit("lofi", "로파이 칠", "☕", 40, (
            kick(110, 45, 20, 7, 0.8, "소프트 킥", post="lowpass=f=1500"),
            Pad("브러시", f"0.5*{NOISE()}*{env(7)}", 0.6, "bandpass=f=2500:w=1.5:t=o"),
            Pad("림", f"0.45*sin(2*PI*1400*t)*{env(55)}", 0.15, "lowpass=f=4000"),
            Pad("셰이커", f"0.35*{NOISE()}*sin(PI*min(t*12,1))*exp(-16*t)", 0.3, "highpass=f=4000,lowpass=f=9000"),
            rhodes(C("C4", "maj7"), "Cmaj7"), rhodes(C("A3", "m7"), "Am7"), rhodes(C("D4", "m7"), "Dm7"), rhodes(C("G3", "7"), "G7"),
            bell(hz("C5"), "벨 C", ratio=2, index=1.5), bell(hz("E5"), "벨 E", ratio=2, index=1.5),
            bell(hz("G5"), "벨 G", ratio=2, index=1.5), bell(hz("B5"), "벨 B", ratio=2, index=1.5),
            Pad("LP 지직", f"0.3*({NOISE()}*0.12+gt(random(1),0.998)*{NOISE(2)})", 3.0, "highpass=f=1200,lowpass=f=8000"),
            Pad("빗소리", f"0.3*({NOISE()}*0.5+gt(random(1),0.997)*{NOISE(2)})*min(1,t*2)*min(1,(4-t)*2)", 4.0, "lowpass=f=5000,highpass=f=400"),
            Pad("테이프 스톱", f"0.5*sin(2*PI*(220*t-{_n(220 / 2 / 1.2)}*t*t))*{ATK}*min(1,(1.2-t)*5)", 1.2, "lowpass=f=2500"),
            tone(hz("C2"), "sine", 2, 1.2, "베이스 C", 0.7, 0.1),
        )),
        Kit("perc", "퍼커션", "🪘", 330, (
            glide(260, 200, 0.4, "sine", "콩가 하이", 0.8, 11), glide(190, 150, 0.5, "sine", "콩가 로우", 0.8, 9),
            glide(450, 380, 0.25, "sine", "봉고 하이", 0.7, 18), glide(330, 280, 0.3, "sine", "봉고 로우", 0.7, 15),
            Pad("카우벨", f"0.4*(sgn(sin(2*PI*545*t))+sgn(sin(2*PI*815*t)))*{env(9)}", 0.6, "bandpass=f=800:w=2:t=o"),
            Pad("클라베", f"0.6*sin(2*PI*2500*t)*{env(40)}", 0.15),
            Pad("셰이커", f"0.5*{NOISE()}*sin(PI*min(t*10,1))*exp(-12*t)", 0.35, "highpass=f=5000"),
            Pad("귀로", f"0.5*{NOISE()}*abs(sin(2*PI*30*t))*{ATK}*min(1,(0.6-t)*20)", 0.6, "bandpass=f=3000:w=1:t=o"),
            Pad("팀발레", f"0.6*(sin(2*PI*420*t)*0.6+{NOISE()}*0.4)*{env(10)}", 0.6),
            bell(900, "아고고 하이", 0.6, 2.7, 2, 8), bell(650, "아고고 로우", 0.6, 2.7, 2, 8),
            Pad("탬버린", f"0.5*{NOISE()}*(0.6+0.4*sin(2*PI*28*t))*{env(9)}", 0.6, "highpass=f=6000"),
            Pad("호루라기", f"0.35*sin(2*PI*(2600*t+40*sin(2*PI*30*t)/(2*PI*30)))*{ATK}*min(1,(0.8-t)*10)", 0.8),
            Pad("트라이앵글", f"0.35*sin(2*PI*4200*t)*{env(1.5)}", 2.0),
            Pad("카바사", f"0.45*{NOISE()}*{env(25)}", 0.2, "highpass=f=6000"),
            Pad("우드블록", f"0.6*(sin(2*PI*1150*t)+0.5*sin(2*PI*1720*t))*{env(35)}", 0.2),
        )),
        Kit("fx", "DJ 효과음 (합성)", "💥", 55, (
            Pad("에어혼", "0.16*(sgn(sin(2*PI*440*t))+0.8*sgn(sin(2*PI*554*t))+0.6*sgn(sin(2*PI*659*t)))"
                "*(between(t,0,0.16)+between(t,0.22,0.38)+between(t,0.46,1.35))", 1.5, "lowpass=f=3200,afade=t=out:st=1.15:d=0.25"),
            Pad("사이렌", "0.35*sin(2*PI*900*t-200*cos(2*PI*1.5*t))", 2.6, "afade=t=out:st=2.2:d=0.4"),
            Pad("라이저", f"0.28*sin(2*PI*(180*t+260*t*t))+0.12*(t/4)*{NOISE()}", 4.0, "afade=t=out:st=3.85:d=0.15"),
            Pad("붐", "0.95*sin(2*PI*(62*t-14*t*t))*exp(-2.2*t)", 1.8),
            glide(1600, 200, 0.55, "sine", "레이저", 0.4, 3),
            Pad("되감기", f"0.25*sin(2*PI*(900*t-700*t*t)+6*sin(2*PI*28*t))+0.08*{NOISE()}", 1.0, "afade=t=out:st=0.8:d=0.2"),
            Pad("스크래치", f"0.6*{NOISE()}*abs(sin(2*PI*5*t))*{ATK}*min(1,(0.8-t)*20)", 0.8, "bandpass=f=1400:w=1.5:t=o"),
            Pad("테이프 스톱", f"0.5*(sgn(sin(2*PI*(110*t-{_n(110 / 2 / 1.5)}*t*t)))*0.5+sin(2*PI*(220*t-{_n(220 / 2 / 1.5)}*t*t)))*{ATK}*min(1,(1.5-t)*4)", 1.5, "lowpass=f=2000"),
            glide(150, 2500, 1.5, "saw", "스윕 업", 0.3, post="lowpass=f=6000"),
            glide(2500, 120, 1.5, "saw", "스윕 다운", 0.3, post="lowpass=f=6000"),
            Pad("글리치", f"0.4*sgn(sin(2*PI*(300+400*floor(random(1)*4))*t))*lt(mod(t,0.06),0.03)*{ATK}", 0.6, "lowpass=f=5000"),
            bell(hz("E6"), "딩동", 2.0, 2, 1, 2.0),
            Pad("카운트다운", f"0.4*sin(2*PI*if(lt(t,1.5),880,1760)*t)*(between(t,0,0.15)+between(t,0.5,0.65)+between(t,1,1.15)+between(t,1.5,2.1))*{ATK}", 2.2),
            roll(16, 25, "드럼롤", 2.5, 200, crescendo=True),
            Pad("베이스 드랍", "0.95*sin(2*PI*(70*t-9*t*t))*exp(-0.8*t)*(1-exp(-200*t))", 3.0),
            Pad("심장박동", "0.9*sin(2*PI*55*t)*(gte(t,0)*exp(-14*t)+gte(t,0.28)*0.8*exp(-14*(t-0.28)))", 1.0),
        )),
    ]
    for k in kits:
        assert len(k.pads) in (16, 32), (k.key, len(k.pads))
    return kits


BUILTIN_KITS: dict[str, Kit] = {k.key: k for k in _kits()}


def _level(label: str) -> float:
    """패드 종류별 상대 음량 (킥 = 1)."""
    if any(k in label for k in ("햇", "셰이커", "카바사", "탬버린", "라이드", "크래시", "트라이앵글", "브러시")):
        return 0.42
    if any(k in label for k in ("지직", "빗소리")):
        return 0.3
    if any(k in label for k in ("킥", "808", "베이스", "붐", "임팩트", "드랍")):
        return 1.0
    if any(k in label for k in ("스네어", "클랩", "탐", "콩가", "봉고")):
        return 0.85
    if any(k in label for k in ("림", "클라베", "우드블록", "카우벨", "아고고")):
        return 0.6
    return 0.7


# ====================================================================== 렌더링 / 캐시
class PadBank:
    """키트를 PCM으로 렌더링해 메모리에 보관한다 (모든 서버가 공유)."""

    def __init__(self, ffmpeg: str, user_dir: Path) -> None:
        self.ffmpeg = ffmpeg
        self.user_dir = user_dir
        self._cache: dict[tuple[str, int], bytes] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="padrender")

    # ---- 키트 목록 ----
    def user_kits(self) -> dict[str, list[Path]]:
        out: dict[str, list[Path]] = {}
        try:
            for d in sorted(self.user_dir.iterdir()):
                if d.is_dir():
                    files = sorted(p for p in d.iterdir() if p.suffix.lower() in AUDIO_EXTS and p.is_file())[:MAX_PADS]
                    if files:
                        out[d.name] = files
        except FileNotFoundError:
            pass
        return out

    def catalog(self) -> list[dict]:
        kits = [{"key": k.key, "label": k.label, "emoji": k.emoji, "hue": k.hue, "pads": [p.label for p in k.pads]}
                for k in BUILTIN_KITS.values()]
        for i, (name, files) in enumerate(self.user_kits().items()):
            kits.append({"key": f"user:{name}", "label": name, "emoji": "📁", "hue": (i * 67 + 170) % 360,
                         "pads": [(re.sub(r"^\d+[\s._-]*", "", p.stem) or p.stem)[:24] for p in files]})
        return kits

    # ---- 렌더링 ----
    def _cmd_for(self, kit: str, idx: int) -> list[str]:
        base = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
        tail = ["-t", str(MAX_SEC), "-f", "s16le", "-ar", str(SR), "-ac", "2", "pipe:1"]
        if kit.startswith("user:"):
            files = self.user_kits().get(kit[5:])
            if not files or idx >= len(files):
                raise ValueError("그 패드에는 소리가 없어요.")
            return base + ["-i", str(files[idx]), "-af", "alimiter=limit=0.95:level=0"] + tail
        k = BUILTIN_KITS.get(kit)
        if k is None or not 0 <= idx < len(k.pads):
            raise ValueError("그런 패드가 없어요.")
        p = k.pads[idx]
        expr = p.expr.replace(",", r"\,")
        graph = f"aevalsrc=exprs={expr}:s={SR}:d={p.dur}"
        if p.post:
            graph += "," + p.post
        fade = min(0.03, p.dur / 4)
        graph += f",afade=t=out:st={max(0.0, p.dur - fade):.3f}:d={fade:.3f},volume={p.gain},alimiter=limit=0.95:level=0"
        return base + ["-f", "lavfi", "-i", graph] + tail

    @property
    def pool(self) -> ThreadPoolExecutor:
        return self._pool

    def cached(self, kit: str, idx: int) -> bytes | None:
        with self._lock:
            return self._cache.get((kit, idx))

    def render(self, kit: str, idx: int) -> bytes:
        key = (kit, idx)
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            return hit
        bp = BUILTIN_KITS[kit].pads[idx] if kit in BUILTIN_KITS and 0 <= idx < len(BUILTIN_KITS[kit].pads) else None
        if bp is not None and bp.synth:
            from .instrument import Keyboard   # 순환 import 방지
            data = Keyboard().render_chord(bp.synth[0], list(bp.synth[1]), bp.dur)
        else:
            r = subprocess.run(self._cmd_for(kit, idx), capture_output=True, timeout=20,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode != 0 or not r.stdout:
                raise ValueError(f"패드 소리를 만들지 못했어요: {r.stderr.decode('utf-8', 'replace')[-200:]}")
            data = r.stdout
        if not kit.startswith("user:"):  # 합성음은 피크를 맞추되, 종류별로 크기를 달리 (햇이 킥만큼 크면 시끄러움)
            a = np.frombuffer(data[: len(data) // 2 * 2], np.int16).astype(np.float32)
            peak = float(np.max(np.abs(a))) if a.size else 0.0
            if peak > 0:
                a *= min(6.0, 0.75 * _level(BUILTIN_KITS[kit].pads[idx].label) * 32767 / peak)
                data = np.clip(a, -32768, 32767).astype(np.int16).tobytes()
        pad = (-len(data)) % FRAME_BYTES
        data += b"\x00" * pad
        with self._lock:
            self._cache[key] = data
        return data

    def warm(self, kit: str) -> None:
        """키트 전체를 백그라운드에서 미리 렌더링."""
        n = len(BUILTIN_KITS[kit].pads) if kit in BUILTIN_KITS else len(self.user_kits().get(kit[5:], []))
        for i in range(n):
            if (kit, i) not in self._cache:
                self._pool.submit(self._safe_render, kit, i)

    def _safe_render(self, kit: str, idx: int) -> None:
        try:
            self.render(kit, idx)
        except Exception as e:
            log.warning("패드 렌더 실패 %s/%d: %s", kit, idx, e)

    def clear_synth(self) -> None:
        """악기(건반) 소리로 만든 코드 · 베이스 패드 캐시 비우기 → 다음에 칠 때 실제 녹음 샘플로 새로 만듦."""
        with self._lock:
            for k in [k for k in self._cache if k[0] in BUILTIN_KITS and 0 <= k[1] < len(BUILTIN_KITS[k[0]].pads)
                      and BUILTIN_KITS[k[0]].pads[k[1]].synth]:
                del self._cache[k]

    def clear_user(self) -> None:
        with self._lock:
            for k in [k for k in self._cache if k[0].startswith("user:")]:
                del self._cache[k]


class BufferStream:
    """메모리의 PCM을 프레임 단위로 내보내는 SFX 스트림 (믹서의 sfx 목록에 들어감)."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0
        self.track = None

    def read_frame(self) -> bytes | None:
        if self.pos >= len(self.data):
            return None
        f = self.data[self.pos:self.pos + FRAME_BYTES]
        self.pos += FRAME_BYTES
        return f

    @property
    def finished(self) -> bool:
        return self.pos >= len(self.data)

    def close(self) -> None:
        self.pos = len(self.data)
