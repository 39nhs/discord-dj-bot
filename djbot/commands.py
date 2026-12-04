"""슬래시 커맨드."""
from __future__ import annotations

import asyncio
import io
import logging
import re
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from .effects import (BUILTIN_SCENES, EQ_BANDS, EQ_LABELS, EQ_PRESETS, FX, GENRE_LABELS, SCENE_GENRE,
                      SCENE_LABELS, EffectState,
                      fmt_time, parse_time, test_chain_with_ffmpeg, validate_custom_chain)
from .panel import check_control, queue_embed
from .player import TRANSITIONS, GuildPlayer, PlayerManager, track_from_dict
from .sources import ResolveError, Track

log = logging.getLogger(__name__)


class UserError(Exception):
    pass


REQ_PREFIX_RE = re.compile(r"^[!！](?:p|play|재생|노래|ㅔ)\s+(.+)$", re.I | re.S)
URL_LIKE_RE = re.compile(r"^https?://\S+$")


async def reply(it: discord.Interaction, content: str | None = None, *, ephemeral: bool = False, **kw) -> None:
    if it.response.is_done():
        await it.followup.send(content, ephemeral=ephemeral, **kw)
    else:
        await it.response.send_message(content, ephemeral=ephemeral, **kw)



SONGLIST_SCOPES = [
    app_commands.Choice(name="전부 (튼 곡 + 지금 곡 + 대기열)", value="all"),
    app_commands.Choice(name="지금까지 튼 곡", value="played"),
    app_commands.Choice(name="지금 곡 + 대기열", value="queue"),
]


def songlist_text(title: str, sections: list[tuple[str, list[Track]]]) -> tuple[str, int]:
    """노래 목록을 텍스트 파일 내용으로 (제목 · 길이 · 링크)."""
    out = [title, ""]
    n = 0
    for name, tracks in sections:
        if not tracks:
            continue
        total = sum(t.duration or 0 for t in tracks)
        out.append(f"== {name} ({len(tracks)}곡 · {fmt_time(total)}) ==")
        for i, t in enumerate(tracks, 1):
            out.append(f"{i}. {t.display}" + (f" ({fmt_time(t.duration)})" if t.duration else ""))
            if t.link:
                out.append(f"   {t.link}")
        out.append("")
        n += len(tracks)
    return "\n".join(out), n


def songlist_file(text: str, stem: str) -> discord.File:
    name = re.sub(r"[^\w가-힣-]+", "_", stem).strip("_")[:40] or "songs"
    data = ("﻿" + text).encode("utf-8")   # BOM: 윈도우 메모장에서도 한글이 안 깨지게
    return discord.File(io.BytesIO(data), filename=f"{name}-{datetime.now():%Y%m%d-%H%M}.txt")

EQ_CHOICES = [app_commands.Choice(name=label, value=i) for i, label in enumerate(EQ_LABELS)]
EQ_PRESET_CHOICES = [app_commands.Choice(name=k, value=k) for k in EQ_PRESETS]
REPEAT_CHOICES = [
    app_commands.Choice(name="끄기", value="off"),
    app_commands.Choice(name="전체 반복", value="queue"),
    app_commands.Choice(name="한 곡 반복", value="track"),
]
PRESET_NAME_RE = re.compile(r"^[\w가-힣 \-]{1,32}$")


class SearchSelect(discord.ui.Select):
    def __init__(self, cog: "Music", results: list[Track]) -> None:
        self.cog = cog
        self.results = results
        opts = [
            discord.SelectOption(label=t.title[:100], value=str(i),
                                 description=f"{(t.author or '')[:60]} · {fmt_time(t.duration)}"[:100])
            for i, t in enumerate(results)
        ]
        super().__init__(placeholder="재생할 곡을 고르세요", options=opts)

    async def callback(self, it: discord.Interaction) -> None:
        t = self.results[int(self.values[0])].copy()
        t.requester_id = it.user.id
        await it.response.defer()  # 음성 연결이 3초 넘게 걸릴 수 있음
        try:
            p = await self.cog.player_for(it, connect=True)
        except UserError as e:
            await it.followup.send(str(e), ephemeral=True)
            return
        pos = await p.enqueue([t])
        text = f"▶️ 재생: **{t.display}**" if pos == 0 else f"➕ 대기열 {pos}번: **{t.display}**"
        await it.edit_original_response(content=text, view=None)


