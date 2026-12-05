"""DJ 이펙트 / EQ / 속도·피치 → FFmpeg 오디오 필터 체인으로 변환."""
from __future__ import annotations

import math
import re
import subprocess
import os
from dataclasses import asdict, dataclass, field
from typing import Callable

SR = 48000


def _rate(r: float) -> str:
    """샘플레이트를 바꿔 속도+피치를 같이 올리고/내린다 (나이트코어 방식)."""
    return f"aresample={SR},asetrate={int(round(SR * r))},aresample={SR}"


def _lin(a: float, b: float, x: float) -> float:
    return a + (b - a) * x


def _geo(a: float, b: float, x: float) -> float:
    """주파수처럼 곱으로 변하는 값 (a → b, x=0~1, 1 넘으면 더 진하게)."""
    return a * (b / a) ** x


def _fmtn(x: float) -> str:
    return f"{x:.4g}"


@dataclass(frozen=True)
class FxDef:
    key: str
    label: str
    emoji: str
    make: Callable[[float], str]   # 세기(0~2, 1 = 기본) → FFmpeg 필터
    desc: str
    tempo: float = 1.0  # 세기 1일 때 곡 재생 속도에 주는 영향 (위치 계산용)

    @property
    def chain(self) -> str:
        return self.make(1.0)

    def tempo_at(self, a: float) -> float:
        return 1.0 + (self.tempo - 1.0) * a


def _echo(a: float) -> str:
    """보컬에만 메아리: 보컬 대역(250Hz~5kHz)의 가운데 소리(보컬이 보통 가운데)만 따로 떼서 메아리를 만들고,
    원래 노래는 그대로 둔 채 메아리만 더함. (예전: 노래 전체에 140ms 한 번 → 와우처럼 들림)"""
    d = [min(0.9, x * a) for x in (0.6, 0.36, 0.2)]
    return ("acrossover=split=250 5000:order=4th[el][em][eh];[em]asplit[ed][ew];"
            "[ew]stereotools=mlev=1:slev=0.015625,"
            f"aecho=in_gain=0:out_gain=1:delays=260|520|780:decays={_fmtn(d[0])}|{_fmtn(d[1])}|{_fmtn(d[2])}[ex];"
            "[el][ed][eh][ex]amix=inputs=4:normalize=0")


def _karaoke(a: float) -> str:
    """보컬 줄이기: 보컬 대역(150Hz~6kHz)에서만 가운데 소리를 뺌. 저음(베이스 · 킥) · 고음(하이햇)은 그대로.
    (예전: 모든 대역에서 가운데를 빼서, 가운데에 몰린 곡은 노래 전체가 거의 꺼졌음)"""
    m = max(0.015625, 1 - 0.96 * min(1.0, a))
    return (f"acrossover=split=150 6000:order=4th[kl][km][kh];[km]stereotools=mlev={_fmtn(m)}[km2];"
            "[kl][km2][kh]amix=inputs=3:normalize=0")


def _reverb(a: float) -> str:
    d = [0.35, 0.25, 0.18, 0.1]
    return "aecho=0.8:" + _fmtn(min(0.95, 0.6 + 0.25 * a)) + ":35|80|150|260:" + "|".join(_fmtn(min(0.9, x * a)) for x in d)


