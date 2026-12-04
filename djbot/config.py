"""환경 변수(.env) 기반 설정."""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def find_ffmpeg() -> str:
    """FFMPEG_PATH > 시스템 PATH의 ffmpeg > imageio-ffmpeg 내장 바이너리 순으로 찾는다."""
    custom = os.getenv("FFMPEG_PATH", "").strip()
    if custom:
        return custom
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(
            "FFmpeg를 찾을 수 없습니다. `pip install imageio-ffmpeg` 하거나 .env에 FFMPEG_PATH를 지정하세요."
        ) from exc


@dataclass(frozen=True)
class Config:
    token: str
    dev_guild_id: int | None
    spotify_id: str | None
    spotify_secret: str | None
    ffmpeg: str
    dj_role: str | None
    cookies_file: str | None
    default_volume: int
    default_crossfade: float
    idle_timeout: int
    max_playlist: int
    data_dir: Path
    sfx_dir: Path
    web_host: str = "127.0.0.1"
    web_port: int = 8080
    web_password: str | None = None
    open_browser: bool = True
    auto_start: bool = True
    sponsorblock: bool = True

    @classmethod
    def load(cls) -> "Config":
        """토큰이 없어도 로드된다 (웹 컨트롤러에서 입력 가능)."""
        load_dotenv(ROOT / ".env", override=True)
        token = os.getenv("DISCORD_TOKEN", "").strip()
        guild = os.getenv("DEV_GUILD_ID", "").strip()
        data_dir = ROOT / "data"
        sfx_dir = ROOT / "sfx"
        data_dir.mkdir(exist_ok=True)
        sfx_dir.mkdir(exist_ok=True)
        return cls(
            token=token,
            dev_guild_id=int(guild) if guild.isdigit() else None,
            spotify_id=os.getenv("SPOTIFY_CLIENT_ID", "").strip() or None,
            spotify_secret=os.getenv("SPOTIFY_CLIENT_SECRET", "").strip() or None,
            ffmpeg=find_ffmpeg(),
            dj_role=os.getenv("DJ_ROLE", "").strip() or None,
            cookies_file=os.getenv("YTDLP_COOKIES", "").strip() or None,
            default_volume=max(0, min(200, _int("DEFAULT_VOLUME", 70))),
            default_crossfade=max(0.0, min(12.0, _float("DEFAULT_CROSSFADE", 0.0))),
            idle_timeout=max(30, _int("IDLE_TIMEOUT", 300)),
            max_playlist=max(1, _int("MAX_PLAYLIST", 200)),
            data_dir=data_dir,
            sfx_dir=sfx_dir,
            web_host=os.getenv("WEB_HOST", "").strip() or "127.0.0.1",
            web_port=_int("WEB_PORT", 8080),
            web_password=os.getenv("WEB_PASSWORD", "").strip() or None,
            open_browser=_bool("WEB_OPEN_BROWSER", True),
            auto_start=_bool("AUTO_START", True),
            sponsorblock=_bool("SPONSORBLOCK", True),
        )


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name, "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on", "y")


def set_env_value(key: str, value: str) -> None:
    """.env 파일의 KEY=값 줄을 바꾸거나 추가한다."""
    path = ROOT / ".env"
    if not path.exists():
        example = ROOT / ".env.example"
        path.write_text(example.read_text(encoding="utf-8") if example.exists() else "", encoding="utf-8")
    lines = path.read_text(encoding="utf-8").splitlines()
    pat = re.compile(rf"^\s*{re.escape(key)}\s*=")
    for i, line in enumerate(lines):
        if pat.match(line):
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.environ[key] = value
