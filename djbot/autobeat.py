"""자동 비트: 곡 분석(BPM · 첫 박 위치 · 키)으로 노래에 맞는 비트 패턴을 만든다.

드럼은 기본 키트 패드, 베이스와 코드는 가상악기로 곡의 키에 맞춰 렌더링한다.
패턴은 '소리 출처(src)' + 루프 안 위치로 만들어서, 그대로 프리셋으로 저장 / 불러오기도 된다.
"""
from __future__ import annotations

from .deck import NOTE_NAMES
from .launchpad import voicing

# 기본 키트 패드 번호
KICK, SNARE, CLAP, HAT, OHAT, RIM, TOMH, CRASH, SNARE2, SHAKER, RIDE, TOML, COWBELL = 0, 1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13

STYLES = {
    "auto": "자동",
    "house": "하우스 (쿵쿵쿵쿵)",
    "hiphop": "힙합 (붐뱁)",
    "trap": "트랩 (하프타임)",
    "techno": "테크노 (쿵쿵 + 굴러가는 베이스)",
    "disco": "디스코 · 펑크 (옥타브 베이스)",
    "garage": "UK 개러지 (투스텝)",
    "dnb": "드럼앤베이스 (브레이크)",
    "reggaeton": "레게톤 (뎀보)",
    "afro": "아프로비트 (셰이커 · 카우벨)",
    "jersey": "저지 클럽",
    "lofi": "로파이 (느긋한 붐뱁)",
    "rock": "록 (8비트)",
}

# 장조: I V vi IV · 단조: i VI III VII (대중가요에서 제일 흔한 진행)
PROG = {
    False: [(0, ""), (7, ""), (9, "m"), (5, "")],
    True: [(0, "m"), (8, ""), (3, ""), (10, "")],
}
SEVENTH = {"": "maj7", "m": "m7"}


def parse_key(key: str | None) -> tuple[int, bool]:
    """'G#m' → (8, True). 모르면 C장조."""
    if not key:
        return 0, False
    minor = key.endswith("m")
    name = key[:-1] if minor else key
    return (NOTE_NAMES.index(name) if name in NOTE_NAMES else 0), minor


def pick_style(style: str, bpm: float) -> str:
    if style in STYLES and style != "auto":
        return style
    if bpm < 95:
        return "hiphop"
    if bpm <= 135:
        return "house"
    return "trap"


LEVEL = 0.7   # 노래 위에 얹으니 전체를 조금 작게 (드럼 · 베이스 · 코드가 겹쳐도 안 찢어지게)


def _drum(i: int, g: float = 1.0) -> dict:
    return {"kit": "basic", "i": i, "g": round(g * LEVEL, 3)}


def _synth(inst: str, notes: list[int], dur: float, g: float) -> dict:
    return {"inst": inst, "notes": notes, "dur": round(dur, 3), "g": round(g * LEVEL, 3)}