_FX_LIST = [
    FxDef("bassboost", "베이스 부스트", "🔊", lambda a: f"bass=g={_fmtn(9 * a)}:f=90:w=0.7", "저음을 강하게"),
    FxDef("nightcore", "나이트코어", "🌙", lambda a: _rate(1 + 0.25 * a), "빠르고 높게", tempo=1.25),
    FxDef("vaporwave", "베이퍼웨이브", "🌴", lambda a: _rate(max(0.5, 1 - 0.2 * a)), "느리고 낮게", tempo=0.8),
    FxDef("daycore", "데이코어(슬로우드)", "🐌",
          lambda a: _rate(max(0.5, 1 - 0.1 * a)) + f",aecho=0.8:0.8:40|80:{_fmtn(0.25 * a)}|{_fmtn(0.15 * a)}", "살짝 느리게 + 공간감", tempo=0.9),
    FxDef("8d", "8D 오디오", "🎧", lambda a: f"apulsator=hz={_fmtn(0.08 * max(0.5, a))}:amount={_fmtn(min(1.0, 0.9 * a))}", "소리가 머리 주위를 회전"),
    FxDef("karaoke", "노래방(보컬 줄이기)", "🎤", _karaoke, "보컬 대역의 가운데 소리만 줄임 (베이스 · 드럼은 그대로)"),
    FxDef("echo", "에코", "🗻", _echo, "보컬에만 메아리"),
    FxDef("reverb", "리버브(홀)", "⛪", _reverb, "넓은 공간 울림"),
    FxDef("lofi", "로파이", "📻", lambda a: f"highpass=f={_fmtn(_geo(20, 120, a))},lowpass=f={_fmtn(_geo(16000, 3600, a))},"
          f"acrusher=bits={_fmtn(max(4, 16 - 4 * a))}:mix={_fmtn(min(1.0, 0.3 * a))}:mode=log:aa=1", "먹먹한 빈티지"),
    FxDef("telephone", "전화기", "☎️", lambda a: f"highpass=f={_fmtn(_geo(20, 500, a))},lowpass=f={_fmtn(_geo(18000, 3000, a))}", "전화 통화 음질"),
    FxDef("underwater", "물속", "🌊", lambda a: f"lowpass=f={_fmtn(max(120, _geo(18000, 450, a)))}", "물속에서 듣는 느낌"),
    FxDef("tremolo", "트레몰로", "〰️", lambda a: f"tremolo=f=6:d={_fmtn(min(1.0, 0.6 * a))}", "볼륨 떨림"),
    FxDef("vibrato", "비브라토", "🎻", lambda a: f"vibrato=f=6:d={_fmtn(min(1.0, 0.35 * a))}", "음정 떨림"),
    FxDef("chorus", "코러스", "👥", lambda a: f"chorus=0.6:0.9:50|60:{_fmtn(min(1, 0.4 * a))}|{_fmtn(min(1, 0.32 * a))}:0.25|0.4:2|1.3", "여러 명이 같이"),
    FxDef("phaser", "페이저", "🌀", lambda a: f"aphaser=in_gain=0.6:out_gain=0.8:delay=3:decay={_fmtn(min(0.99, 0.5 * a))}:speed=0.5", "우주선 소리"),
    FxDef("flanger", "플랜저", "✈️", lambda a: f"flanger=delay=2:depth={_fmtn(min(10, 4 * a))}:speed=0.35", "제트기 스윕"),
    FxDef("wide", "스테레오 와이드", "↔️", lambda a: f"extrastereo=m={_fmtn(1 + 1.0 * a)}", "좌우를 넓게"),
    FxDef("mono", "모노", "⏺️", lambda a: "pan=stereo|c0={0}*c0+{1}*c1|c1={1}*c0+{0}*c1".format(_fmtn(1 - 0.5 * min(1, a)), _fmtn(0.5 * min(1, a))), "좌우 합치기"),
    FxDef("crystal", "크리스탈", "💎", lambda a: f"crystalizer=i={_fmtn(2 * a)}", "선명하게"),
    FxDef("distortion", "디스토션", "🔥", lambda a: f"volume={_fmtn(9 * a)}dB,asoftclip=type=atan,volume={_fmtn(-7 * a)}dB", "찌그러진 사운드"),
    FxDef("radio", "라디오", "📡", lambda a: f"highpass=f={_fmtn(_geo(20, 300, a))},lowpass=f={_fmtn(_geo(16000, 4500, a))},"
          f"acompressor=threshold={_fmtn(_geo(1, 0.1, min(1, a)))}:ratio={_fmtn(1 + 5 * min(1.5, a))},volume={_fmtn(3 * a)}dB", "AM 라디오"),
    FxDef("subbass", "서브 우퍼", "📢", lambda a: f"virtualbass=cutoff=200:strength={_fmtn(min(3.0, 2.5 * a))}", "초저역 강조"),
    FxDef("normalize", "음량 평준화", "📏", lambda a: f"dynaudnorm=f=200:g={_fmtn(max(3, round(11 * a) | 1))}", "곡마다 볼륨 맞추기"),
]
FX: dict[str, FxDef] = {f.key: f for f in _FX_LIST}

