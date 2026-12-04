"""서버별 사용자 프리셋 / 설정 저장 (data/guilds.json)."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        try:
            self.data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            self.data = {}

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def guild(self, gid: int) -> dict[str, Any]:
        return self.data.setdefault(str(gid), {"presets": {}, "settings": {}})

    # ---- 프리셋 ----
    def presets(self, gid: int) -> dict[str, dict]:
        return self.guild(gid)["presets"]

    def save_preset(self, gid: int, name: str, state: dict) -> None:
        with self._lock:
            self.presets(gid)[name] = state
            self._save()

    def delete_preset(self, gid: int, name: str) -> bool:
        with self._lock:
            ok = self.presets(gid).pop(name, None) is not None
            if ok:
                self._save()
            return ok

    # ---- 저장한 재생목록 (셋리스트) ----
    def playlists(self, gid: int) -> dict[str, list[dict]]:
        return self.guild(gid).setdefault("playlists", {})

    def save_playlist(self, gid: int, name: str, tracks: list[dict]) -> None:
        with self._lock:
            self.playlists(gid)[name] = tracks
            self._save()

    def delete_playlist(self, gid: int, name: str) -> bool:
        with self._lock:
            ok = self.playlists(gid).pop(name, None) is not None
            if ok:
                self._save()
            return ok

    # ---- 설정 (볼륨/크로스페이드 등 기억) ----
    def setting(self, gid: int, key: str, default: Any = None) -> Any:
        return self.guild(gid)["settings"].get(key, default)

    def set_setting(self, gid: int, key: str, value: Any) -> None:
        with self._lock:
            self.guild(gid)["settings"][key] = value
            self._save()
