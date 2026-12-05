"""샘플 악기: 실제 악기를 녹음한 무료 샘플(SFZ 형식)로 건반을 친다.

- SFZ 의 음 범위 · 세기 범위 · 기준음 · 튜닝 · 볼륨 · 반복 구간 · 라운드 로빈 · 뗄 때 소리(release)를 읽는다.
- 샘플은 처음 한 번만 ffmpeg 로 48kHz 로 풀어서 .npy 캐시로 저장하고, 그다음부터는 메모리 매핑으로 쓴다
  (큰 피아노도 램을 거의 안 씀 · 파이 디스크 캐시가 알아서 올려 둠).
- 샘플 폴더가 없으면(다른 컴퓨터 등) 아무것도 안 하고, 건반은 예전 합성음을 쓴다.

악기 샘플 (sfx/instruments/, 저장소에는 안 올림 · 라이선스는 README 참고):
  피아노 Salamander Grand Piano (CC-BY 3.0) · 일렉 피아노 Greg Sullivan E-Pianos (CC-BY 3.0)
  오르간 · 베이스 · 하프 FreePats (CC0) · 스트링 · 브라스 · 글로켄슈필 · 마림바 VSCO 2 CE (CC0)
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .audio import FRAME_SAMPLES, SAMPLE_RATE

log = logging.getLogger(__name__)
SR = SAMPLE_RATE

_NOTE = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}
_NOTE_RE = re.compile(r"^([a-gA-G])([#b]?)(-?\d+)$")


def note_num(v: str | int | None, default: int | None = None) -> int | None:
    """SFZ 음 표기 → MIDI 번호 ('c4' = 60, 'a#3' = 58, '61' = 61)."""
    if v is None:
        return default
    s = str(v).strip()
    try:
        return int(float(s))
    except ValueError:
        pass
    m = _NOTE_RE.match(s)
    if not m:
        return default
    n = _NOTE[m.group(1).lower()] + (1 if m.group(2) == "#" else -1 if m.group(2) == "b" else 0)
    return n + (int(m.group(3)) + 1) * 12


# ---------------------------------------------------------------- SFZ 읽기
@dataclass
class Region:
    sample: Path
    lokey: int = 0
    hikey: int = 127
    center: int = 60
    lovel: int = 1
    hivel: int = 127
    tune: float = 0.0          # 센트
    transpose: int = 0
    volume: float = 0.0        # dB
    veltrack: float = 100.0    # %
    trigger: str = "attack"
    seq_length: int = 1
    seq_position: int = 1
    lorand: float = 0.0
    hirand: float = 1.0
    offset: int = 0            # 원본 샘플 단위
    loop_mode: str = ""
    loop_start: int | None = None
    loop_end: int | None = None
    attack: float | None = None
    release: float | None = None
    keytrack: float = 100.0    # 반음당 센트 (0 = 음 높이 안 바꿈: 해머 소리 등)
    rt_decay: float = 0.0      # 뗄 때 소리: 누르고 있던 초당 이만큼 dB 작게


_TOKEN = re.compile(r"<(\w+)>|(?:(?<=\s)|^)([A-Za-z0-9_]+)=", re.M)


def _read_sfz_text(path: Path, defines: dict[str, str], depth: int = 0) -> str:
    text = path.read_text(encoding="utf-8", errors="ignore")
    text = re.sub(r"//[^\n]*", "", text)
    out = []
    for line in text.splitlines():
        s = line.strip()
        m = re.match(r'#define\s+(\$\w+)\s+(.+)', s)
        if m:
            defines[m.group(1)] = m.group(2).strip()
            continue
        m = re.match(r'#include\s+"([^"]+)"', s)
        if m and depth < 4:
            inc = path.parent / m.group(1).replace("\\", "/")
            if inc.exists():
                out.append(_read_sfz_text(inc, defines, depth + 1))
            continue
        for k in sorted(defines, key=len, reverse=True):
            line = line.replace(k, defines[k])
        out.append(line)
    return "\n".join(out)


def parse_sfz(path: Path) -> list[Region]:
    text = _read_sfz_text(path, {})
    marks = list(_TOKEN.finditer(text))
    control: dict[str, str] = {}
    levels = {"global": {}, "master": {}, "group": {}}
    regions: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    section = None
    for i, m in enumerate(marks):
        if m.group(1):
            section = m.group(1).lower()
            if section == "region":   # 이 영역이 시작될 때의 global · master · group 값을 물려받음
                cur = {"_inherit": json.dumps({**levels["global"], **levels["master"], **levels["group"]})}
                regions.append(cur)
            else:
                cur = None
                if section in levels:
                    levels[section] = {}
                    if section == "global":
                        levels["master"], levels["group"] = {}, {}
                    elif section == "master":
                        levels["group"] = {}
            continue
        key = m.group(2).lower()
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        val = text[m.end():end].strip()
        if section == "control":
            control[key] = val
        elif section == "region" and cur is not None:
            cur[key] = val
        elif section in levels:
            levels[section][key] = val
    base = path.parent
    dpath = control.get("default_path", "").replace("\\", "/")
    note_off = int(float(control.get("note_offset", 0) or 0)) + 12 * int(float(control.get("octave_offset", 0) or 0))
    out: list[Region] = []
    for r in regions:
        o = {**json.loads(r.pop("_inherit", "{}")), **r}
        smp = o.get("sample")
        if not smp:
            continue
        if any(k.startswith(("on_locc", "on_hicc")) for k in o):
            continue   # 페달(CC) 로만 나는 소리 (페달 밟는 소리 등) → 건반에는 안 씀
        sp = (base / dpath / smp.replace("\\", "/")).resolve() if dpath else (base / smp.replace("\\", "/")).resolve()
        key = note_num(o.get("key"))
        lo = note_num(o.get("lokey"), key if key is not None else 0)
        hi = note_num(o.get("hikey"), key if key is not None else 127)
        center = note_num(o.get("pitch_keycenter"), key if key is not None else 60)
        if hi is not None and hi < 0:
            continue

        def f(name: str, d: float) -> float:
            try:
                return float(o.get(name, d))
            except (TypeError, ValueError):
                return d

        def opt(name: str) -> float | None:
            return f(name, -1.0) if name in o else None
        out.append(Region(
            sample=sp, lokey=lo + note_off, hikey=hi + note_off, center=center + note_off,
            lovel=int(f("lovel", 1)), hivel=int(f("hivel", 127)), tune=f("tune", 0), transpose=int(f("transpose", 0)),
            volume=f("volume", 0), veltrack=f("amp_veltrack", 100), trigger=o.get("trigger", "attack").lower(),
            seq_length=int(f("seq_length", 1)), seq_position=int(f("seq_position", 1)),
            lorand=f("lorand", 0), hirand=f("hirand", 1), offset=int(f("offset", 0)),
            loop_mode=o.get("loop_mode", "").lower(),
            loop_start=int(f("loop_start", 0)) if "loop_start" in o else None,
            loop_end=int(f("loop_end", 0)) if "loop_end" in o else None,
            attack=opt("ampeg_attack"), release=opt("ampeg_release"),
            keytrack=f("pitch_keytrack", 100), rt_decay=f("rt_decay", 0),
        ))
    return out


# ---------------------------------------------------------------- 샘플 캐시
def _find_ci(p: Path) -> Path | None:
    """윈도우에서 만든 SFZ 는 대소문자가 안 맞는 경우가 있어서 대소문자 무시하고 찾음."""
    if p.exists():
        return p
    cur = Path(p.anchor)
    for part in p.parts[1:]:
        nxt = cur / part
        if not nxt.exists():
            try:
                low = part.lower()
                nxt = next((c for c in cur.iterdir() if c.name.lower() == low), None)
            except OSError:
                return None
            if nxt is None:
                return None
        cur = nxt
    return cur


@dataclass
class Sample:
    data: np.ndarray      # int16 (n, 2), 48kHz
    scale: float          # 원본 샘플 위치 → 48kHz 위치 (반복 구간 · offset 변환)


class SampleCache:
    def __init__(self, ffmpeg: str, cache_dir: Path) -> None:
        self.ffmpeg = ffmpeg
        self.dir = cache_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self._mem: dict[str, Sample] = {}

    def get(self, path: Path, max_sec: float) -> Sample | None:
        real = _find_ci(path)
        if real is None:
            return None
        st = real.stat()
        key = hashlib.sha1(f"{real}|{st.st_size}|{int(st.st_mtime)}|{max_sec}".encode()).hexdigest()[:20]
        s = self._mem.get(key)
        if s is not None:
            return s
        npy, meta = self.dir / f"{key}.npy", self.dir / f"{key}.json"
        if not (npy.exists() and meta.exists()):
            if not self._decode(real, max_sec, npy, meta):
                return None
        try:
            data = np.load(npy, mmap_mode="r")
            scale = float(json.loads(meta.read_text())["scale"])
        except Exception:
            return None
        s = Sample(data, scale)
        self._mem[key] = s
        return s

    def _decode(self, src: Path, max_sec: float, npy: Path, meta: Path) -> bool:
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            pr = subprocess.run([self.ffmpeg.replace("ffmpeg", "ffprobe") if "ffmpeg" in self.ffmpeg else "ffprobe",
                                 "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=sample_rate",
                                 "-of", "csv=p=0", str(src)], capture_output=True, timeout=30, creationflags=flags)
            rate = int(pr.stdout.decode().strip().splitlines()[0])
        except Exception:
            rate = SR
        p = subprocess.run([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(src),
                            "-t", f"{max_sec:.2f}", "-ac", "2", "-ar", str(SR), "-f", "s16le", "pipe:1"],
                           capture_output=True, timeout=120, creationflags=flags)
        if p.returncode or not p.stdout:
            log.info("샘플을 못 풀었어요: %s (%s)", src.name, p.stderr.decode(errors="ignore")[-120:])
            return False
        arr = np.frombuffer(p.stdout, np.int16).reshape(-1, 2)
        tmp = npy.with_suffix(".tmp.npy")
        np.save(tmp, arr)
        tmp.replace(npy)
        meta.write_text(json.dumps({"scale": SR / rate, "src": src.name}))
        return True


# ---------------------------------------------------------------- 악기 / 음
@dataclass
class Part:
    """악기 하나를 이루는 SFZ 한 개 (+ 쓸 음 범위). 스트링 = 첼로(낮은 음) + 바이올린(높은 음) 처럼 나눠 씀."""
    sfz: str
    lo: int = 0
    hi: int = 127
    gain_db: float = 0.0


@dataclass
class SampleInst:
    key: str
    parts: list[Part]
    max_sec: float = 10.0          # 샘플을 이 길이까지만 씀 (램 · 디스크 캐시 절약)
    gain: float = 1.0
    attack: float = 0.002
    release: float = 0.25
    sustain: bool = False          # True = 누르고 있는 동안 반복 구간으로 계속 (오르간 · 스트링 · 브라스)
    vel_layers: int | None = None  # 세기 단계를 이만큼으로 줄임 (피아노 16단계 → 처음 캐시 만들기 빠르게)
    regions: list[tuple[Region, float]] = field(default_factory=list)   # (영역, 파트 음량 dB)
    ready: bool = False
    _rr: dict = field(default_factory=dict)

    def load(self, root: Path, cache: SampleCache) -> int:
        regs: list[tuple[Region, float]] = []
        for part in self.parts:
            p = _find_ci(root / part.sfz)
            if p is None:
                log.info("악기 샘플이 없어요: %s", part.sfz)
                return 0
            rs = [r for r in parse_sfz(p) if r.hikey >= part.lo and r.lokey <= part.hi]
            for r in rs:
                r.lokey, r.hikey = max(r.lokey, part.lo), min(r.hikey, part.hi)
            if self.vel_layers:
                tops = sorted({r.hivel for r in rs if r.trigger == "attack"})
                if len(tops) > self.vel_layers:
                    keep = {tops[round(i * (len(tops) - 1) / (self.vel_layers - 1))] for i in range(self.vel_layers)}
                    kept = sorted(keep)
                    out = []
                    for r in rs:
                        if r.trigger != "attack":
                            out.append(r)
                        elif r.hivel in keep:
                            i = kept.index(r.hivel)
                            r.lovel = 1 if i == 0 else kept[i - 1] + 1   # 빠진 단계 자리를 이웃 단계가 채움
                            out.append(r)
                    rs = out
            regs += [(r, part.gain_db) for r in rs]
        n = 0
        for r, _ in regs:   # 처음 한 번 캐시 만들기 (그다음부터는 바로)
            if cache.get(r.sample, self.max_sec) is not None:
                n += 1
        self.regions = [(r, g) for r, g in regs if cache.get(r.sample, self.max_sec) is not None]
        self._cache = cache
        self.ready = bool(self.regions)
        return n

    def _pick(self, note: int, vel: int, trigger: str) -> list[tuple[Region, float]]:
        cand = [(r, g) for r, g in self.regions if r.trigger == trigger and r.lovel <= vel <= r.hivel]
        hit = [(r, g) for r, g in cand if r.lokey <= note <= r.hikey]
        if not hit and trigger == "attack" and cand:
            # 범위 밖 음 → 가장 가까운 샘플을 늘이거나 줄여서
            d = min(min(abs(note - r.lokey), abs(note - r.hikey)) for r, _ in cand)
            hit = [(r, g) for r, g in cand if min(abs(note - r.lokey), abs(note - r.hikey)) == d]
        if not hit:
            return []
        seq = [x for x in hit if x[0].seq_length > 1]
        if seq:   # 라운드 로빈 (같은 음을 연달아 쳐도 똑같이 안 들리게)
            k = (note, trigger)
            n = self._rr.get(k, 0)
            self._rr[k] = n + 1
            L = seq[0][0].seq_length
            hit = [x for x in hit if x[0].seq_length <= 1 or x[0].seq_position == n % L + 1]
        if any(r.lorand > 0 or r.hirand < 1 for r, _ in hit):
            x = random.random()
            hit = [(r, g) for r, g in hit if r.lorand <= x < r.hirand] or hit[:1]
        return hit

    def voice(self, note: int, vel: int, gain: float, trigger: str = "attack", held: float = 0.0) -> "SampleVoice | None":
        if not self.ready:
            return None
        layers = []
        picked = self._pick(note, vel, trigger)
        for r, gdb in picked:
            s = self._cache.get(r.sample, self.max_sec)
            if s is None:
                return None
            ratio = 2 ** (((note - r.center) * r.keytrack / 100 + r.transpose) / 12 + r.tune / 1200)
            vt = r.veltrack / 100
            vg = (1 - vt) + vt * (vel / 127) ** 2
            g = 10 ** ((r.volume + gdb - r.rt_decay * held) / 20) * vg
            loop = None
            if self.sustain and r.loop_mode in ("loop_continuous", "loop_sustain") and r.loop_end and r.loop_start is not None:
                ls, le = r.loop_start * s.scale, (r.loop_end + 1) * s.scale
                if le - ls > 64 and le <= len(s.data):
                    loop = (ls, le)
            layers.append([s.data, ratio, g, loop, r.offset * s.scale])
        if not layers:
            return None
        rel = next((r.release for r, _ in picked if r.release and r.release > 0), None)
        looped = any(L[3] is not None for L in layers)
        return SampleVoice(note, layers, gain * self.gain, self.attack, rel or self.release,
                           120.0 if looped else self.max_sec, one_shot=trigger == "release")


class SampleVoice:
    """Voice 와 같은 모양 (믹서 sfx 목록에서 read_frame 으로 읽힘)."""

    def __init__(self, note: int, layers: list, gain: float, attack: float, release: float,
                 max_sec: float, one_shot: bool = False) -> None:
        self.note = note
        self.layers = layers        # [data, ratio, gain, loop, pos]
        self.amp = gain * 0.9
        self.attack = attack
        self.rel = release
        self.n = 0
        self.rel_at: int | None = None
        self._fast = False
        self._done = False
        self._max = int(max_sec * SR) + (int(release * SR) if one_shot else 0)
        self.track = None

    def release(self, fast: bool = False) -> None:
        if self.rel_at is None:
            self.rel_at = self.n
            self._fast = fast

    def read_frame(self) -> bytes | None:
        if self._done:
            return None
        acc = np.zeros((FRAME_SAMPLES, 2), np.float32)
        alive = False
        k = np.arange(FRAME_SAMPLES, dtype=np.float64)
        for L in self.layers:
            data, ratio, g, loop, pos = L
            if pos is None:
                continue
            p = pos + k * ratio
            if loop is not None:   # 반복 구간: 끝을 넘으면 시작점으로 (누르고 있는 동안 소리가 이어짐)
                ls, le = loop
                over = p >= le
                if over.any():
                    p = np.where(over, ls + np.mod(p - ls, le - ls), p)
            n = len(data) - 1
            ok = p < n
            if not ok.any():
                L[4] = None
                continue
            pi = np.minimum(p, n - 1)
            i0 = pi.astype(np.int64)
            fr = (pi - i0).astype(np.float32)[:, None]
            a = data[i0].astype(np.float32)
            b = data[i0 + 1].astype(np.float32)
            seg = (a + (b - a) * fr) * g
            if not ok.all():
                seg[~ok] = 0.0
            acc += seg
            alive = True
            nxt = pos + FRAME_SAMPLES * ratio
            if loop is not None and nxt >= loop[1]:
                nxt = loop[0] + (nxt - loop[0]) % (loop[1] - loop[0])
            L[4] = nxt if ok.all() else None
        idx = np.arange(self.n, self.n + FRAME_SAMPLES)
        env = np.minimum(1.0, idx / (self.attack * SR)) if self.attack > 0 else np.ones(FRAME_SAMPLES)
        if self.rel_at is not None:
            rel = 0.03 if self._fast else self.rel
            dt = (idx - self.rel_at) / SR
            env = env * np.exp(-np.maximum(dt, 0) * (6.9 / rel))
            if dt[-1] > rel:
                self._done = True
        if self.n + FRAME_SAMPLES >= self._max:
            env = env * np.clip((self._max - idx) / (SR * 0.3), 0, 1)
            self._done = True
        if not alive:
            self._done = True
        self.n += FRAME_SAMPLES
        out = acc * (env * self.amp)[:, None].astype(np.float32)
        return np.clip(out, -32767, 32767).astype(np.int16).tobytes()

    @property
    def finished(self) -> bool:
        return self._done

    def close(self) -> None:
        self._done = True


# ---------------------------------------------------------------- 악기 목록 (파이 sfx/instruments/ 기준)
# 폴더 이름은 sfx/instruments/ 아래 경로. 파트의 lo/hi 로 음역을 나눔 (예: 스트링 = 첼로 ~G3 + 바이올린 G#3~)
PACKS: dict[str, SampleInst] = {}


def _packs() -> dict[str, SampleInst]:
    return {
        "piano": SampleInst("piano", [Part("salamander/*/SalamanderGrandPianoV3.sfz")], max_sec=8, release=0.35, vel_layers=8),
        "epiano": SampleInst("epiano", [Part("epianos/*/Wurlitzer EP200/Wurlitzer EP200.sfz")], max_sec=6, release=0.3),
        "cp80": SampleInst("cp80", [Part("epianos/*/CP80/CP80.sfz")], max_sec=8, release=0.35),
        "organ": SampleInst("organ", [Part("organ/*/*.sfz")], max_sec=6, attack=0.01, release=0.08, sustain=True),
        "strings": SampleInst("strings", [Part("vsco2/CelloEnsSusVib.sfz", 0, 55), Part("vsco2/ViolinEnsSusVib.sfz", 56, 127)],
                              max_sec=10, attack=0.12, release=0.5, sustain=True),
        "brass": SampleInst("brass", [Part("vsco2/FHornSus.sfz", 0, 53), Part("vsco2/TrumpetSus.sfz", 54, 127)],
                            max_sec=8, attack=0.03, release=0.2, sustain=True),
        "bass": SampleInst("bass", [Part("bass/*/*.sfz")], max_sec=5, release=0.1),
        "pluck": SampleInst("pluck", [Part("harp/*/*.sfz")], max_sec=6, release=0.3),
        "bell": SampleInst("bell", [Part("vsco2/Glockenspiel.sfz")], max_sec=5, release=0.6),
        "marimba": SampleInst("marimba", [Part("vsco2/Marimba.sfz")], max_sec=3, release=0.15),
    }


TARGET_RMS_DB = 67.5   # 악기마다 녹음 크기가 달라서 (글로켄 · 마림바는 20dB 가까이 작음) 같은 크기로 맞춤


def _auto_level(inst: SampleInst) -> float:
    """음역 가운데 음을 세기 100으로 1초 쳐서 크기를 재고, 목표 크기에 맞게 inst.gain 을 정함. 바꾼 dB 를 돌려줌."""
    keys = [k for r, _ in inst.regions if r.trigger == "attack" for k in (r.lokey, r.hikey)]
    if not keys:
        return 0.0
    note = int(min(max(60, min(keys)), max(keys)))
    inst.gain = 1.0
    v = inst.voice(note, 100, 1.0)
    if v is None:
        return 0.0
    buf = []
    for _ in range(50):
        f = v.read_frame()
        if f is None:
            break
        buf.append(np.frombuffer(f, np.int16).astype(np.float32))
    inst._rr.clear()
    if not buf:
        return 0.0
    x = np.concatenate(buf)
    rms = 20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-9)
    gdb = float(np.clip(TARGET_RMS_DB - rms, -12.0, 24.0))
    inst.gain = 10 ** (gdb / 20)
    return gdb


def _glob_one(root: Path, pattern: str) -> str | None:
    """'salamander/*/x.sfz' 처럼 압축을 푼 폴더 이름이 버전마다 달라서 와일드카드로 찾음."""
    hits = sorted(root.glob(pattern))
    hits = [h for h in hits if h.is_file()]
    return str(hits[0].relative_to(root)) if hits else None


class SampleBank:
    """sfx/instruments/ 의 악기들. 봇이 켜질 때 백그라운드에서 한 번 불러 둠."""

    def __init__(self, ffmpeg: str, root: Path) -> None:
        self.root = root
        self.cache = SampleCache(ffmpeg, root / ".cache")
        # 샘플 하나마다 메모리 매핑이 파일을 하나씩 열어 둠 (약 800개) → 열 수 있는 파일 수 한도를 넉넉히
        try:
            import resource
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            want = min(hard, 8192) if hard > 0 else 8192
            if soft < want:
                resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
        except Exception:
            pass
        self.insts: dict[str, SampleInst] = {}
        self.loading = False
        self.version = 0          # 다 불러올 때마다 +1 → 미리 만들어 둔 악기 소리(패드 · 비트) 캐시를 새로
        self.on_ready = None      # 다 불러오면 부를 함수 (런치패드 코드 패드 캐시 비우기)

    def load_all(self) -> None:
        if not self.root.exists():
            return
        self.loading = True
        try:
            for key, inst in _packs().items():
                parts = []
                for p in inst.parts:
                    rel = _glob_one(self.root, p.sfz)
                    if rel is None:
                        parts = []
                        break
                    parts.append(Part(rel, p.lo, p.hi, p.gain_db))
                if not parts:
                    log.info("🎹 %s 샘플이 없어서 합성음으로", key)
                    continue
                inst.parts = parts
                try:
                    n = inst.load(self.root, self.cache)
                except Exception:
                    log.exception("🎹 %s 샘플 불러오기 실패", key)
                    continue
                if inst.ready:
                    lvl = _auto_level(inst)
                    self.insts[key] = inst
                    log.info("🎹 %s: 샘플 %d개 · 크기 맞춤 %+.1fdB", key, n, lvl)
        finally:
            self.loading = False
            self.version += 1
            if self.on_ready is not None:
                try:
                    self.on_ready()
                except Exception:
                    log.exception("샘플 준비 알림 실패")

    def start(self) -> None:
        threading.Thread(target=self.load_all, name="sample-load", daemon=True).start()

    def get(self, key: str) -> SampleInst | None:
        inst = self.insts.get(key)
        return inst if inst is not None and inst.ready else None
