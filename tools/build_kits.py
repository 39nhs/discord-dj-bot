"""샘플 폴더 → 런치패드 키트 폴더 (sfx/launchpad/<키트>/NN 라벨.wav, 최대 32칸).

  드럼 키트:  python tools/build_kits.py drum "<샘플 폴더>" --name "<키트 이름>" [--dst sfx/launchpad]
             파일 이름의 Kick/Snare/Hat… 을 보고 한글 이름을 붙이고, 종류별로 골고루 32개까지 고른다.
  효과음 키트: python tools/build_kits.py fx "<샘플 폴더>" ["<폴더2>" …] --name "<키트 이름>"
             이름이 번호뿐인 FX 샘플은 소리를 분석해서 라이저 / 다운리프터 / 임팩트 / 스윕 / 히트로 나눈다.

샘플팩 라이선스상 재배포가 안 되는 경우가 많으니 만든 키트 폴더는 git에 올리지 마세요 (.gitignore 처리됨).
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np

MAX = 32
EXTS = {".wav", ".aif", ".aiff", ".flac", ".mp3", ".ogg"}

# (정규식, 한글 이름, 순서) — 위에서부터 먼저 맞는 것
CATS = [
    (r"kick|bd\b|bass ?drum", "킥", 0),
    (r"snare|sd\b", "스네어", 1),
    (r"clap", "클랩", 2),
    (r"closed ?hat|chh|closed", "닫힌 햇", 3),
    (r"open ?hat|ohh", "오픈 햇", 4),
    (r"hat|hh\b", "햇", 3),
    (r"rim", "림샷", 5),
    (r"snap", "스냅", 5),
    (r"tom", "탐", 6),
    (r"crash", "크래시", 7),
    (r"ride", "라이드", 7),
    (r"cymbal|cym\b", "심벌", 7),
    (r"shak", "셰이커", 8),
    (r"tamb", "탬버린", 8),
    (r"cowbell|bell", "카우벨", 9),
    (r"conga", "콩가", 9),
    (r"bongo", "봉고", 9),
    (r"clave", "클라베", 9),
    (r"marac|marcas", "마라카스", 9),
    (r"cajon", "카혼", 9),
    (r"darbuka|dumbek|doumbek", "다르부카", 9),
    (r"dj[e]?mbe", "젬베", 9),
    (r"tabla", "타블라", 9),
    (r"talking", "토킹 드럼", 9),
    (r"udu", "우두", 9),
    (r"frame ?drum", "프레임 드럼", 9),
    (r"hide", "가죽 북", 9),
    (r"agogo", "아고고", 9),
    (r"bonga", "봉고", 9),
    (r"\bsub\b|808 bass", "서브 베이스", 10),
    (r"\brev", "리버스 히트", 10),
    (r"slice|chop", "브레이크 조각", 10),
    (r"zip", "지퍼", 10),
    (r"stack|layer", "레이어 히트", 10),
    (r"perc", "퍼크", 10),
    (r"airhorn|air horn", "에어혼", 11),
    (r"alarm|siren", "사이렌", 11),
    (r"pitched roll", "피치 롤", 12),
    (r"roll", "드럼롤", 12),
    (r"fx|effect", "효과", 13),
]


def cat_of(name: str) -> tuple[str, int]:
    low = name.lower()
    for rx, label, order in CATS:
        if re.search(rx, low):
            return label, order
    return re.sub(r"[\d_]+", " ", Path(name).stem).strip()[:16] or "소리", 20


def decode(path: Path, sr: int = 22050, max_sec: float = 12.0) -> np.ndarray:
    r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-t", str(max_sec), "-ac", "1", "-ar", str(sr),
                        "-f", "f32le", "pipe:1"], capture_output=True, timeout=30)
    return np.frombuffer(r.stdout, np.float32)


def analyze(path: Path) -> dict:
    """길이, 세기 변화, 밝기(스펙트럼 중심) 변화로 효과음 종류를 짐작."""
    sr = 22050
    a = decode(path, sr)
    if a.size < sr // 20:
        return {"kind": "히트", "dur": a.size / sr, "score": 0}
    dur = a.size / sr
    hop = 1024
    n = a.size // hop
    fr = a[: n * hop].reshape(n, hop)
    rms = np.sqrt((fr ** 2).mean(1)) + 1e-9
    spec = np.abs(np.fft.rfft(fr * np.hanning(hop), axis=1))
    freqs = np.fft.rfftfreq(hop, 1 / sr)
    cen = (spec * freqs).sum(1) / (spec.sum(1) + 1e-9)
    loud = rms > rms.max() * 0.05
    t = np.arange(n)[loud]
    c = cen[loud]
    slope = float(np.polyfit(t, np.log(c + 50), 1)[0] * n) if t.size > 3 else 0.0   # 전체 길이 동안 밝기 변화 (log)
    third = max(1, n // 3)
    e_first, e_last = float(rms[:third].mean()), float(rms[-third:].mean())
    peak_at = int(np.argmax(rms)) / max(1, n)
    low = float(np.median(cen[loud])) if loud.any() else 0
    pk = int(np.argmax(rms))
    below = np.nonzero(rms[pk:] < rms[pk] * 0.25)[0]
    decay = (below[0] if below.size else n - pk) * hop / sr      # 최고점에서 1/4로 줄기까지 (초)
    if dur > 1.2 and (e_last > e_first * 1.6 or (slope > 0.5 and peak_at > 0.5)):
        kind = "라이저"
    elif peak_at < 0.2 and decay < max(0.5, dur * 0.3):
        kind = "임팩트" if low < 1500 else "히트"
    elif dur > 0.9 and slope < -0.6 and peak_at < 0.4:
        kind = "다운리프터"
    elif dur > 0.7 and abs(slope) > 0.35:
        kind = "스윕"
    elif dur <= 0.8:
        kind = "히트"
    else:
        kind = "텍스처"
    return {"kind": kind, "dur": dur, "score": abs(slope) + (e_last / e_first if kind == "라이저" else 0)}


def pick_round_robin(groups: dict[str, list[Path]], order: dict[str, int], limit: int) -> list[tuple[str, Path]]:
    """종류별로 한 개씩 번갈아 골라 limit 개까지 (한 종류가 키트를 다 차지하지 않게)."""
    keys = sorted(groups, key=lambda k: (order.get(k, 50), k))
    out: list[tuple[str, Path]] = []
    i = 0
    while len(out) < limit and any(i < len(groups[k]) for k in keys):
        for k in keys:
            if i < len(groups[k]) and len(out) < limit:
                out.append((k, groups[k][i]))
        i += 1
    out.sort(key=lambda x: (order.get(x[0], 50), x[0]))
    return out


def write_kit(items: list[tuple[str, Path]], dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    count: dict[str, int] = {}
    total = {k: sum(1 for x, _ in items if x == k) for k, _ in items}
    for i, (label, src) in enumerate(items, 1):
        count[label] = count.get(label, 0) + 1
        name = label if total[label] == 1 else f"{label} {count[label]}"
        shutil.copy2(src, dst / f"{i:02d} {name}{src.suffix.lower()}")
    print(f"{dst.name}: {len(items)}칸 → " + ", ".join(f"{k} {v}" for k, v in total.items()))


def files_in(src: Path) -> list[Path]:
    return sorted((p for p in src.rglob("*") if p.suffix.lower() in EXTS and p.is_file()),
                  key=lambda p: [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", p.name)])


def build_drum(src: Path, dst: Path, exclude: str | None) -> None:
    groups: dict[str, list[Path]] = {}
    order: dict[str, int] = {}
    for p in files_in(src):
        if exclude and re.search(exclude, p.name, re.I):
            continue
        label, o = cat_of(p.name)
        groups.setdefault(label, []).append(p)
        order[label] = o
    write_kit(pick_round_robin(groups, order, MAX), dst)


def build_fx(srcs: list[Path], dst: Path, include: str | None) -> None:
    named: dict[str, list[Path]] = {}
    order = {"에어혼": 0, "사이렌": 1, "드럼롤": 2, "피치 롤": 3, "라이저": 4, "다운리프터": 5, "임팩트": 6, "스윕": 7,
             "히트": 8, "텍스처": 9}
    analyzed: dict[str, list[tuple[float, Path]]] = {}
    for src in srcs:
        for p in files_in(src):
            if include and not re.search(include, p.name, re.I):
                continue
            if re.search(r"bpm|beat|loop", p.name, re.I):     # 박자 루프는 효과음이 아님
                continue
            label, _ = cat_of(p.name)
            if label in ("에어혼", "사이렌", "드럼롤", "피치 롤"):
                named.setdefault(label, []).append(p)
                continue
            if label != "효과":
                continue
            info = analyze(p)
            if info["dur"] > 10:
                continue
            analyzed.setdefault(info["kind"], []).append((info["score"], p))
    groups = dict(named)
    for k, v in analyzed.items():
        v.sort(key=lambda x: -x[0])              # 특징이 뚜렷한 것부터
        groups[k] = [p for _, p in v]
    quota = {"에어혼": 3, "사이렌": 1, "드럼롤": 1, "피치 롤": 1, "라이저": 6, "다운리프터": 5, "임팩트": 6, "스윕": 4,
             "히트": 4, "텍스처": 1}
    items: list[tuple[str, Path]] = []
    for k in sorted(groups, key=lambda k: order.get(k, 50)):
        items += [(k, p) for p in groups[k][: quota.get(k, 2)]]
    extra = {k: groups[k][quota.get(k, 2):] for k in ("임팩트", "라이저", "다운리프터", "스윕", "히트") if k in groups}
    i = 0
    while len(items) < MAX and any(i < len(v) for v in extra.values()):   # 남는 칸은 종류별로 번갈아
        for k, v in extra.items():
            if i < len(v) and len(items) < MAX:
                items.append((k, v[i]))
        i += 1
    items = items[:MAX]
    items.sort(key=lambda x: order.get(x[0], 50))
    print("분석 결과:", {k: len(v) for k, v in groups.items()})
    write_kit(items, dst)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["drum", "fx"])
    ap.add_argument("src", nargs="+")
    ap.add_argument("--name", required=True)
    ap.add_argument("--dst", default="sfx/launchpad")
    ap.add_argument("--exclude", help="드럼: 이 정규식에 맞는 파일 제외")
    ap.add_argument("--include", help="효과음: 이 정규식에 맞는 파일만")
    a = ap.parse_args()
    dst = Path(a.dst) / a.name
    srcs = [Path(s) for s in a.src]
    for s in srcs:
        if not s.is_dir():
            sys.exit(f"폴더가 없어요: {s}")
    if a.mode == "drum":
        build_drum(srcs[0], dst, a.exclude)
    else:
        build_fx(srcs, dst, a.include)


if __name__ == "__main__":
    main()
