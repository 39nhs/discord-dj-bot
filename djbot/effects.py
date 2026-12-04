"""DJ 이펙트 / EQ / 속도·피치 → FFmpeg 오디오 필터 체인으로 변환."""
from __future__ import annotations

import math
import re
import subprocess
import os
from dataclasses import asdict, dataclass, field

SR = 48000


def _rate(r: float) -> str:
    """샘플레이트를 바꿔 속도+피치를 같이 올리고/내린다 (나이트코어 방식)."""
    return f"aresample={SR},asetrate={int(round(SR * r))},aresample={SR}"


@dataclass(frozen=True)
class FxDef:
    key: str
    label: str
    emoji: str
    chain: str
    desc: str
    tempo: float = 1.0  # 곡 재생 속도에 주는 영향 (위치 계산용)


_FX_LIST = [
    FxDef("bassboost", "베이스 부스트", "🔊", "bass=g=9:f=90:w=0.7", "저음을 강하게"),
    FxDef("nightcore", "나이트코어", "🌙", _rate(1.25), "빠르고 높게", tempo=1.25),
    FxDef("vaporwave", "베이퍼웨이브", "🌴", _rate(0.8), "느리고 낮게", tempo=0.8),
    FxDef("daycore", "데이코어(슬로우드)", "🐌", _rate(0.9) + ",aecho=0.8:0.8:40|80:0.25|0.15", "살짝 느리게 + 공간감", tempo=0.9),
    FxDef("8d", "8D 오디오", "🎧", "apulsator=hz=0.08:amount=0.9", "소리가 머리 주위를 회전"),
    FxDef("karaoke", "노래방(보컬 줄이기)", "🎤", "stereotools=mlev=0.04", "가운데 보컬을 줄임"),
    FxDef("echo", "에코", "🗻", "aecho=0.8:0.88:140:0.35", "메아리"),
    FxDef("reverb", "리버브(홀)", "⛪", "aecho=0.8:0.85:35|80|150|260:0.35|0.25|0.18|0.1", "넓은 공간 울림"),
    FxDef("lofi", "로파이", "📻", "highpass=f=120,lowpass=f=3600,acrusher=bits=12:mix=0.3:mode=log:aa=1", "먹먹한 빈티지"),
    FxDef("telephone", "전화기", "☎️", "highpass=f=500,lowpass=f=3000", "전화 통화 음질"),
    FxDef("underwater", "물속", "🌊", "lowpass=f=450", "물속에서 듣는 느낌"),
    FxDef("tremolo", "트레몰로", "〰️", "tremolo=f=6:d=0.6", "볼륨 떨림"),
    FxDef("vibrato", "비브라토", "🎻", "vibrato=f=6:d=0.35", "음정 떨림"),
    FxDef("chorus", "코러스", "👥", "chorus=0.6:0.9:50|60:0.4|0.32:0.25|0.4:2|1.3", "여러 명이 같이"),
    FxDef("phaser", "페이저", "🌀", "aphaser=in_gain=0.6:out_gain=0.8:delay=3:decay=0.5:speed=0.5", "우주선 소리"),
    FxDef("flanger", "플랜저", "✈️", "flanger=delay=2:depth=4:speed=0.35", "제트기 스윕"),
    FxDef("wide", "스테레오 와이드", "↔️", "extrastereo=m=2.0", "좌우를 넓게"),
    FxDef("mono", "모노", "⏺️", "pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0+0.5*c1", "좌우 합치기"),
    FxDef("crystal", "크리스탈", "💎", "crystalizer=i=2", "선명하게"),
    FxDef("distortion", "디스토션", "🔥", "volume=9dB,asoftclip=type=atan,volume=-7dB", "찌그러진 사운드"),
    FxDef("radio", "라디오", "📡", "highpass=f=300,lowpass=f=4500,acompressor=threshold=0.1:ratio=6,volume=3dB", "AM 라디오"),
    FxDef("subbass", "서브 우퍼", "📢", "virtualbass=cutoff=200:strength=2.5", "초저역 강조"),
    FxDef("normalize", "음량 평준화", "📏", "dynaudnorm=f=200:g=11", "곡마다 볼륨 맞추기"),
]
FX: dict[str, FxDef] = {f.key: f for f in _FX_LIST}