EQ_BANDS = [31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]

# ---- 저음 강화 3웨이 (스피커처럼 저음 / 보컬 / 고음으로 나눠서 저음만 따로 키우고 따로 누름)
# 저음을 전체 소리에 올리면 마지막 리미터가 저음이 칠 때마다 보컬까지 같이 눌러서 보컬이 찢어짐.
# → 저음 대역 안에서만 키우고 저음 전용 리미터로 누른 뒤 다시 합침. 보컬 대역(약 180Hz~5.6kHz)은 손대지 않음.
XO_LOW = 180      # 저음 | 보컬 경계 (EQ 125칸과 250칸 사이)
XO_HIGH = 5600    # 보컬 | 고음 경계 (EQ 4k칸과 8k칸 사이)
LOW_CEIL = 0.7    # 저음 대역 최대 크기 (전체 0dB 기준 약 -3dB)
LOW_FX = ("bassboost", "subbass")   # 저음 대역 안에서만 거는 이펙트
# 저음을 올린 만큼 보컬 · 고음 대역을 살짝 내려 자리를 비움 (최대 -3dB). 마지막 리미터가 거의 안 걸려서 보컬이 안 흔들림.
# 파이에서 3곡 실측: 가장 센 저음 설정에서 보컬 대역이 이펙트 없을 때 수준으로 깨끗하고, 저음은 예전만큼 도드라짐.
MIDHIGH_PER_DB = 0.35
MIDHIGH_MAX_DB = 3.0
MIDHIGH_DB: float | None = None   # 시험용으로 고정할 때만 (None = 저음을 올린 양에 따라)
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
    amount: dict[str, float] = field(default_factory=dict)   # 이펙트별 세기 (없으면 1 = 기본)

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
        am = d.get("amount") or {}
        st.amount = {k: max(0.0, min(2.0, float(v))) for k, v in am.items() if k in FX and abs(float(v) - 1.0) > 1e-3}
        return st

    def amt(self, key: str) -> float:
        return self.amount.get(key, 1.0)

    def set_amount(self, key: str, a: float) -> None:
        a = max(0.0, min(2.0, float(a)))
        if abs(a - 1.0) < 1e-3:
            self.amount.pop(key, None)
        else:
            self.amount[key] = a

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
            t *= FX[k].tempo_at(self.amt(k))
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
            if FX[k].tempo != 1.0 and self.amt(k) > 1e-3:
                parts.append(FX[k].make(self.amt(k)))
        if abs(self.pitch) > 1e-3:
            r = 2 ** (self.pitch / 12)
            parts.append(_rate(r))
            parts += _atempo_chain(1 / r)
        parts += _atempo_chain(self.speed)
        # 2) 저음 강화가 있으면 3웨이: 저음 대역 안에서만 키우고 누름 (보컬 대역은 그대로)
        low = self._low_chain()
        three_way = low is not None
        if three_way:
            trim = MIDHIGH_DB if MIDHIGH_DB is not None else -min(MIDHIGH_MAX_DB, MIDHIGH_PER_DB * self._low_boost_db())
            trim = round(trim, 1)
            graph = (f"acrossover=split={XO_LOW} {XO_HIGH}:order=4th[xl][xm][xh];"
                     f"[xl]{','.join(low)}[xl2];" +
                     (f"[xm]volume={trim:g}dB[xm2];[xh]volume={trim:g}dB[xh2];[xl2][xm2][xh2]"
                      if trim else "[xl2][xm][xh]") + "amix=inputs=3:normalize=0")
            parts.append(graph)
        # 3) 톤 / EQ (3웨이면 저음 쪽은 위에서 이미 함)
        if self.bass and not three_way:
            parts.append(f"bass=g={self.bass:g}:f=100:w=0.6")
        if self.treble:
            parts.append(f"treble=g={self.treble:g}:f=3500:w=0.6")
        for i, (f, g) in enumerate(zip(EQ_BANDS, self.eq)):
            if g and not (three_way and i < 3):
                parts.append(f"equalizer=f={f}:t=o:w=1:g={g:g}")
        # 4) 이펙트
        for k in self.active:
            if FX[k].tempo == 1.0 and self.amt(k) > 1e-3 and not (three_way and k in LOW_FX):
                parts.append(FX[k].make(self.amt(k)))
        # 5) 사용자 정의
        if self.custom:
            parts.append(self.custom)
        # 6) 클리핑 방지 리미터
        parts.append("alimiter=limit=0.97:level=0")
        return ",".join(parts)

    def _low_boost_db(self) -> float:
        """저음을 대략 몇 dB 올렸는지 (보컬 · 고음을 얼마나 비켜 줄지 정하는 데만 씀)."""
        db = max(0.0, self.bass) + max([0.0] + [g for g in self.eq[:3] if g > 0])
        if "bassboost" in self.active:
            db += 9 * self.amt("bassboost")
        if "subbass" in self.active:
            db += 4 * self.amt("subbass")
        return db

    def _low_chain(self) -> list[str] | None:
        """저음을 올리는 설정(베이스 부스트 · 서브 우퍼 · 베이스 노브 · EQ 31/62/125 올림)이 있으면
        저음 대역 안에서 걸 필터 목록. 없으면 None (예전과 같은 체인)."""
        boost = (self.bass > 0 or any(g > 0 for g in self.eq[:3])
                 or any(k in self.active and self.amt(k) > 1e-3 for k in LOW_FX))
        if not boost:
            return None
        low: list[str] = []
        if self.bass:
            low.append(f"bass=g={self.bass:g}:f=100:w=0.6")
        for f, g in zip(EQ_BANDS[:3], self.eq[:3]):
            if g:
                low.append(f"equalizer=f={f}:t=o:w=1:g={g:g}")
        for k in self.active:
            if k in LOW_FX and self.amt(k) > 1e-3:
                low.append(FX[k].make(self.amt(k)))
        # 저음 전용 리미터: 저음끼리만 눌림 (보컬은 안 흔들림). 저음 파형이 안 찌그러지게 느긋하게
        low.append(f"alimiter=limit={LOW_CEIL}:attack=10:release=150:level=0:latency=1")   # latency=1: 미리보기 지연을 없애 세 대역이 시간이 딱 맞게
        return low

    def describe(self) -> str:
        bits = [f"{FX[k].emoji} {FX[k].label}" + (f" {round(self.amt(k) * 100)}%" if k in self.amount else "") for k in self.active]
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


