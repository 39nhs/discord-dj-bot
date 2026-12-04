"""디스코드 봇 클라이언트."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Callable

import discord
from discord.ext import commands

from .commands import Music
from .config import Config
from .player import PlayerManager
from .storage import Store

if TYPE_CHECKING:
    pass

log = logging.getLogger("djbot")

INVITE_PERMS = discord.Permissions(view_channel=True, send_messages=True, embed_links=True,
                                   read_message_history=True, manage_messages=True, add_reactions=True,
                                   connect=True, speak=True, use_voice_activation=True)


class DJBot(commands.Bot):
    def __init__(self, cfg: Config, store: Store, on_ready_cb: Callable[["DJBot"], None] | None = None,
                 pads=None, message_content: bool = True) -> None:
        intents = discord.Intents.default()
        intents.voice_states = True
        intents.members = False
        # 채팅에 노래 제목만 써서 신청하려면 메시지 내용을 읽어야 함 (개발자 포털에서 켜야 하는 권한 인텐트).
        # 꺼져 있으면 BotRunner 가 이 인텐트 없이 다시 켠다 (@봇 멘션 신청은 인텐트 없이도 됨).
        intents.message_content = message_content
        super().__init__(command_prefix=commands.when_mentioned, intents=intents,
                         activity=discord.Activity(type=discord.ActivityType.listening, name="/play · /help"))
        self.cfg = cfg
        self.store = store
        self.manager: PlayerManager | None = None
        self.invite_url: str | None = None
        self._on_ready_cb = on_ready_cb
        self._pads = pads
        self._alone_tasks: dict[int, asyncio.Task] = {}

    async def setup_hook(self) -> None:
        self.manager = PlayerManager(self, self.cfg, self.store, self._pads)
        await self.add_cog(Music(self, self.manager))
        if self.cfg.dev_guild_id:
            guild = discord.Object(id=self.cfg.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("개발 서버(%s)에 명령 %d개 동기화", self.cfg.dev_guild_id, len(synced))
        else:
            synced = await self.tree.sync()
            log.info("전역 명령 %d개 동기화 (반영까지 몇 분 걸릴 수 있음)", len(synced))

    async def on_ready(self) -> None:
        log.info("로그인: %s (%s) · FFmpeg: %s", self.user, self.user.id, self.cfg.ffmpeg)
        try:
            app = await self.application_info()
            self.invite_url = discord.utils.oauth_url(app.id, permissions=INVITE_PERMS,
                                                      scopes=("bot", "applications.commands"))
            log.info("서버 초대 링크: %s", self.invite_url)
        except discord.HTTPException:
            pass
        if self._on_ready_cb:
            self._on_ready_cb(self)

    async def on_message(self, message: discord.Message) -> None:
        # 접두사 명령은 안 씀. 채팅 노래 신청은 Music 코그의 on_message 리스너가 처리.
        return

    async def shutdown(self) -> None:
        if self.manager:
            for p in list(self.manager.players.values()):
                try:
                    await p.disconnect()
                except Exception:
                    pass
        await self.close()

    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState,
                                    after: discord.VoiceState) -> None:
        p = self.manager.peek(member.guild.id) if self.manager else None
        if p is None or p.vc is None:
            return
        # 봇이 강제로 끊긴 경우
        if member.id == self.user.id and after.channel is None:
            if not getattr(p, "_reconnecting", False):   # 음성 재연결 중이면 무시
                await p.disconnect()
            return
        ch = p.vc.channel
        humans = [m for m in ch.members if not m.bot]
        gid = member.guild.id
        task = self._alone_tasks.get(gid)
        if not humans and (task is None or task.done()):
            self._alone_tasks[gid] = asyncio.create_task(self._leave_if_alone(p))
        elif humans and task and not task.done():
            task.cancel()

    async def _leave_if_alone(self, p) -> None:
        await asyncio.sleep(60)
        if p.vc and not [m for m in p.vc.channel.members if not m.bot]:
            await p.disconnect("👋 아무도 없어서 나갔어요.")