EQ_BANDS = [31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]
EQ_LABELS = ["31Hz", "62Hz", "125Hz", "250Hz", "500Hz", "1kHz", "2kHz", "4kHz", "8kHz", "16kHz"]

EQ_PRESETS: dict[str, list[float]] = {
    "flat": [0] * 10,
    "bass": [6, 5, 4, 2, 0, 0, 0, 0, 0, 0],
    "club": [5, 4, 2, 0, -1, -1, 0, 2, 3, 3],
    "vocal": [-2, -2, -1, 1, 3, 4, 4, 2, 0, -1],
    "rock": [4, 3, 1, -1, -2, -1, 1, 3, 4, 4],
    "pop": [-1, 1, 3, 4, 3, 0, -1, -1, 1, 2],
    "edm": [6, 5, 1, 0, -2, 1, 1, 3, 5, 5],
    "soft": [0, 0, 1, 1, 1, 0, -1, -2, -3, -4],
    "treble": [0, 0, 0, 0, 0, 1, 2, 4, 5, 6],
}

# 커스텀 필터에 허용되는 FFmpeg 오디오 필터 (파일/네트워크 접근 가능한 필터는 제외)
ALLOWED_CUSTOM = {
    "acompressor", "acrusher", "adelay", "aecho", "aexciter", "afftdn", "agate", "alimiter", "allpass",
    "anlmdn", "aphaser", "apulsator", "aresample", "asetrate", "asoftclip", "atempo", "bandpass",
    "bandreject", "bass", "biquad", "chorus", "compand", "crossfeed", "crystalizer", "deesser",
    "dynaudnorm", "earwax", "equalizer", "extrastereo", "firequalizer", "flanger", "haas", "highpass",
    "highshelf", "lowpass", "lowshelf", "pan", "rubberband", "speechnorm", "stereotools", "stereowiden",
    "superequalizer", "treble", "tremolo", "vibrato", "virtualbass", "volume",
}

_NAME_RE = re.compile(r"^[a-z0-9_]+$")


def validate_custom_chain(chain: str) -> str:
    """사용자 정의 필터 체인 검사. 문제가 있으면 ValueError."""
    chain = chain.strip().strip(",")
    if not chain:
        return ""
    if len(chain) > 400:
        raise ValueError("필터가 너무 깁니다 (최대 400자).")
    if any(ch in chain for ch in "[];'\"\\\n\r`"):
        raise ValueError("`[ ] ; ' \" \\` 같은 문자는 쓸 수 없어요. `필터=옵션,필터=옵션` 형태로만 써주세요.")
    for part in chain.split(","):
        name = part.split("=", 1)[0].strip()
        if not _NAME_RE.match(name):
            raise ValueError(f"잘못된 필터 이름: `{name}`")
        if name not in ALLOWED_CUSTOM:
            raise ValueError(f"`{name}` 필터는 허용되지 않아요.")
    return chain


