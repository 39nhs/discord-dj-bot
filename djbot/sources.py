"""유튜브(yt-dlp) / 스포티파이 링크 → 재생 가능한 Track 으로 변환."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any

import aiohttp
import yt_dlp

log = logging.getLogger(__name__)

STREAM_TTL = 3 * 3600  # 유튜브 스트림 URL은 몇 시간 뒤 만료되므로 재해석
HEDGE_AFTER = 2.5   # 이 시간 안에 스트림 주소가 안 나오면 예비 방식도 같이 시도
WARM_URL ="https://www.youtube.com/watch?v=jNQXAC9IVRw"   # 미리 준비용 (19초짜리 첫 유튜브 영상)


@dataclass(eq=False)
class Track:
    title: str
    url: str | None = None          # 원본 페이지 URL (유튜브/스포티파이 등)
    query: str | None = None        # url 이 없을 때 유튜브에서 검색할 문장 (스포티파이 곡)
    duration: float | None = None
    author: str | None = None
    thumbnail: str | None = None
    source: str = "youtube"         # youtube | spotify | soundcloud | web
    requester_id: int | None = None
    video_id: str | None = None     # 실제로 재생한 유튜브 영상 ID (자동재생 추천용)
    is_live: bool = False
    stream_url: str | None = None
    headers: dict[str, str] | None = None
    resolved_at: float = 0.0
    auto: bool = False              # 자동재생이 골라 넣은 곡 (사람이 곡을 넣으면 그 앞에 끼어듦)
    trim_start: float = 0.0         # 곡 앞쪽 무음 (분석 후 채움) → 다음 곡으로 넘어갈 때 건너뜀
    trim_end: float | None = None   # 곡 뒤쪽 무음이 시작되는 위치 → 여기서 바로 다음 곡
    fails: int = 0                  # 스트림이 거부/끊겨서 주소를 새로 받은 횟수

    def copy(self) -> "Track":
        return replace(self)

    @property
    def link(self) -> str | None:
        if self.url:
            return self.url
        if self.video_id:
            return f"https://www.youtube.com/watch?v={self.video_id}"
        return None

    @property
    def display(self) -> str:
        if self.author and self.author.lower() not in self.title.lower():
            return f"{self.author} - {self.title}"
        return self.title


SPOTIFY_RE = re.compile(
    r"(?:https?://open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-zA-Z]{2})?/)?|spotify:)"
    r"(track|album|playlist|artist)[/:]([A-Za-z0-9]+)"
)
URL_RE = re.compile(r"^https?://", re.I)
YT_ID_RE = re.compile(r"(?:v=|youtu\.be/|/shorts/|/live/)([A-Za-z0-9_-]{11})")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


class ResolveError(Exception):
    pass


class Resolver:
    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ytdlp")
        # 스트림 주소 얻기를 여러 개 동시에 하면 yt-dlp 가 가끔 유튜브가 거부(403)하는 주소를 줌 → 하나씩 차례로
        self._stream_lock = threading.Lock()
        base: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "default_search": "ytsearch",
            "socket_timeout": 15,
            "js_runtimes": {"deno": {}, "node": {}},
        }
        if cfg.cookies_file:
            base["cookiefile"] = cfg.cookies_file
        self._flat_opts = {**base, "extract_flat": "in_playlist", "playlistend": cfg.max_playlist}
        self._full_opts = {**base, "format": "bestaudio[acodec=opus]/bestaudio/best", "noplaylist": True}
        # 기본 클라이언트가 막혔을 때 쓰는 예비 클라이언트 (음질은 조금 낮을 수 있음)
        self._fallback_opts = {**self._full_opts, "format": "bestaudio/best",
                               "extractor_args": {"youtube": {"player_client": ["android_vr", "default"]}}}
        self.spotify = SpotifyResolver(cfg)

    async def _run(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self.pool, fn, *args)

    def _extract(self, target: str, opts: dict) -> dict:
        if opts.get("extract_flat"):   # 목록 · 검색 결과만 (스트림 주소 없음) → 동시에 해도 됨
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(target, download=False)
        with self._stream_lock, yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(target, download=False)

    # ---------- 공개 API ----------
    async def search(self, query: str, requester_id: int | None = None) -> tuple[list[Track], str | None]:
        """검색어/URL → (곡 목록, 플레이리스트 이름)."""
        query = query.strip()
        m = SPOTIFY_RE.search(query)
        if m:
            tracks, name = await self.spotify.resolve(m.group(1), m.group(2))
            for t in tracks:
                t.requester_id = requester_id
            return tracks, name

        vm = YT_ID_RE.search(query)
        if vm and "youtu" in query and "list=" in query and "/playlist" not in query:
            # 영상 보다가 복사한 링크(…watch?v=…&list=RD… 믹스 · 재생목록 안의 영상)는 그 영상 하나만.
            # 재생목록 전체는 …/playlist?list=… 링크로 넣으면 돼요.
            query = f"https://www.youtube.com/watch?v={vm.group(1)}"
        target = query if URL_RE.match(query) else f"ytsearch1:{query}"
        single_yt = bool(YT_ID_RE.search(query)) and "list=" not in query and "youtu" in query
        if target.startswith("ytsearch1:") or single_yt:
            # 제목 검색 / 유튜브 영상 링크: 검색과 스트림 주소 얻기를 한 번에 (따로 하면 그만큼 더 걸림)
            try:
                info = await self._extract_stream(target)
                e = next((x for x in info.get("entries") or [] if x), None) if "entries" in info else info
                t = self._from_info(e, requester_id) if e else None
                if t and e.get("url"):
                    self._apply_stream(t, e)
                    return [t], None
            except Exception as e:
                log.info("한 번에 검색 실패, 일반 검색으로: %s", str(e)[:120])
        try:
            info = await self._run(self._extract, target, self._flat_opts)
        except yt_dlp.utils.DownloadError as e:
            raise ResolveError(_clean_err(e)) from e
        if not info:
            raise ResolveError("결과가 없어요.")

        if "entries" in info:
            entries = [e for e in (info.get("entries") or []) if e]
            tracks = [t for t in (self._from_info(e, requester_id) for e in entries) if t]
            if not tracks:
                raise ResolveError("검색 결과가 없어요.")
            is_search = info.get("extractor_key", "").lower().endswith("search") or target.startswith("ytsearch")
            name = None if is_search else info.get("title")
            return tracks[: self.cfg.max_playlist], name
        t = self._from_info(info, requester_id)
        if not t:
            raise ResolveError("재생할 수 없는 링크예요.")
        self._apply_stream(t, info)
        return [t], None

    async def search_many(self, query: str, n: int = 5) -> list[Track]:
        info = await self._run(self._extract, f"ytsearch{n}:{query}", self._flat_opts)
        return [t for t in (self._from_info(e, None) for e in (info or {}).get("entries") or [] if e) if t]

    async def ensure_stream(self, track: Track, alt: bool = False) -> None:
        """재생 직전에 실제 오디오 스트림 URL을 얻는다.
        alt: 유튜브가 방금 받은 주소를 거부(403)했을 때 → 다른 방식(예비 클라이언트)으로 새 주소."""
        if not alt and track.stream_url and time.time() - track.resolved_at < STREAM_TTL:
            return
        if track.video_id:
            target = f"https://www.youtube.com/watch?v={track.video_id}"
        elif track.source == "spotify" or not track.url:
            target = f"ytsearch1:{track.query or track.title}"
        else:
            target = track.url
        info = None
        if alt and ("youtube.com" in target or target.startswith("ytsearch")):
            try:
                info = await self._run(self._extract, target, self._fallback_opts)
            except Exception as e:
                log.info("예비 방식 주소 얻기 실패 → 기본 방식으로: %s", _clean_err(e)[:120])
        if not info:
            info = await self._extract_stream(target)
        if info and "entries" in info:
            entries = [e for e in info["entries"] if e]
            if not entries:
                raise ResolveError(f"유튜브에서 `{track.query or track.title}` 을(를) 못 찾았어요.")
            info = entries[0]
        if not info or not info.get("url"):
            raise ResolveError("오디오 스트림을 찾지 못했어요.")
        self._apply_stream(track, info)

    async def _extract_stream(self, target: str) -> dict:
        """유튜브가 가끔 '봇이 아닌지 확인' 등으로 막을 때가 있어서(특히 '- Topic' 음원) 몇 번 다르게 다시 시도."""
        tries = [self._full_opts, self._full_opts]
        if "youtube.com" in target or target.startswith("ytsearch"):
            tries.append(self._fallback_opts)
        last: Exception | None = None
        for i, opts in enumerate(tries):
            if i:
                await asyncio.sleep(1.0 * i)
            try:
                if i == 0 and len(tries) > 2:
                    info = await self._hedged(target)
                else:
                    info = await self._run(self._extract, target, opts)
            except yt_dlp.utils.DownloadError as e:
                last = e
                msg = str(e)
                log.warning("스트림 얻기 실패 (%d/%d) %s: %s", i + 1, len(tries), target, _clean_err(e)[:160])
                if any(s in msg for s in ("Private video", "Video unavailable", "removed", "copyright",
                                          "members", "Premium", "confirm your age")):
                    break   # 다시 해도 안 되는 경우
                continue
            if info and (info.get("url") or info.get("entries")):
                if i:
                    log.info("스트림 얻기 성공 (%d번째 시도)", i + 1)
                return info
        if last is not None:
            raise ResolveError(_clean_err(last)) from last
        raise ResolveError("오디오 스트림을 찾지 못했어요.")

    async def _hedged(self, target: str) -> dict:
        """기본 방식은 보통 1~2초지만 가끔 20초 넘게 걸린다. HEDGE_AFTER초 안에 안 끝나면
        예비 방식(android_vr, 늘 1초 안팎)도 같이 돌려서 먼저 끝난 쪽을 쓴다."""
        main = asyncio.ensure_future(self._run(self._extract, target, self._full_opts))
        # 검색은 원래 2~3초 걸리므로 조금 더 기다렸다가
        done, _ = await asyncio.wait({main}, timeout=HEDGE_AFTER + (1.5 if target.startswith("ytsearch") else 0))
        if done:
            return main.result()
        t0 = time.monotonic()
        alt = asyncio.ensure_future(self._run(self._extract, target, self._fallback_opts))
        pending: set = {main, alt}
        err: BaseException | None = None
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for f in done:
                e = f.exception()
                if e is None and f.result():
                    for p in pending:   # 늦게 끝나는 쪽 오류는 조용히 버림
                        p.add_done_callback(lambda x: x.cancelled() or x.exception())
                    if f is alt:
                        log.info("스트림 주소: 기본 방식이 늦어서 예비 방식 사용 (+%.1f초)", time.monotonic() - t0)
                    return f.result()
                err = e or err
        raise err or ResolveError("오디오 스트림을 찾지 못했어요.")

    async def warm_loop(self, every: float = 1200.0) -> None:
        """유튜브 재생기 해석(JS 풀이)은 가끔 10초 넘게 걸린다. 미리 주기적으로 해 둬서 곡 신청 때는 안 걸리게."""
        while True:
            t0 = time.monotonic()
            try:
                await self._run(self._extract, WARM_URL, self._full_opts)
                dt = time.monotonic() - t0
                if dt > 4:
                    log.info("유튜브 재생기 미리 준비: %.1f초 걸림 (곡 신청 전에 끝내 둠)", dt)
            except Exception as e:
                log.info("유튜브 미리 준비 실패: %s", _clean_err(e)[:120])
            await asyncio.sleep(every)

    async def related(self, track: Track, exclude: set[str], n: int = 5) -> list[Track]:
        """자동재생: 유튜브 믹스(RD) 재생목록에서 비슷한 곡 가져오기."""
        vid = track.video_id
        if not vid:
            return []
        url = f"https://www.youtube.com/watch?v={vid}&list=RD{vid}"
        opts = {**self._flat_opts, "playlistend": 25, "noplaylist": False}
        try:
            info = await self._run(self._extract, url, opts)
        except Exception:
            return []
        out = []
        for e in (info or {}).get("entries") or []:
            t = self._from_info(e, None) if e else None
            if t and t.video_id and t.video_id not in exclude:
                out.append(t)
                exclude.add(t.video_id)
            if len(out) >= n:
                break
        return out

    # ---------- 내부 ----------
    @staticmethod
    def _from_info(e: dict, requester_id: int | None) -> Track | None:
        url = e.get("webpage_url") or e.get("url")
        title = e.get("title") or url
        if not url or not title:
            return None
        ie = (e.get("ie_key") or e.get("extractor_key") or "").lower()
        vid = None
        if "youtube" in ie or "youtu" in url:
            vid = e.get("id") if e.get("id") and len(str(e.get("id"))) == 11 else None
            if not vid:
                m = YT_ID_RE.search(url)
                vid = m.group(1) if m else None
            if vid:
                url = f"https://www.youtube.com/watch?v={vid}"
        thumbs = e.get("thumbnails") or []
        thumb = e.get("thumbnail") or (thumbs[-1].get("url") if thumbs else None)
        if not thumb and vid:
            thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        source = "youtube" if vid else ("soundcloud" if "soundcloud" in ie else "web")
        return Track(
            title=title,
            url=url,
            duration=float(e["duration"]) if e.get("duration") else None,
            author=e.get("uploader") or e.get("channel") or e.get("artist"),
            thumbnail=thumb,
            source=source,
            requester_id=requester_id,
            video_id=vid,
            is_live=bool(e.get("is_live") or e.get("live_status") == "is_live"),
        )

    @staticmethod
    def _apply_stream(t: Track, info: dict) -> None:
        if not info.get("url"):
            return
        t.stream_url = info["url"]
        t.headers = info.get("http_headers")
        t.resolved_at = time.time()
        if info.get("duration"):
            t.duration = float(info["duration"])
        t.is_live = bool(info.get("is_live"))
        if t.is_live:
            t.duration = None
        if info.get("extractor_key", "").lower().startswith("youtube") and info.get("id"):
            t.video_id = info["id"]
        if not t.thumbnail:
            t.thumbnail = info.get("thumbnail")
        if t.source != "spotify":
            t.author = t.author or info.get("uploader") or info.get("channel")


def _clean_err(e: Exception) -> str:
    msg = str(e).replace("ERROR: ", "")
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    if "Sign in to confirm" in msg:
        return "유튜브가 봇 확인을 요구해요. .env 의 YTDLP_COOKIES 에 쿠키 파일을 지정해 보세요."
    return msg[:300]


class SpotifyResolver:
    """스포티파이 곡 정보만 가져오고, 실제 소리는 유튜브에서 같은 곡을 찾아 재생한다.
    (스포티파이 음원은 DRM 때문에 직접 스트리밍 불가)

    SPOTIFY_CLIENT_ID/SECRET 이 있으면 공식 API, 없으면 공개 임베드 페이지를 읽는다.
    """

    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self.sp = None
        if cfg.spotify_id and cfg.spotify_secret:
            try:
                import spotipy
                from spotipy.oauth2 import SpotifyClientCredentials

                self.sp = spotipy.Spotify(
                    auth_manager=SpotifyClientCredentials(cfg.spotify_id, cfg.spotify_secret),
                    requests_timeout=10, retries=2,
                )
            except Exception:
                log.exception("Spotify API 초기화 실패 — 임베드 방식으로 대체")

    async def resolve(self, kind: str, sid: str) -> tuple[list[Track], str | None]:
        if self.sp is not None:
            try:
                return await asyncio.get_running_loop().run_in_executor(None, self._api, kind, sid)
            except Exception as e:
                log.warning("Spotify API 실패(%s) — 임베드로 재시도", e)
        return await self._embed(kind, sid)

    def _mk(self, name: str, artists: str, dur_ms: int | None, sid: str | None, image: str | None) -> Track:
        artists = (artists or "").replace("\xa0", " ").strip()
        return Track(
            title=name,
            author=artists or None,
            query=f"{artists} - {name} audio" if artists else f"{name} audio",
            duration=(dur_ms / 1000) if dur_ms else None,
            url=f"https://open.spotify.com/track/{sid}" if sid else None,
            thumbnail=image,
            source="spotify",
        )

    def _api(self, kind: str, sid: str) -> tuple[list[Track], str | None]:
        sp = self.sp
        limit = self.cfg.max_playlist

        def from_item(t: dict, image: str | None = None) -> Track | None:
            if not t or not t.get("name"):
                return None
            artists = ", ".join(a["name"] for a in t.get("artists", []) if a.get("name"))
            imgs = (t.get("album") or {}).get("images") or []
            return self._mk(t["name"], artists, t.get("duration_ms"), t.get("id"), imgs[0]["url"] if imgs else image)

        if kind == "track":
            t = from_item(sp.track(sid))
            return ([t] if t else []), None
        if kind == "album":
            alb = sp.album(sid)
            image = (alb.get("images") or [{}])[0].get("url")
            items, page = [], alb["tracks"]
            while page and len(items) < limit:
                items += page["items"]
                page = sp.next(page) if page.get("next") else None
            return [x for x in (from_item(i, image) for i in items[:limit]) if x], alb.get("name")
        if kind == "playlist":
            pl = sp.playlist(sid, fields="name")
            page = sp.playlist_items(sid, additional_types=("track",))
            items = []
            while page and len(items) < limit:
                items += [i.get("track") or i.get("item") for i in page["items"]]
                page = sp.next(page) if page.get("next") else None
            return [x for x in (from_item(i) for i in items[:limit]) if x], pl.get("name")
        if kind == "artist":
            res = sp.artist_top_tracks(sid)
            name = sp.artist(sid).get("name")
            return [x for x in (from_item(i) for i in res.get("tracks", [])) if x], f"{name} 인기곡"
        return [], None

    async def _embed(self, kind: str, sid: str) -> tuple[list[Track], str | None]:
        url = f"https://open.spotify.com/embed/{kind}/{sid}"
        async with aiohttp.ClientSession(headers={"User-Agent": UA}) as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status != 200:
                    raise ResolveError(f"스포티파이 정보를 가져오지 못했어요 (HTTP {r.status}).")
                html = await r.text()
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.+?)</script>', html, re.S)
        if not m:
            raise ResolveError("스포티파이 페이지 형식이 바뀌었어요. .env 에 SPOTIFY_CLIENT_ID/SECRET 을 넣어주세요.")
        data = json.loads(m.group(1))
        ent = _dig(data, "props", "pageProps", "state", "data", "entity") or {}
        image = None
        imgs = _dig(ent, "visualIdentity", "image") or ent.get("coverArt", {}).get("sources") or []
        if imgs:
            image = imgs[-1].get("url")
        if kind == "track":
            artists = ", ".join(a.get("name", "") for a in ent.get("artists", []))
            t = self._mk(ent.get("name") or ent.get("title", "?"), artists, ent.get("duration"), sid, image)
            return [t], None
        out = []
        for it in (ent.get("trackList") or [])[: self.cfg.max_playlist]:
            uri = it.get("uri", "")
            tid = uri.split(":")[-1] if uri.startswith("spotify:track:") else None
            out.append(self._mk(it.get("title", "?"), it.get("subtitle", ""), it.get("duration"), tid, image))
        if not out:
            raise ResolveError("스포티파이 목록이 비어 있어요.")
        return out, ent.get("name") or ent.get("title")


def _dig(d: Any, *keys: str) -> Any:
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d