def make_pattern(style: str, key: str | None, bpm: float, bars: int = 4,
                 drums: bool = True, bass: bool = True, chords: bool = True) -> list[tuple[int, dict]]:
    """(16분음표 칸 번호, 소리 출처) 목록. 칸은 0 ~ bars*16-1."""
    root, minor = parse_key(key)
    beat = 60.0 / bpm
    prog = PROG[minor]
    out: list[tuple[int, dict]] = []

    def at(bar: int, steps, src: dict) -> None:
        for s in steps:
            out.append((bar * 16 + s, src))

    for b in range(bars):
        deg, kind = prog[b % len(prog)]
        pc = (root + deg) % 12
        bnote = 36 + pc if pc < 8 else 24 + pc            # 베이스: E1 ~ G2 사이
        croot = 57 + (pc - 9) % 12                         # 코드: A3 ~ G#4 근처에서
        last = b == bars - 1
        if style == "house":
            if drums:
                at(b, (0, 4, 8, 12), _drum(KICK))
                at(b, (4, 12), _drum(CLAP, 0.8))
                at(b, (2, 6, 10, 14), _drum(OHAT, 0.55))
                at(b, range(1, 16, 2), _drum(HAT, 0.35))
                if b == 0:
                    at(b, (0,), _drum(CRASH, 0.45))
            if bass:
                at(b, (2, 6, 10, 14), _synth("bass", [bnote], beat * 0.4, 0.75))
            if chords:
                at(b, (0,), _synth("pad", voicing(croot, kind), beat * 3.8, 0.4))
        elif style == "hiphop":
            if drums:
                at(b, (0, 10) if b % 2 == 0 else (0, 3, 7, 10), _drum(KICK))
                at(b, (4, 12), _drum(SNARE, 0.85))
                at(b, range(0, 16, 2), _drum(HAT, 0.45))
                if last:
                    at(b, (14,), _drum(OHAT, 0.5))
            if bass:
                at(b, (0,), _synth("808", [bnote], beat * 1.5, 0.8))
                at(b, (10,), _synth("808", [bnote], beat * 1.0, 0.7))
            if chords:
                at(b, (0,), _synth("epiano", voicing(croot, SEVENTH[kind]), beat * 3.5, 0.45))
        elif style == "techno":
            if drums:
                at(b, (0, 4, 8, 12), _drum(KICK))
                at(b, (2, 6, 10, 14), _drum(OHAT, 0.5))
                at(b, (1, 3, 5, 7, 9, 11, 13, 15), _drum(HAT, 0.25))
                at(b, (4, 12), _drum(CLAP, 0.45))
                if b % 2 == 1:
                    at(b, (7, 15), _drum(RIM, 0.35))
            if bass:
                at(b, (2, 3, 6, 7, 10, 11, 14, 15), _synth("bass", [bnote], beat * 0.2, 0.55))
            if chords:
                at(b, (0,), _synth("pad", voicing(croot, kind), beat * 3.8, 0.25))
        elif style == "disco":
            if drums:
                at(b, (0, 4, 8, 12), _drum(KICK))
                at(b, (4, 12), _drum(SNARE, 0.8))
                at(b, (2, 6, 10, 14), _drum(OHAT, 0.5))
                at(b, (1, 3, 5, 7, 9, 11, 13, 15), _drum(HAT, 0.3))
                if b == 0:
                    at(b, (0,), _drum(CRASH, 0.4))
            if bass:   # 옥타브로 통통 튀는 베이스
                at(b, (0, 4, 8, 12), _synth("bass", [bnote], beat * 0.4, 0.6))
                at(b, (2, 6, 10, 14), _synth("bass", [bnote + 12], beat * 0.4, 0.5))
            if chords:
                at(b, (6, 14), _synth("epiano", voicing(croot, SEVENTH[kind]), beat * 0.45, 0.35))
        elif style == "garage":
            if drums:
                at(b, (0, 10) if b % 2 == 0 else (0, 7, 10), _drum(KICK))
                at(b, (4, 12), _drum(CLAP, 0.8))
                at(b, (2, 6, 10, 14), _drum(OHAT, 0.4))
                at(b, (3, 7, 11, 15), _drum(HAT, 0.3))
                at(b, range(1, 16, 2), _drum(SHAKER, 0.2))
            if bass:
                at(b, (0,), _synth("bass", [bnote], beat * 0.6, 0.6))
                at(b, (3, 6, 10), _synth("bass", [bnote], beat * 0.3, 0.5))
            if chords:   # 개러지 오르간 스탭
                at(b, (6, 14), _synth("organ", voicing(croot, SEVENTH[kind]), beat * 0.4, 0.3))
        elif style == "dnb":
            if drums:
                at(b, (0, 10), _drum(KICK))
                at(b, (4, 12), _drum(SNARE, 0.9))
                at(b, range(0, 16, 2), _drum(HAT, 0.4))
                if b % 2 == 1:
                    at(b, (7, 9), _drum(SNARE2, 0.25))   # 고스트 노트
                    at(b, (15,), _drum(OHAT, 0.4))
            if bass:
                at(b, (0,), _synth("808", [bnote], beat * 2.5, 0.8))
                at(b, (10,), _synth("808", [bnote], beat * 1.2, 0.65))
            if chords:
                at(b, (0,), _synth("pad", voicing(croot, kind), beat * 3.8, 0.3))
        elif style == "reggaeton":
            if drums:
                at(b, (0, 4, 8, 12), _drum(KICK))
                at(b, (3, 6, 11, 14), _drum(SNARE, 0.7))   # 뎀보 리듬
                at(b, range(0, 16, 2), _drum(HAT, 0.3))
            if bass:
                at(b, (0, 8), _synth("808", [bnote], beat * 1.5, 0.75))
            if chords:
                at(b, (0, 3, 6), _synth("pluck", voicing(croot, kind), beat * 0.5, 0.3))
        elif style == "afro":
            if drums:
                at(b, (0, 7, 10) if b % 2 == 0 else (0, 3, 7, 10), _drum(KICK))
                at(b, (4, 12), _drum(CLAP, 0.5))
                at(b, (2, 5, 10, 13), _drum(RIM, 0.45))
                at(b, range(16), _drum(SHAKER, 0.25))
                at(b, (0, 6, 12), _drum(COWBELL, 0.25))
            if bass:
                at(b, (0,), _synth("bass", [bnote], beat * 0.8, 0.6))
                at(b, (3,), _synth("bass", [bnote], beat * 0.4, 0.5))
                at(b, (7, 10), _synth("bass", [bnote + 7 if bnote + 7 < 48 else bnote - 5], beat * 0.6, 0.5))
            if chords:
                at(b, (2, 6, 11), _synth("marimba", voicing(croot + 12, kind), beat * 0.4, 0.3))
        elif style == "jersey":
            if drums:
                at(b, (0, 4, 8, 11, 14), _drum(KICK))
                at(b, (4, 12), _drum(CLAP, 0.75))
                at(b, range(0, 16, 2), _drum(HAT, 0.3))
                if b % 2 == 1:
                    at(b, (13, 15), _drum(TOMH, 0.4))
            if bass:
                at(b, (0,), _synth("808", [bnote], beat * 1.0, 0.75))
            if chords:
                at(b, (0,), _synth("pad", voicing(croot, kind), beat * 3.8, 0.3))
        elif style == "lofi":
            if drums:
                at(b, (0, 7, 10) if b % 2 == 0 else (0, 10), _drum(KICK, 0.8))
                at(b, (4, 12), _drum(RIM, 0.6))
                at(b, (12,), _drum(SNARE2, 0.35))
                at(b, range(0, 16, 2), _drum(HAT, 0.22))
                at(b, (6, 14), _drum(SHAKER, 0.2))
            if bass:
                at(b, (0,), _synth("bass", [bnote], beat * 1.5, 0.5))
                at(b, (10,), _synth("bass", [bnote], beat * 1.0, 0.45))
            if chords:
                at(b, (0,), _synth("epiano", voicing(croot, SEVENTH[kind]), beat * 3.8, 0.4))
        elif style == "rock":
            if drums:
                at(b, (0, 8) if b % 2 == 0 else (0, 8, 10), _drum(KICK))
                at(b, (4, 12), _drum(SNARE, 0.9))
                at(b, range(0, 16, 2), _drum(HAT, 0.4) if not last else _drum(RIDE, 0.35))
                if b == 0:
                    at(b, (0,), _drum(CRASH, 0.5))
                if last:
                    at(b, (13,), _drum(TOMH, 0.6))
                    at(b, (14, 15), _drum(TOML, 0.6))
            if bass:
                at(b, range(0, 16, 2), _synth("bass", [bnote], beat * 0.45, 0.55))
            if chords:
                at(b, (0,), _synth("organ", [croot, croot + 7, croot + 12], beat * 3.8, 0.22))
        else:  # trap: 스네어(클랩)가 3박에만 → 반으로 느린 느낌
            if drums:
                at(b, (0, 10) if b % 2 == 0 else (0, 6, 11), _drum(KICK))
                at(b, (8,), _drum(CLAP, 0.9))
                at(b, range(0, 16, 2), _drum(HAT, 0.4))
                if b % 2 == 1:
                    at(b, (13, 15), _drum(HAT, 0.3))      # 햇 롤
            if bass:
                at(b, (0,), _synth("808", [bnote], beat * 2.0, 0.85))
                at(b, (10,), _synth("808", [bnote], beat * 1.2, 0.7))
            if chords:
                at(b, (0,), _synth("pad", voicing(croot, kind), beat * 3.8, 0.35))
    return out