def test_chain_with_ffmpeg(ffmpeg: str, chain: str) -> str | None:
    """FFmpeg로 실제 필터가 동작하는지 0.2초짜리 무음으로 시험. 실패 시 에러 문자열 반환."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        p = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
             f"anullsrc=r={SR}:cl=stereo", "-t", "0.2", "-af", chain, "-f", "null", "-"],
            capture_output=True, timeout=10, creationflags=flags,
        )
    except subprocess.TimeoutExpired:
        return "FFmpeg 응답 없음"
    if p.returncode != 0:
        err = p.stderr.decode(errors="ignore").strip().splitlines()
        return (err[-1] if err else "알 수 없는 오류")[:300]
    return None


def _atempo_chain(t: float) -> list[str]:
    out = []
    while t > 2.0:
        out.append("atempo=2.0")
        t /= 2.0
    while t < 0.5:
        out.append("atempo=0.5")
        t /= 0.5
    if abs(t - 1.0) > 1e-3:
        out.append(f"atempo={t:.4f}")
    return out


@dataclass
class EffectState:
    active: list[str] = field(default_factory=list)  # 켜진 이펙트 키 (켠 순서)
    speed: float = 1.0      # 템포만 (피치 유지)
    pitch: float = 0.0      # 반음 단위 (템포 유지)
    eq: list[float] = field(default_factory=lambda: [0.0] * 10)
    bass: float = 0.0       # dB
    treble: float = 0.0     # dB
    custom: str = ""        # 사용자 정의 필터 체인

    # ---- 직렬화 ----
    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "EffectState":
        st = cls()
        st.active = [k for k in d.get("active", []) if k in FX]
        st.speed = float(d.get("speed", 1.0))
        st.pitch = float(d.get("pitch", 0.0))
        eq = list(d.get("eq", [0.0] * 10))[:10]
        st.eq = [float(x) for x in eq] + [0.0] * (10 - len(eq))
        st.bass = float(d.get("bass", 0.0))
        st.treble = float(d.get("treble", 0.0))
        st.custom = str(d.get("custom", ""))
        return st

    def copy(self) -> "EffectState":
        return EffectState.from_dict(self.to_dict())

    def reset(self) -> None:
        self.__init__()

    # ---- 상태 ----
    def is_default(self) -> bool:
        return (not self.active and abs(self.speed - 1) < 1e-3 and abs(self.pitch) < 1e-3
                and not any(self.eq) and not self.bass and not self.treble and not self.custom)

    def tempo(self) -> float:
        """원곡 대비 재생 속도 배율 (진행바/탐색 계산용)."""
        t = self.speed
        for k in self.active:
            t *= FX[k].tempo
        return t

    def toggle(self, key: str) -> bool:
        if key in self.active:
            self.active.remove(key)
            return False
        # 속도를 바꾸는 이펙트는 서로 배타적
        if FX[key].tempo != 1.0:
            self.active = [k for k in self.active if FX[k].tempo == 1.0]
        self.active.append(key)
        return True

    def set_active(self, keys: list[str]) -> None:
        keys = [k for k in keys if k in FX]
        rate_fx = [k for k in keys if FX[k].tempo != 1.0]
        if len(rate_fx) > 1:  # 마지막으로 고른 것만 유지
            keys = [k for k in keys if FX[k].tempo == 1.0] + [rate_fx[-1]]
        self.active = keys

    def build(self) -> str | None:
        """FFmpeg -af 체인. 아무 효과가 없으면 None."""
        if self.is_default():
            return None
        parts: list[str] = []
        # 1) 속도/피치 계열 먼저
        for k in self.active:
            if FX[k].tempo != 1.0:
                parts.append(FX[k].chain)
        if abs(self.pitch) > 1e-3:
            r = 2 ** (self.pitch / 12)
            parts.append(_rate(r))
            parts += _atempo_chain(1 / r)
        parts += _atempo_chain(self.speed)
        # 2) 톤 / EQ
        if self.bass:
            parts.append(f"bass=g={self.bass:g}:f=100:w=0.6")
        if self.treble:
            parts.append(f"treble=g={self.treble:g}:f=3500:w=0.6")
        for f, g in zip(EQ_BANDS, self.eq):
            if g:
                parts.append(f"equalizer=f={f}:t=o:w=1:g={g:g}")
        # 3) 이펙트
        for k in self.active:
            if FX[k].tempo == 1.0:
                parts.append(FX[k].chain)
        # 4) 사용자 정의
        if self.custom:
            parts.append(self.custom)
        # 5) 클리핑 방지 리미터
        parts.append("alimiter=limit=0.97:level=0")
        return ",".join(parts)

    def describe(self) -> str:
        bits = [f"{FX[k].emoji} {FX[k].label}" for k in self.active]
        if abs(self.speed - 1) > 1e-3:
            bits.append(f"⏩ 속도 {self.speed:.2f}x")
        if abs(self.pitch) > 1e-3:
            bits.append(f"🎼 피치 {self.pitch:+g}")
        if self.bass:
            bits.append(f"🥁 베이스 {self.bass:+g}dB")
        if self.treble:
            bits.append(f"✨ 트레블 {self.treble:+g}dB")
        if any(self.eq):
            bits.append("🎚️ EQ " + " ".join(f"{int(g):+d}" if g else "0" for g in self.eq))
        if self.custom:
            bits.append(f"🛠️ `{self.custom[:60]}`")
        return " · ".join(bits) if bits else "없음"


# 원클릭 DJ 씬 (이펙트 + EQ 조합)
BUILTIN_SCENES: dict[str, dict] = {
    "club": {"active": ["bassboost", "wide", "normalize"], "eq": EQ_PRESETS["club"]},
    "party": {"active": ["nightcore", "bassboost"], "eq": EQ_PRESETS["edm"]},
    "chill": {"active": ["lofi", "reverb"], "speed": 0.95},
    "slowed-reverb": {"active": ["daycore", "reverb"]},
    "concert": {"active": ["reverb", "wide", "crystal"]},
    "car": {"active": ["subbass", "bassboost"], "eq": EQ_PRESETS["bass"]},
    "space": {"active": ["8d", "phaser", "echo"]},
    "radio": {"active": ["radio"]},
    "hiphop": {"active": ["subbass"], "eq": EQ_PRESETS["bass"], "bass": 3},
    "kpop": {"active": ["crystal", "wide"], "eq": EQ_PRESETS["pop"]},
    "rock": {"active": ["crystal"], "eq": EQ_PRESETS["rock"], "treble": 2},
    "jazzbar": {"active": ["reverb"], "eq": EQ_PRESETS["soft"], "treble": -2},
    "festival": {"active": ["bassboost", "wide", "reverb", "normalize"], "eq": EQ_PRESETS["edm"]},
    "dawn": {"active": ["vaporwave", "reverb", "lofi"]},
    "nightcore8d": {"active": ["nightcore", "8d"]},
    "spedup": {"speed": 1.15, "pitch": 2},
    "dream": {"active": ["chorus", "reverb", "wide"], "treble": -2},
    "cave": {"active": ["echo", "reverb"], "treble": -6},
    "vinyl": {"active": ["lofi", "mono"], "eq": EQ_PRESETS["soft"]},
    "chipmunk": {"pitch": 7},
    "deep": {"pitch": -5, "bass": 3},
    "haunted": {"active": ["vibrato", "reverb"], "pitch": -3, "speed": 0.95},
    "gym": {"active": ["bassboost", "normalize"], "speed": 1.1},
    "study": {"active": ["lofi", "normalize"], "speed": 0.95, "treble": -3},
}

SCENE_LABELS = {
    "club": "🕺 클럽",
    "party": "🎉 파티",
    "chill": "☕ 칠",
    "slowed-reverb": "🌫️ 슬로우+리버브",
    "concert": "🏟️ 콘서트홀",
    "car": "🚗 차 안 우퍼",
    "space": "🪐 우주",
    "radio": "📡 옛날 라디오",
    "hiphop": "🎤 힙합",
    "kpop": "💖 K-POP",
    "rock": "🎸 록",
    "jazzbar": "🎷 재즈 바",
    "festival": "🎆 페스티벌",
    "dawn": "🥀 새벽 감성",
    "nightcore8d": "🌙 나이트코어 8D",
    "spedup": "⚡ 스피드업",
    "dream": "☁️ 몽환",
    "cave": "🕳️ 동굴",
    "vinyl": "📀 LP판",
    "chipmunk": "🐿️ 다람쥐 목소리",
    "deep": "🐻 굵은 목소리",
    "haunted": "👻 공포 영화",
    "gym": "💪 운동할 때",
    "study": "📚 공부할 때",
}


def fmt_time(sec: float | None) -> str:
    if sec is None or math.isnan(sec):
        return "LIVE"
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_time(text: str, current: float = 0.0) -> float:
    """'1:23', '83', '+10', '-15', '1:02:03' → 초."""
    t = text.strip()
    rel = 0
    if t[:1] in "+-":
        rel = 1 if t[0] == "+" else -1
        t = t[1:]
    parts = t.split(":")
    if not all(p.strip().replace(".", "", 1).isdigit() for p in parts) or len(parts) > 3:
        raise ValueError("시간 형식은 `1:23`, `83`, `+10`, `-15` 처럼 써주세요.")
    sec = 0.0
    for p in parts:
        sec = sec * 60 + float(p)
    return max(0.0, current + rel * sec) if rel else sec