# 장르별 사운드 프리셋 (이펙트 + EQ 조합). 장르마다 4개 이상.
# EQ 10밴드: 31 62 125 250 500 1k 2k 4k 8k 16k (dB, -12~+12)
_P = EQ_PRESETS
GENRES: list[dict] = [
    {"key": "hiphop", "label": "힙합", "emoji": "🎤", "hue": 28, "scenes": [
        ("hiphop", "🎤", "힙합 기본", {"active": ["subbass"], "eq": _P["bass"], "bass": 3}),
        ("hh-boombap", "🥁", "붐뱁 펀치", {"active": ["normalize"], "eq": [5, 5, 3, 0, -1, 0, 1, 2, 1, 0], "bass": 2}),
        ("hh-oldschool", "📻", "올드스쿨 LP", {"active": ["lofi"], "eq": [3, 3, 2, 1, 0, 0, -1, -2, -3, -4]}),
        ("club", "🕺", "클럽 힙합", {"active": ["bassboost", "wide", "normalize"], "eq": _P["club"]}),
    ]},
    {"key": "trap", "label": "트랩·퐁크", "emoji": "🔥", "hue": 8, "scenes": [
        ("trap-808", "💣", "808 폭격", {"active": ["subbass", "bassboost"], "eq": [8, 7, 3, -1, -2, 0, 0, 2, 3, 3]}),
        ("trap-dark", "🌑", "다크 트랩", {"active": ["reverb"], "eq": [6, 5, 2, 0, -1, -1, 0, 1, 0, -2], "pitch": -1}),
        ("trap-phonk", "🚘", "퐁크 드리프트", {"active": ["distortion", "bassboost"], "eq": [7, 6, 2, 0, -2, 0, 2, 3, 2, 0]}),
        ("trap-rage", "⚡", "레이지", {"active": ["wide", "crystal", "normalize"], "eq": [6, 5, 1, -1, -2, 1, 3, 4, 4, 3], "speed": 1.05}),
    ]},
    {"key": "kpop", "label": "K-POP", "emoji": "💖", "hue": 330, "scenes": [
        ("kpop", "💖", "K-POP 기본", {"active": ["crystal", "wide"], "eq": _P["pop"]}),
        ("kp-vocal", "🎙️", "보컬 강조", {"active": ["normalize"], "eq": _P["vocal"]}),
        ("kp-concert", "🏟️", "콘서트 현장", {"active": ["reverb", "wide", "bassboost"], "eq": [4, 4, 2, 0, 0, 1, 2, 2, 2, 2]}),
        ("spedup", "⏩", "스피드업 챌린지", {"speed": 1.15, "pitch": 2, "active": ["crystal"]}),
    ]},
    {"key": "edm", "label": "EDM", "emoji": "🎆", "hue": 285, "scenes": [
        ("festival", "🎆", "메인 스테이지", {"active": ["bassboost", "wide", "reverb", "normalize"], "eq": _P["edm"]}),
        ("party", "🎉", "파티", {"active": ["nightcore", "bassboost"], "eq": _P["edm"]}),
        ("edm-drop", "💥", "드랍 대기", {"active": ["subbass"], "eq": [8, 7, 2, -2, -3, 0, 1, 3, 5, 5]}),
        ("edm-trance", "🌌", "트랜스 공간감", {"active": ["reverb", "wide", "phaser"], "eq": [3, 2, 0, 0, 0, 1, 2, 3, 4, 4]}),
        ("nightcore8d", "🌙", "나이트코어 8D", {"active": ["nightcore", "8d"]}),
    ]},
    {"key": "house", "label": "하우스", "emoji": "🏠", "hue": 200, "scenes": [
        ("hs-deep", "🌊", "딥 하우스", {"active": ["wide"], "eq": [4, 5, 3, 1, 0, -1, -1, 0, 1, 1], "treble": -3}),
        ("hs-funky", "🎛️", "펑키 하우스", {"active": ["crystal"], "eq": [4, 3, 1, 0, 0, 1, 2, 2, 3, 2]}),
        ("hs-club", "🔊", "클럽 하우스", {"active": ["bassboost", "normalize"], "eq": _P["club"]}),
        ("hs-sunset", "🌇", "선셋 루프탑", {"active": ["reverb", "wide"], "eq": _P["soft"], "treble": -2}),
    ]},
    {"key": "techno", "label": "테크노", "emoji": "⚙️", "hue": 180, "scenes": [
        ("tc-under", "🏚️", "언더그라운드", {"active": ["subbass"], "eq": [7, 6, 3, 0, -2, -2, 0, 1, 2, 1], "bass": 2}),
        ("tc-indus", "🏭", "인더스트리얼", {"active": ["distortion"], "eq": [5, 4, 1, 0, 0, 2, 3, 2, 0, -2]}),
        ("tc-minimal", "➖", "미니멀", {"active": ["normalize", "mono"], "eq": [5, 4, 1, 0, -1, 0, 0, 1, 2, 1]}),
        ("tc-warehouse", "📦", "창고 레이브", {"active": ["reverb", "echo", "bassboost"]}),
    ]},
    {"key": "rock", "label": "록·메탈", "emoji": "🎸", "hue": 0, "scenes": [
        ("rock", "🎸", "록 기본", {"active": ["crystal"], "eq": _P["rock"], "treble": 2}),
        ("rk-stadium", "🏟️", "스타디움 록", {"active": ["reverb", "wide"], "eq": _P["rock"]}),
        ("rk-metal", "🤘", "메탈 하이게인", {"active": ["distortion"], "eq": [4, 3, 0, -2, -3, 0, 3, 4, 3, 1]}),
        ("rk-garage", "🚪", "개러지 록", {"active": ["mono"], "eq": [2, 2, 1, 1, 2, 2, 1, 0, -2, -3]}),
    ]},
    {"key": "jazz", "label": "재즈·블루스", "emoji": "🎷", "hue": 45, "scenes": [
        ("jazzbar", "🎷", "재즈 바", {"active": ["reverb"], "eq": _P["soft"], "treble": -2}),
        ("jz-vinyl", "📀", "빈티지 재즈 LP", {"active": ["lofi", "mono"], "eq": [0, 1, 2, 2, 1, 0, -1, -2, -4, -6]}),
        ("jz-bigband", "🎺", "스윙 빅밴드", {"active": ["wide", "reverb"], "eq": [1, 2, 2, 1, 1, 1, 2, 2, 1, 0]}),
        ("jz-blues", "🥃", "블루스 라운지", {"active": ["reverb"], "eq": [2, 3, 3, 2, 0, -1, 0, 0, -1, -2], "bass": 2}),
    ]},
    {"key": "rnb", "label": "R&B·소울", "emoji": "💜", "hue": 270, "scenes": [
        ("rb-modern", "💜", "모던 R&B", {"active": ["subbass", "wide"], "eq": [5, 4, 2, 0, -1, 0, 1, 1, 2, 2]}),
        ("rb-neosoul", "🌿", "네오소울", {"active": ["chorus"], "eq": [3, 3, 2, 1, 0, 0, 0, -1, -1, -2], "treble": -2}),
        ("rb-slowjam", "🕯️", "슬로우잼", {"active": ["daycore", "reverb", "wide"], "eq": [4, 4, 2, 1, 0, 0, 0, -1, -1, -2]}),
        ("rb-vocal", "✨", "보컬 스포트라이트", {"active": ["crystal"], "eq": _P["vocal"]}),
    ]},
    {"key": "ballad", "label": "발라드·어쿠스틱", "emoji": "🎹", "hue": 160, "scenes": [
        ("bl-emotion", "💧", "감성 발라드", {"active": ["reverb"], "eq": [1, 1, 1, 1, 1, 2, 2, 1, 0, -1]}),
        ("bl-acoustic", "🪕", "어쿠스틱 라이브", {"active": ["crystal"], "eq": [0, 1, 2, 1, 0, 1, 2, 2, 2, 1]}),
        ("dawn", "🥀", "새벽 감성", {"active": ["vaporwave", "reverb", "lofi"]}),
        ("bl-cafe", "☕", "카페 BGM", {"active": ["normalize"], "eq": _P["soft"], "treble": -3}),
    ]},
    {"key": "lofi", "label": "로파이·칠", "emoji": "☁️", "hue": 40, "scenes": [
        ("study", "📚", "공부용 로파이", {"active": ["lofi", "normalize"], "speed": 0.95, "treble": -3}),
        ("chill", "🛋️", "칠", {"active": ["lofi", "reverb"], "speed": 0.95}),
        ("lf-rain", "🌧️", "비 오는 날", {"active": ["lofi", "reverb"], "treble": -5}),
        ("slowed-reverb", "🌫️", "슬로우+리버브", {"active": ["daycore", "reverb"]}),
        ("dream", "☁️", "몽환", {"active": ["chorus", "reverb", "wide"], "treble": -2}),
    ]},
    {"key": "retro", "label": "레트로·시티팝", "emoji": "📼", "hue": 300, "scenes": [
        ("rt-citypop", "🌃", "시티팝 80s", {"active": ["chorus", "wide"], "eq": [2, 3, 2, 0, 0, 1, 2, 3, 2, 1]}),
        ("rt-vapor", "🌴", "베이퍼웨이브", {"active": ["vaporwave", "chorus", "reverb"]}),
        ("rt-tape", "📼", "늘어진 카세트", {"active": ["lofi", "vibrato"]}),
        ("radio", "📡", "옛날 라디오", {"active": ["radio"]}),
        ("vinyl", "📀", "LP판", {"active": ["lofi", "mono"], "eq": _P["soft"]}),
        ("rt-8bit", "👾", "8비트 감성", {"active": ["lofi", "mono"], "eq": [-3, -2, 0, 2, 3, 3, 2, 0, -2, -4]}),
    ]},
    {"key": "latin", "label": "라틴·레게톤", "emoji": "💃", "hue": 15, "scenes": [
        ("lt-reggaeton", "💃", "레게톤 바운스", {"active": ["bassboost"], "eq": [6, 5, 2, 0, -1, 0, 1, 2, 3, 2]}),
        ("lt-party", "🎊", "라틴 파티", {"active": ["wide", "crystal"], "eq": _P["pop"]}),
        ("lt-salsa", "🌶️", "살사 라이브", {"active": ["reverb"], "eq": [1, 2, 2, 1, 0, 1, 2, 3, 2, 1]}),
        ("lt-bossa", "🏖️", "보사노바", {"active": ["reverb"], "eq": _P["soft"], "treble": -2, "speed": 0.97}),
    ]},
    {"key": "classic", "label": "클래식·OST", "emoji": "🎻", "hue": 230, "scenes": [
        ("concert", "🏛️", "콘서트홀", {"active": ["reverb", "wide", "crystal"]}),
        ("cl-cinema", "🎬", "영화관 사운드", {"active": ["subbass", "wide", "reverb"], "eq": [5, 4, 2, 0, 0, 0, 1, 2, 3, 3]}),
        ("cl-piano", "🎹", "피아노 독주", {"active": ["reverb"], "eq": [0, 0, 1, 1, 0, 0, 1, 1, 0, -1]}),
        ("cl-orch", "🎻", "오케스트라 웅장", {"active": ["reverb", "wide", "normalize"], "bass": 2}),
    ]},
    {"key": "mood", "label": "상황별", "emoji": "🎯", "hue": 100, "scenes": [
        ("gym", "💪", "운동할 때", {"active": ["bassboost", "normalize"], "speed": 1.1}),
        ("car", "🚗", "차 안 우퍼", {"active": ["subbass", "bassboost"], "eq": _P["bass"]}),
        ("md-game", "🎮", "게임할 때", {"active": ["bassboost", "wide", "crystal"]}),
        ("md-sleep", "😴", "잠잘 때", {"active": ["lofi", "normalize"], "speed": 0.9, "treble": -6}),
    ]},
    {"key": "fun", "label": "재미", "emoji": "🤪", "hue": 60, "scenes": [
        ("chipmunk", "🐿️", "다람쥐 목소리", {"pitch": 7}),
        ("deep", "🐻", "굵은 목소리", {"pitch": -5, "bass": 3}),
        ("haunted", "👻", "공포 영화", {"active": ["vibrato", "reverb"], "pitch": -3, "speed": 0.95}),
        ("cave", "🕳️", "동굴", {"active": ["echo", "reverb"], "treble": -6}),
        ("space", "🪐", "우주", {"active": ["8d", "phaser", "echo"]}),
        ("fn-karaoke", "🎶", "노래방", {"active": ["karaoke", "reverb"]}),
        ("fn-phone", "☎️", "전화 통화", {"active": ["telephone"]}),
        ("fn-underwater", "🐠", "물속", {"active": ["underwater"]}),
    ]},
]

# 아래 셋은 위 GENRES에서 자동으로 만들어짐
BUILTIN_SCENES: dict[str, dict] = {}   # 키 → 이펙트 상태
SCENE_LABELS: dict[str, str] = {}      # 키 → "이모지 이름"
SCENE_GENRE: dict[str, str] = {}       # 키 → 장르 키
for _g in GENRES:
    for _key, _emoji, _name, _state in _g["scenes"]:
        assert _key not in BUILTIN_SCENES, _key
        BUILTIN_SCENES[_key] = _state
        SCENE_LABELS[_key] = f"{_emoji} {_name}"
        SCENE_GENRE[_key] = _g["key"]
GENRE_LABELS = {g["key"]: f"{g['emoji']} {g['label']}" for g in GENRES}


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