class Music(commands.Cog):
    def __init__(self, bot: commands.Bot, manager: PlayerManager) -> None:
        self.bot = bot
        self.m = manager

    # ------------------------------------------------------------------ 공통
    async def player_for(self, it: discord.Interaction, *, connect: bool = False) -> GuildPlayer:
        if it.guild is None:
            raise UserError("서버 안에서만 쓸 수 있어요.")
        return await self._player_for_member(it.guild, it.user, it.channel, connect=connect)

    async def _player_for_member(self, guild: discord.Guild, member, channel, *, connect: bool = False) -> GuildPlayer:
        if connect:
            if not isinstance(member, discord.Member) or not member.voice or not member.voice.channel:
                raise UserError("먼저 음성 채널에 들어가 주세요! 🎧")
            p = self.m.get(guild)
            if p.vc and p.vc.is_connected():
                err = check_control(p, member)
                if err:
                    raise UserError(err)
            else:
                if self.m.cfg.dj_role:
                    err = check_control(p, member)
                    if err:
                        raise UserError(err)
                await p.connect(member.voice.channel)
        else:
            p = self.m.peek(guild.id)
            if p is None or p.vc is None:
                raise UserError("봇이 음성 채널에 없어요. `/play` 로 시작하세요.")
            err = check_control(p, member)
            if err:
                raise UserError(err)
        p.text_channel = channel
        return p

    async def cog_app_command_error(self, it: discord.Interaction, error: app_commands.AppCommandError) -> None:
        orig = getattr(error, "original", error)
        if isinstance(orig, (UserError, ResolveError, ValueError)):
            msg = f"⚠️ {orig}"
        elif isinstance(error, app_commands.MissingPermissions):
            msg = "⚠️ 이 명령은 서버 관리 권한이 필요해요."
        else:
            log.exception("command error", exc_info=orig)
            msg = f"⚠️ 오류가 났어요: `{type(orig).__name__}: {str(orig)[:200]}`"
        try:
            await reply(it, msg, ephemeral=True)
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------------ 재생
    async def _play(self, it: discord.Interaction, query: str, front: bool) -> None:
        await it.response.defer(thinking=True)
        # 음성 채널 연결과 곡 검색을 동시에 (차례로 하면 그만큼 늦게 시작)
        p, (tracks, name) = await asyncio.gather(self.player_for(it, connect=True),
                                                 self.m.resolver.search(query, it.user.id))
        pos = await p.enqueue(tracks, front=front)
        await it.followup.send(self._added_text(tracks, name, pos, front))

    @staticmethod
    def _added_text(tracks: list[Track], name: str | None, pos: int, front: bool) -> str:
        if name or len(tracks) > 1:
            text = f"📂 **{name or '재생목록'}** 에서 {len(tracks)}곡을 {'맨 앞에 ' if front else ''}추가했어요."
        elif pos == 0:
            text = f"▶️ 재생: **{tracks[0].display}**"
        else:
            text = f"➕ 대기열 {pos}번: **{tracks[0].display}** `{fmt_time(tracks[0].duration)}`"
        if tracks[0].source == "spotify":
            text += "\n-# 스포티파이 곡은 유튜브에서 같은 곡을 찾아 재생해요."
        return text

    # ------------------------------------------------------------------ 채팅으로 노래 신청
    #  · 신청 채널(/songchannel)이 정해져 있으면 그 채널만 본다: 제목·링크만 써도 바로 추가
    #    (다른 채널에서 @봇 / !p 로 부르면 신청 채널로 안내만 함)
    #  · 신청 채널이 없으면 어느 채널에서든  @봇 노래제목   또는   !p 노래제목  (!재생, !play, !노래 도 됨)
    def _request_query(self, msg: discord.Message) -> tuple[str | None, bool]:
        """(검색어, 다른 채널에서 부른 것인지)."""
        text = (msg.content or "").strip()
        if not text:
            return None, False
        req = self.m.store.setting(msg.guild.id, "request_channel")
        here = req is not None and msg.channel.id == req
        q = None
        me = self.bot.user
        m = re.match(rf"^<@!?{me.id}>\s*(.*)$", text, re.S) if me is not None else None
        if m:
            q = m.group(1).strip() or None
        elif m := REQ_PREFIX_RE.match(text):
            q = m.group(1).strip() or None
        elif here:
            if text.startswith(("/", "#", "//", "-", "!", "<", "http")) and not URL_LIKE_RE.match(text):
                return None, False   # 명령·잡담 표시(# // -)는 무시
            q = text
        if q and req is not None and not here:
            return None, True
        return q, False

    @commands.Cog.listener()
    async def on_message(self, msg: discord.Message) -> None:
        if msg.author.bot or msg.guild is None or not isinstance(msg.author, discord.Member):
            return
        query, elsewhere = self._request_query(msg)
        if elsewhere:
            req = self.m.store.setting(msg.guild.id, "request_channel")
            try:
                await msg.reply(f"🎵 노래 신청은 <#{req}> 에서 제목만 써 주세요!", mention_author=False,
                                delete_after=15)
            except discord.HTTPException:
                pass
            return
        if not query:
            return
        if len(query) > 300:
            query = query[:300]
        try:
            try:
                await msg.add_reaction("🔎")
            except discord.HTTPException:
                pass
            p, (tracks, name) = await asyncio.gather(
                self._player_for_member(msg.guild, msg.author, msg.channel, connect=True),
                self.m.resolver.search(query, msg.author.id))
            pos = await p.enqueue(tracks)
            text = self._added_text(tracks, name, pos, False)
        except (UserError, ResolveError, ValueError) as e:
            text = f"⚠️ {e}"
        except Exception as e:
            log.exception("채팅 노래 신청 오류")
            text = f"⚠️ 오류가 났어요: `{type(e).__name__}: {str(e)[:150]}`"
        try:
            await msg.reply(text, mention_author=False, suppress_embeds=True)
        except discord.HTTPException:
            pass
        try:
            await msg.remove_reaction("🔎", self.bot.user)
        except discord.HTTPException:
            pass

    @app_commands.command(name="songchannel", description="이 채널을 노래 신청 채널로 (채팅에 제목만 쓰면 바로 추가)")
    @app_commands.describe(create="이 이름으로 새 채널을 만들어서 신청 채널로 (예: 바니블로니_노래)",
                           off="True 로 하면 신청 채널 해제")
    async def songchannel(self, it: discord.Interaction, create: str | None = None, off: bool = False) -> None:
        if it.guild is None:
            raise UserError("서버 안에서만 쓸 수 있어요.")
        perms = getattr(it.user, "guild_permissions", None)
        if not perms or not (perms.manage_guild or perms.manage_channels):
            raise UserError("서버 관리 또는 채널 관리 권한이 있어야 바꿀 수 있어요.")
        store = self.m.store
        if off:
            store.set_setting(it.guild_id, "request_channel", None)
            await reply(it, "🎵 노래 신청 채널을 해제했어요. 이제 어느 채널에서든 `@봇 제목` 이나 `!p 제목` 으로 신청돼요.")
            return
        cid = it.channel_id
        if create:
            name = re.sub(r"\s+", "-", create.strip())[:90]
            ch = discord.utils.get(it.guild.text_channels, name=name)
            if ch is None:
                parent = getattr(it.channel, "category", None)
                try:
                    ch = await it.guild.create_text_channel(
                        name, category=parent, reason=f"노래 신청 채널 (/songchannel, {it.user})",
                        topic="🎵 노래 제목이나 유튜브·스포티파이 링크만 쓰면 바로 틀어 줘요. 잡담은 # 이나 // 로 시작!")
                except discord.Forbidden:
                    raise UserError(f"봇에게 **채널 관리** 권한이 없어서 `{name}` 채널을 못 만들었어요. "
                                    f"직접 채널을 만들고 그 채널에서 `/songchannel` 을 써 주세요.")
            cid = ch.id
        store.set_setting(it.guild_id, "request_channel", cid)
        text = (f"🎵 이제 <#{cid}> 에 **노래 제목이나 링크만 쓰면** 바로 대기열에 들어가요!\n"
                "-# 잡담은 `#` 이나 `//` 로 시작하면 무시해요. 이제 다른 채널의 채팅 신청은 받지 않아요 "
                "(슬래시 명령은 어디서나 돼요).")
        if not self.bot.intents.message_content:
            text += ("\n⚠️ 지금은 개발자 포털에서 **MESSAGE CONTENT INTENT** 가 꺼져 있어서 제목만 쓰는 건 안 되고 "
                     "`@봇 제목` 만 돼요. 포털 → Bot → Privileged Gateway Intents 에서 켠 뒤 웹에서 봇 재시작!")
        await reply(it, text)

    @app_commands.command(name="play", description="노래 재생 (검색어, 유튜브/스포티파이 링크, 재생목록)")
    @app_commands.describe(query="노래 제목 또는 유튜브/스포티파이 링크")
    async def play(self, it: discord.Interaction, query: str) -> None:
        await self._play(it, query, front=False)

    @app_commands.command(name="playnext", description="다음 순서로 끼워넣기")
    @app_commands.describe(query="노래 제목 또는 링크")
    async def playnext(self, it: discord.Interaction, query: str) -> None:
        await self._play(it, query, front=True)

    @app_commands.command(name="search", description="유튜브에서 검색해서 골라 재생")
    async def search(self, it: discord.Interaction, query: str) -> None:
        await it.response.defer(thinking=True, ephemeral=True)
        results = await self.m.resolver.search_many(query, 8)
        if not results:
            raise UserError("검색 결과가 없어요.")
        view = discord.ui.View(timeout=120)
        view.add_item(SearchSelect(self, results))
        await it.followup.send(f"🔎 **{query}** 검색 결과", view=view, ephemeral=True)

    @app_commands.command(name="skip", description="다음 곡으로 (크로스페이드 적용)")
    async def skip(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        await it.response.defer()
        await p.skip()
        await reply(it, "⏭️ 건너뛰기!")

    @app_commands.command(name="previous", description="이전 곡 다시 재생")
    async def previous(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        await it.response.defer()
        ok = await p.previous()
        await reply(it, "⏮️ 이전 곡!" if ok else "이전 곡이 없어요.")

    @app_commands.command(name="stop", description="재생을 멈추고 대기열 비우기")
    async def stop(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        await p.stop()
        await reply(it, "⏹️ 정지했어요.")

    @app_commands.command(name="pause", description="일시정지")
    async def pause(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        await reply(it, "⏸️ 일시정지" if p.pause() else "이미 멈춰 있어요.")
        await p.refresh_panel(force=True)

    @app_commands.command(name="resume", description="다시 재생")
    async def resume(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        await reply(it, "▶️ 다시 재생" if p.resume() else "일시정지 상태가 아니에요.")
        await p.refresh_panel(force=True)

    @app_commands.command(name="join", description="내 음성 채널로 부르기")
    async def join(self, it: discord.Interaction) -> None:
        p = await self.player_for(it, connect=True)
        await reply(it, f"👋 {p.vc.channel.mention} 입장!")

    @app_commands.command(name="leave", description="음성 채널에서 나가기")
    async def leave(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        await reply(it, "👋 다음에 또 불러주세요!")
        await p.disconnect()

    @app_commands.command(name="panel", description="DJ 컨트롤 패널 띄우기")
    async def panel(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        await reply(it, "🎧 패널을 띄웠어요.", ephemeral=True)
        await p.resend_panel(it.channel)

    @app_commands.command(name="nowplaying", description="지금 나오는 곡")
    async def nowplaying(self, it: discord.Interaction) -> None:
        from .panel import build_embed

        p = await self.player_for(it)
        await reply(it, embed=build_embed(p), ephemeral=True)

    # ------------------------------------------------------------------ 대기열
    @app_commands.command(name="queue", description="대기열 보기")
    async def queue(self, it: discord.Interaction, page: app_commands.Range[int, 1, 999] = 1) -> None:
        p = await self.player_for(it)
        await reply(it, embed=queue_embed(p, page), ephemeral=True)

    @app_commands.command(name="songlist", description="노래 목록(튼 곡·지금 곡·대기열)을 링크와 함께 텍스트 파일로 받기")
    @app_commands.describe(scope="어떤 곡들을 받을지", private="나만 보기 (기본: 채널에 올림)")
    @app_commands.choices(scope=SONGLIST_SCOPES)
    async def songlist(self, it: discord.Interaction, scope: app_commands.Choice[str] | None = None,
                       private: bool = False) -> None:
        if it.guild is None:
            raise UserError("서버 안에서만 쓸 수 있어요.")
        p = self.m.peek(it.guild.id)
        sc = scope.value if scope else "all"
        played = list(p.history) if p else []
        now = [p.current] if p and p.current else []
        deck = [p.side_track] if p and getattr(p, "side_track", None) else []
        queue = list(p.queue) if p else []
        sections = []
        if sc in ("all", "played"):
            sections.append(("지금까지 튼 곡 (최근 50곡)", played))
        if sc in ("all", "queue"):
            sections += [("지금 나오는 곡", now), ("DJ 데크에 올려 둔 곡", deck), ("대기열", queue)]
        text, n = songlist_text(f"🎧 {it.guild.name} 노래 목록 · {datetime.now():%Y-%m-%d %H:%M}", sections)
        if not n:
            raise UserError("목록에 넣을 곡이 없어요. 노래를 틀거나 대기열에 넣은 뒤에 써 주세요.")
        await reply(it, f"📄 노래 목록 {n}곡 (제목 · 길이 · 링크)", ephemeral=private,
                    file=songlist_file(text, f"{it.guild.name}-노래목록"))

    @app_commands.command(name="remove", description="대기열에서 곡 빼기")
    @app_commands.describe(index="대기열 번호")
    async def remove(self, it: discord.Interaction, index: app_commands.Range[int, 1, 9999]) -> None:
        p = await self.player_for(it)
        if index > len(p.queue):
            raise UserError(f"대기열은 {len(p.queue)}곡이에요.")
        t = p.remove(index - 1)
        await reply(it, f"🗑️ **{t.display}** 제거")
        await p.refresh_panel(force=True)

    @app_commands.command(name="move", description="대기열 순서 바꾸기")
    @app_commands.rename(from_="from")
    async def move(self, it: discord.Interaction, from_: app_commands.Range[int, 1, 9999],
                   to: app_commands.Range[int, 1, 9999]) -> None:
        p = await self.player_for(it)
        n = len(p.queue)
        if from_ > n or to > n:
            raise UserError(f"대기열은 {n}곡이에요.")
        t = p.move(from_ - 1, to - 1)
        await reply(it, f"↕️ **{t.display}** → {to}번")
        await p.refresh_panel(force=True)

    @app_commands.command(name="shuffle", description="대기열 섞기")
    async def shuffle(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        p.shuffle()
        await reply(it, "🔀 섞었어요!")
        await p.refresh_panel(force=True)

    @app_commands.command(name="clear", description="대기열 비우기 (지금 곡은 계속)")
    async def clear(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        n = p.clear_queue()
        await reply(it, f"🧹 {n}곡 비웠어요.")
        await p.refresh_panel(force=True)

    @app_commands.command(name="repeat", description="반복 모드")
    @app_commands.choices(mode=REPEAT_CHOICES)
    async def repeat(self, it: discord.Interaction, mode: app_commands.Choice[str]) -> None:
        p = await self.player_for(it)
        p.set_repeat(mode.value)
        await reply(it, f"🔁 반복: **{mode.name}**")
        await p.refresh_panel(force=True)

    @app_commands.command(name="autoplay", description="대기열이 끝나면 비슷한 곡 자동 재생")
    async def autoplay(self, it: discord.Interaction, on: bool) -> None:
        p = await self.player_for(it)
        p.set_autoplay(on)
        await reply(it, f"♾️ 자동재생 **{'켬' if on else '끔'}**")
        await p.refresh_panel(force=True)

    @app_commands.command(name="volume", description="볼륨 (0~200%)")
    async def volume(self, it: discord.Interaction, percent: app_commands.Range[int, 0, 200]) -> None:
        p = await self.player_for(it)
        v = p.set_volume(percent)
        await reply(it, f"🔈 볼륨 **{v}%**")
        await p.refresh_panel(force=True)

    @app_commands.command(name="seek", description="원하는 위치로 이동 (예: 1:23, 90, +10, -15)")
    async def seek(self, it: discord.Interaction, time: str) -> None:
        p = await self.player_for(it)
        if p.current is None:
            raise UserError("재생 중인 곡이 없어요.")
        sec = parse_time(time, p.position())
        await it.response.defer()
        await p.seek(sec)
        await reply(it, f"⏩ **{fmt_time(sec)}** 로 이동")

    # ------------------------------------------------------------------ DJ: 믹싱
    @app_commands.command(name="crossfade", description="곡 사이 크로스페이드 (0=끄기, 최대 12초)")
    async def crossfade(self, it: discord.Interaction, seconds: app_commands.Range[float, 0, 12]) -> None:
        p = await self.player_for(it)
        s = p.set_crossfade(seconds)
        await reply(it, f"🎚️ 크로스페이드 **{s:g}초**" if s else "🎚️ 크로스페이드 끔 (갭리스 재생)")
        await p.refresh_panel(force=True)

    @app_commands.command(name="speed", description="재생 속도 (음정 유지, 0.5~2.0)")
    async def speed(self, it: discord.Interaction, value: app_commands.Range[float, 0.5, 2.0]) -> None:
        p = await self.player_for(it)
        p.effects.speed = round(value, 3)
        await it.response.defer()
        await p.apply_effects()
        await reply(it, f"⏩ 속도 **{value:.2f}x**")

    @app_commands.command(name="pitch", description="음정 (반음 단위, 속도 유지, -12~+12)")
    async def pitch(self, it: discord.Interaction, semitones: app_commands.Range[float, -12, 12]) -> None:
        p = await self.player_for(it)
        p.effects.pitch = round(semitones, 2)
        await it.response.defer()
        await p.apply_effects()
        await reply(it, f"🎼 피치 **{semitones:+g}** 반음")

    @app_commands.command(name="tone", description="베이스 / 트레블 조절 (dB, -15~+15)")
    async def tone(self, it: discord.Interaction,
                   bass: app_commands.Range[float, -15, 15] | None = None,
                   treble: app_commands.Range[float, -15, 15] | None = None) -> None:
        p = await self.player_for(it)
        if bass is not None:
            p.effects.bass = round(bass, 1)
        if treble is not None:
            p.effects.treble = round(treble, 1)
        await it.response.defer()
        await p.apply_effects()
        await reply(it, f"🥁 베이스 **{p.effects.bass:+g}dB** · ✨ 트레블 **{p.effects.treble:+g}dB**")

    async def _scene_autocomplete(self, it: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        cur = current.strip().lower()
        out = []
        for k, label in SCENE_LABELS.items():
            genre = GENRE_LABELS[SCENE_GENRE[k]].split(" ", 1)[1]
            name = f"{genre} · {label.split(' ', 1)[1]}"
            if not cur or cur in name.lower() or cur in k:
                out.append(app_commands.Choice(name=name, value=k))
        return out[:25]

    @app_commands.command(name="scene", description="장르별 사운드 프리셋 (장르나 이름으로 검색)")
    @app_commands.describe(name="예: 힙합, 트랩, K-POP, EDM, 재즈, 로파이 …")
    @app_commands.autocomplete(name=_scene_autocomplete)
    async def scene(self, it: discord.Interaction, name: str) -> None:
        if name not in BUILTIN_SCENES:  # 자동완성 대신 글자를 직접 친 경우 이름으로 찾기
            hit = [k for k, v in SCENE_LABELS.items() if name.strip() and name.strip() in v]
            if not hit:
                raise UserError("그런 프리셋이 없어요. 장르 이름을 치면 목록이 나와요.")
            name = hit[0]
        p = await self.player_for(it)
        on = p.toggle_scene(name)
        await it.response.defer()
        await p.apply_effects()
        if on:
            await reply(it, f"{SCENE_LABELS[name]} ({GENRE_LABELS[SCENE_GENRE[name]]}) 적용! → {p.effects.describe()}"
                            "\n-# 같은 씬을 한 번 더 고르면 꺼져요.")
        else:
            await reply(it, f"{SCENE_LABELS[name]} 씬 끔 — 원래 소리로 돌아왔어요.")

    @app_commands.command(name="reset", description="모든 이펙트/EQ/속도/피치 초기화")
    async def reset(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        p.effects.reset()
        await it.response.defer()
        await p.apply_effects()
        await reply(it, "🧹 원래 소리로 돌아왔어요.")

    # ---- /fx ----
    fx = app_commands.Group(name="fx", description="DJ 이펙트")

    async def _fx_autocomplete(self, it: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        cur = current.lower()
        p = self.m.peek(it.guild_id) if it.guild_id else None
        active = set(p.effects.active) if p else set()
        out = []
        for f in FX.values():
            if cur in f.key or cur in f.label.lower():
                mark = "✅ " if f.key in active else ""
                out.append(app_commands.Choice(name=f"{mark}{f.emoji} {f.label} — {f.desc}"[:100], value=f.key))
        return out[:25]

    @fx.command(name="toggle", description="이펙트 켜기/끄기")
    @app_commands.autocomplete(effect=_fx_autocomplete)
    async def fx_toggle(self, it: discord.Interaction, effect: str) -> None:
        if effect not in FX:
            raise UserError("목록에서 골라주세요.")
        p = await self.player_for(it)
        on = p.effects.toggle(effect)
        await it.response.defer()
        await p.apply_effects()
        f = FX[effect]
        await reply(it, f"{f.emoji} **{f.label}** {'ON' if on else 'OFF'}")

    @fx.command(name="clear", description="이펙트 모두 끄기 (EQ/속도는 유지)")
    async def fx_clear(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        p.effects.active.clear()
        await it.response.defer()
        await p.apply_effects()
        await reply(it, "🎛️ 이펙트를 모두 껐어요.")

    @fx.command(name="list", description="사용 가능한 이펙트 목록")
    async def fx_list(self, it: discord.Interaction) -> None:
        lines = [f"{f.emoji} `{f.key}` **{f.label}** — {f.desc}" for f in FX.values()]
        await reply(it, embed=discord.Embed(title="🎛️ 이펙트", description="\n".join(lines),
                                            color=discord.Color.purple()), ephemeral=True)

    # ---- /eq ----
    eq = app_commands.Group(name="eq", description="10밴드 이퀄라이저")

    @eq.command(name="band", description="밴드 하나 조절 (dB, -12~+12)")
    @app_commands.choices(band=EQ_CHOICES)
    async def eq_band(self, it: discord.Interaction, band: app_commands.Choice[int],
                      gain: app_commands.Range[float, -12, 12]) -> None:
        p = await self.player_for(it)
        p.effects.eq[band.value] = round(gain, 1)
        await it.response.defer()
        await p.apply_effects()
        await reply(it, f"🎚️ {band.name} → **{gain:+g}dB**\n{self._eq_text(p)}")

    @eq.command(name="preset", description="EQ 프리셋")
    @app_commands.choices(name=EQ_PRESET_CHOICES)
    async def eq_preset(self, it: discord.Interaction, name: app_commands.Choice[str]) -> None:
        p = await self.player_for(it)
        p.effects.eq = [float(x) for x in EQ_PRESETS[name.value]]
        await it.response.defer()
        await p.apply_effects()
        await reply(it, f"🎚️ EQ 프리셋 **{name.value}**\n{self._eq_text(p)}")

    @eq.command(name="show", description="현재 EQ 보기")
    async def eq_show(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        await reply(it, self._eq_text(p), ephemeral=True)

    @staticmethod
    def _eq_text(p: GuildPlayer) -> str:
        rows = []
        for label, g in zip(EQ_LABELS, p.effects.eq):
            n = int(round(g))
            bar = ("◀" * min(12, -n)).rjust(12) + "┃" + ("▶" * min(12, n)).ljust(12) if n else " " * 12 + "┃" + " " * 12
            rows.append(f"{label:>6} {bar} {g:+.1f}")
        return "```\n" + "\n".join(rows) + "\n```"

    # ---- /preset ----
    preset = app_commands.Group(name="preset", description="내 사운드 프리셋 저장/불러오기")

    async def _preset_autocomplete(self, it: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        names = self.m.store.presets(it.guild_id) if it.guild_id else {}
        return [app_commands.Choice(name=n, value=n) for n in names if current.lower() in n.lower()][:25]

    @preset.command(name="save", description="지금 효과 설정을 이름 붙여 저장")
    async def preset_save(self, it: discord.Interaction, name: str) -> None:
        p = await self.player_for(it)
        name = name.strip()
        if not PRESET_NAME_RE.match(name):
            raise UserError("이름은 1~32자 한글/영문/숫자/공백/-/_ 만 가능해요.")
        if p.effects.is_default():
            raise UserError("저장할 효과가 없어요. 먼저 이펙트/EQ를 바꿔보세요.")
        if name not in self.m.store.presets(it.guild_id) and len(self.m.store.presets(it.guild_id)) >= 15:
            raise UserError("프리셋은 서버당 15개까지예요. `/preset delete` 로 정리해 주세요.")
        self.m.store.save_preset(it.guild_id, name, p.effects.to_dict())
        await reply(it, f"💾 프리셋 **{name}** 저장: {p.effects.describe()}")
        await p.refresh_panel(force=True)

    @preset.command(name="load", description="저장한 프리셋 불러오기")
    @app_commands.autocomplete(name=_preset_autocomplete)
    async def preset_load(self, it: discord.Interaction, name: str) -> None:
        p = await self.player_for(it)
        data = self.m.store.presets(it.guild_id).get(name)
        if data is None:
            raise UserError("그런 프리셋이 없어요.")
        p.effects = EffectState.from_dict(data)
        await it.response.defer()
        await p.apply_effects()
        await reply(it, f"💾 **{name}** → {p.effects.describe()}")

    @preset.command(name="list", description="저장된 프리셋 목록")
    async def preset_list(self, it: discord.Interaction) -> None:
        names = self.m.store.presets(it.guild_id)
        if not names:
            await reply(it, "저장된 프리셋이 없어요. `/preset save` 로 만들어 보세요.", ephemeral=True)
            return
        lines = [f"💾 **{n}** — {EffectState.from_dict(d).describe()}" for n, d in names.items()]
        await reply(it, "\n".join(lines)[:1900], ephemeral=True)

    @preset.command(name="delete", description="프리셋 삭제")
    @app_commands.autocomplete(name=_preset_autocomplete)
    async def preset_delete(self, it: discord.Interaction, name: str) -> None:
        p = await self.player_for(it)
        if not self.m.store.delete_preset(it.guild_id, name):
            raise UserError("그런 프리셋이 없어요.")
        await reply(it, f"🗑️ 프리셋 **{name}** 삭제")
        await p.refresh_panel(force=True)

    # ---- /sfx ----
    sfx = app_commands.Group(name="sfx", description="효과음 (음악 위에 겹쳐 재생)")

    async def _sfx_autocomplete(self, it: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        p = self.m.peek(it.guild_id) if it.guild_id else None
        if p is None:
            return []
        return [app_commands.Choice(name=label[:100], value=key[:100])
                for key, label in p.sfx_names().items() if current.lower() in label.lower() + key.lower()][:25]

    @sfx.command(name="play", description="효과음 재생 (에어혼, 사이렌, sfx 폴더의 파일 등)")
    @app_commands.autocomplete(name=_sfx_autocomplete)
    async def sfx_play(self, it: discord.Interaction, name: str) -> None:
        p = await self.player_for(it, connect=True)
        label = p.play_sfx(name)
        await reply(it, f"📯 {label}!", ephemeral=True)

    @sfx.command(name="volume", description="효과음 볼륨 (0~200%)")
    async def sfx_volume(self, it: discord.Interaction, percent: app_commands.Range[int, 0, 200]) -> None:
        p = await self.player_for(it)
        v = p.set_sfx_volume(percent)
        await reply(it, f"📯 효과음 볼륨 **{v}%**")
        await p.refresh_panel(force=True)

    # ---- /customfx (관리자) ----
    customfx = app_commands.Group(name="customfx", description="FFmpeg 필터를 직접 입력 (고급)",
                                  default_permissions=discord.Permissions(manage_guild=True))

    @customfx.command(name="set", description="예: aecho=0.8:0.9:500:0.3,bass=g=6  (허용된 오디오 필터만)")
    async def customfx_set(self, it: discord.Interaction, chain: str) -> None:
        p = await self.player_for(it)
        chain = validate_custom_chain(chain)
        await it.response.defer()
        err = await asyncio.get_running_loop().run_in_executor(None, test_chain_with_ffmpeg, self.m.cfg.ffmpeg, chain)
        if err:
            raise UserError(f"FFmpeg가 이 필터를 거부했어요: `{err}`")
        p.effects.custom = chain
        await p.apply_effects()
        await reply(it, f"🛠️ 커스텀 필터 적용: `{chain}`")

    @customfx.command(name="clear", description="커스텀 필터 끄기")
    async def customfx_clear(self, it: discord.Interaction) -> None:
        p = await self.player_for(it)
        p.effects.custom = ""
        await it.response.defer()
        await p.apply_effects()
        await reply(it, "🛠️ 커스텀 필터를 껐어요.")

    # ------------------------------------------------------------------ DJ 도구
    @app_commands.command(name="bpm", description="지금 곡의 BPM / 키 보기, 또는 BPM 직접 지정")
    @app_commands.describe(value="BPM을 직접 넣기 (비우면 보기, 0 = 자동 분석으로)")
    async def bpm(self, it: discord.Interaction, value: app_commands.Range[float, 0, 250] | None = None) -> None:
        p = await self.player_for(it)
        if value is not None:
            p.set_bpm(None if value == 0 else value)
        b, src = p.dj_bpm()
        k, cam = p.dj_key()
        if not b and not k:
            await reply(it, "🎼 아직 분석 중이에요 (곡이 8초쯤 나오면 보여요). `/bpm value:128` 처럼 직접 넣을 수도 있어요.",
                        ephemeral=True)
            return
        parts = []
        if b:
            parts.append(f"**{b:g} BPM** ({'직접 지정' if src == 'tap' else '자동 분석'})")
        if k:
            parts.append(f"키 **{k}** (Camelot {cam})")
        await reply(it, "🎼 " + " · ".join(parts) + "\n-# 자동 분석은 근삿값이에요. 반/두 배로 나오면 `/bpm value:` 로 고쳐 주세요.")

    @app_commands.command(name="loop", description="지금 나오는 부분을 박자 단위로 반복 (끄기 = off)")
    @app_commands.choices(beats=[app_commands.Choice(name=n, value=v) for n, v in [
        ("끄기", "off"), ("1/4박", "0.25"), ("1/2박", "0.5"), ("1박", "1"), ("2박", "2"), ("4박 (1마디)", "4"),
        ("8박 (2마디)", "8"), ("16박 (4마디)", "16")]])
    async def loop_cmd(self, it: discord.Interaction, beats: app_commands.Choice[str]) -> None:
        p = await self.player_for(it)
        if beats.value == "off":
            p.loop_off()
            await reply(it, "🔁 루프 해제")
            return
        p.loop_on(float(beats.value))
        b, _ = p.dj_bpm()
        await reply(it, f"🔁 {beats.name} 루프!" + ("" if b else " (BPM을 몰라서 120 기준)"))

    @app_commands.command(name="transition", description="DJ 전환 효과로 지금 곡을 끝내고 다음 곡으로")
    @app_commands.choices(kind=[app_commands.Choice(name=v, value=k) for k, v in TRANSITIONS.items()])
    async def transition(self, it: discord.Interaction, kind: app_commands.Choice[str]) -> None:
        p = await self.player_for(it)
        await it.response.defer()
        await p.transition(kind.value)
        await reply(it, f"{kind.name} → 다음 곡!")

    playlist = app_commands.Group(name="playlist", description="재생목록(셋리스트) 저장/불러오기")

    async def _pl_autocomplete(self, it: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        names = self.m.store.playlists(it.guild_id) if it.guild_id else {}
        return [app_commands.Choice(name=f"{n} ({len(v)}곡)"[:100], value=n)
                for n, v in names.items() if current.lower() in n.lower()][:25]

    @playlist.command(name="save", description="지금 곡 + 대기열을 이름 붙여 저장")
    async def playlist_save(self, it: discord.Interaction, name: str) -> None:
        p = await self.player_for(it)
        if not PRESET_NAME_RE.match(name.strip()):
            raise UserError("이름은 1~32자 한글/영문/숫자/공백/-/_ 만 가능해요.")
        n = p.save_playlist(name)
        await reply(it, f"💾 재생목록 **{name.strip()}** 저장 ({n}곡)")

    @playlist.command(name="load", description="저장한 재생목록을 대기열에 추가")
    @app_commands.autocomplete(name=_pl_autocomplete)
    async def playlist_load(self, it: discord.Interaction, name: str) -> None:
        await it.response.defer()
        p = await self.player_for(it, connect=True)
        n = await p.load_playlist(name)
        await reply(it, f"📂 **{name}** {n}곡 추가")

    @playlist.command(name="list", description="저장한 재생목록 보기")
    async def playlist_list(self, it: discord.Interaction) -> None:
        names = self.m.store.playlists(it.guild_id)
        if not names:
            await reply(it, "저장한 재생목록이 없어요. `/playlist save` 로 만들어 보세요.", ephemeral=True)
            return
        await reply(it, "\n".join(f"📂 **{n}** — {len(v)}곡" for n, v in names.items())[:1900], ephemeral=True)

    @playlist.command(name="export", description="저장한 재생목록을 링크와 함께 텍스트 파일로 받기")
    @app_commands.autocomplete(name=_pl_autocomplete)
    async def playlist_export(self, it: discord.Interaction, name: str, private: bool = False) -> None:
        if it.guild is None:
            raise UserError("서버 안에서만 쓸 수 있어요.")
        data = self.m.store.playlists(it.guild_id).get(name)
        if not data:
            raise UserError("그런 재생목록이 없어요.")
        text, n = songlist_text(f"📂 재생목록: {name}", [(name, [track_from_dict(d) for d in data])])
        await reply(it, f"📂 재생목록 **{name}** {n}곡", ephemeral=private, file=songlist_file(text, name))

    @playlist.command(name="delete", description="재생목록 삭제")
    @app_commands.autocomplete(name=_pl_autocomplete)
    async def playlist_delete(self, it: discord.Interaction, name: str) -> None:
        await self.player_for(it)
        if not self.m.store.delete_playlist(it.guild_id, name):
            raise UserError("그런 재생목록이 없어요.")
        await reply(it, f"🗑️ 재생목록 **{name}** 삭제")

    # ------------------------------------------------------------------ 도움말
    @app_commands.command(name="help", description="DJ 봇 사용법")
    async def help(self, it: discord.Interaction) -> None:
        e = discord.Embed(title="🎧 DJ 봇 사용법", color=discord.Color.blurple())
        e.add_field(name="▶️ 재생", inline=False, value=(
            "`/play` 검색어·유튜브·스포티파이 링크(곡/앨범/플레이리스트)\n"
            "`/playnext` 다음 곡으로 끼워넣기 · `/search` 골라서 재생\n"
            "💬 채팅으로: `/songchannel` 로 정한 신청 채널에 **제목만** 쓰면 추가 (신청 채널이 없으면 `@봇 제목` · `!p 제목`)\n"
            "`/skip` `/previous` `/pause` `/resume` `/stop` `/seek 1:23`"))
        e.add_field(name="📜 대기열", inline=False, value=(
            "`/queue` `/remove` `/move` `/shuffle` `/clear` `/repeat` `/autoplay`\n"
            "`/songlist` 튼 곡·대기열 목록을 링크와 함께 파일로 받기 · `/playlist export` 저장한 재생목록 받기"))
        e.add_field(name="🎚️ DJ 믹싱", inline=False, value=(
            "`/crossfade 6` 곡 사이 크로스페이드 · `/volume`\n"
            "`/speed 1.2` 속도 · `/pitch 3` 음정 · `/tone bass:8 treble:-2`\n"
            "`/eq band` `/eq preset` 10밴드 EQ"))
        e.add_field(name="🎛️ 이펙트", inline=False, value=(
            "`/fx toggle` 나이트코어·8D·리버브·로파이·보컬제거 등 23종 (여러 개 동시 적용)\n"
            "`/scene 장르` 장르별 프리셋 72개 · `/preset save/load` 내 조합 저장\n"
            "`/sfx play` 에어혼·사이렌·빌드업 등 효과음 겹치기 (sfx 폴더에 mp3 넣으면 추가)\n"
            "`/customfx set` FFmpeg 필터 직접 입력 (관리자)"))
        e.add_field(name="💿 DJ 도구", inline=False, value=(
            "`/bpm` BPM·키 자동 분석 · `/loop 4박` 박자 루프 · `/transition` 브레이크·스핀백·에코 아웃\n"
            "`/playlist save/load` 셋리스트 저장 · 필터 노브·아이솔레이터·핫큐·롤·녹음은 웹 컨트롤러 **DJ 탭**"))
        e.add_field(name="🕹️ 패널", inline=False, value="`/panel` 버튼·메뉴로 전부 조작할 수 있는 DJ 패널")
        e.set_footer(text="이펙트는 곡을 끊지 않고 바로 바뀌어요.")
        await reply(it, embed=e, ephemeral=True)
