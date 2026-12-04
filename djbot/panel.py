"""디스코드 DJ 컨트롤 패널 (임베드 + 버튼 + 선택 메뉴)."""
from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from .effects import BUILTIN_SCENES, EQ_PRESETS, FX, GENRES, SCENE_LABELS, EffectState, fmt_time

if TYPE_CHECKING:
    from .player import GuildPlayer

REPEAT_LABEL = {"off": "반복 끔", "queue": "전체 반복", "track": "한 곡 반복"}
REPEAT_EMOJI = {"off": "➡️", "queue": "🔁", "track": "🔂"}
SOURCE_LABEL = {"spotify": "Spotify → YouTube", "youtube": "YouTube", "soundcloud": "SoundCloud", "web": "웹"}


def progress_bar(pos: float, dur: float | None, width: int = 18) -> str:
    if not dur:
        return "🔴 LIVE " + "▬" * (width - 4)
    ratio = max(0.0, min(1.0, pos / dur))
    i = int(ratio * (width - 1))
    return "▬" * i + "🔘" + "─" * (width - 1 - i)


def build_embed(p: "GuildPlayer") -> discord.Embed:
    t = p.current
    if p.vc is None:
        e = discord.Embed(title="🎧 DJ 패널", description="연결 종료됨. `/play` 로 다시 시작하세요.",
                          color=discord.Color.dark_grey())
        return e
    if t is None:
        e = discord.Embed(title="🎧 DJ 패널", description="재생 중인 곡이 없어요.\n`/play 노래제목` 또는 유튜브·스포티파이 링크를 넣어보세요!",
                          color=discord.Color.dark_grey())
    else:
        state = "⏳ 불러오는 중…" if p.loading else ("⏸️ 일시정지" if p.is_paused else "▶️ 재생 중")
        color = discord.Color.green() if t.source == "spotify" else discord.Color.red()
        if p.is_paused:
            color = discord.Color.orange()
        pos = p.position()
        title = t.title if len(t.title) <= 200 else t.title[:197] + "…"
        desc = f"### [{title}]({t.link})\n" if t.link else f"### {title}\n"
        if t.author:
            desc += f"{t.author}\n"
        desc += f"\n{state}\n`{fmt_time(pos)}` {progress_bar(pos, t.duration)} `{fmt_time(t.duration)}`"
        tempo = p.effects.tempo()
        if abs(tempo - 1) > 1e-3 and t.duration:
            desc += f"\n-# 실제 재생 시간 약 {fmt_time(t.duration / tempo)} ({tempo:.2f}배속)"
        e = discord.Embed(description=desc, color=color)
        e.set_author(name="🎧 Now Playing")
        if t.thumbnail:
            e.set_thumbnail(url=t.thumbnail)

    e.add_field(name="🔈 볼륨", value=f"{p.volume}%", inline=True)
    e.add_field(name=f"{REPEAT_EMOJI[p.repeat]} 반복", value=REPEAT_LABEL[p.repeat], inline=True)
    e.add_field(name="🎚️ 크로스페이드", value=f"{p.crossfade:g}초" if p.crossfade else "끔", inline=True)
    e.add_field(name="♾️ 자동재생", value="켬" if p.autoplay else "끔", inline=True)
    e.add_field(name="📯 효과음 볼륨", value=f"{round(p.mixer.sfx_volume * 100)}%", inline=True)
    e.add_field(name="📜 대기열", value=f"{len(p.queue)}곡", inline=True)
    bpm, _ = p.dj_bpm()
    key, cam = p.dj_key()
    if bpm or key:
        e.add_field(name="🎼 BPM · 키", value=" · ".join(x for x in (f"{bpm:g} BPM" if bpm else "", f"{key} ({cam})" if key else "") if x), inline=True)
    if p.mixer.looper.active:
        e.add_field(name="🔁 루프", value=f"{p.mixer.looper.beats:g}박", inline=True)
    if p.mixer.recorder is not None:
        e.add_field(name="⏺️ 녹음 중", value=f"{int(p.mixer.recorder.seconds // 60)}분", inline=True)
    e.add_field(name="🎛️ 이펙트", value=p.effects.describe()[:1024], inline=False)
    if p.queue:
        lines = [f"`{i}.` {q.display[:60]} `{fmt_time(q.duration)}`" for i, q in enumerate(p.queue[:4], 1)]
        if len(p.queue) > 4:
            lines.append(f"…외 {len(p.queue) - 4}곡")
        e.add_field(name="⏭️ 다음 곡", value="\n".join(lines)[:1024], inline=False)
    if t is not None:
        foot = f"소스: {SOURCE_LABEL.get(t.source, t.source)}"
        if t.requester_id:
            m = p.guild.get_member(t.requester_id)
            if m:
                foot = f"신청: {m.display_name} · " + foot
        elif t.requester_id is None and p.autoplay:
            foot = "자동재생 추천 · " + foot
        e.set_footer(text=foot)
    return e


def queue_embed(p: "GuildPlayer", page: int = 1) -> discord.Embed:
    per = 15
    pages = max(1, (len(p.queue) + per - 1) // per)
    page = max(1, min(page, pages))
    start = (page - 1) * per
    lines = []
    if p.current:
        lines.append(f"**▶️ {p.current.display[:80]}** `{fmt_time(p.position())}/{fmt_time(p.current.duration)}`\n")
    for i, t in enumerate(p.queue[start:start + per], start + 1):
        lines.append(f"`{i}.` {t.display[:70]} `{fmt_time(t.duration)}`")
    if not p.queue:
        lines.append("대기열이 비어 있어요.")
    total = sum(t.duration or 0 for t in p.queue)
    e = discord.Embed(title="📜 대기열", description="\n".join(lines)[:4000], color=discord.Color.blurple())
    e.set_footer(text=f"{page}/{pages} 페이지 · {len(p.queue)}곡 · 총 {fmt_time(total)}")
    return e


def check_control(p: "GuildPlayer", member: discord.Member) -> str | None:
    """조작 권한 확인. 문제가 있으면 에러 메시지."""
    if not isinstance(member, discord.Member):
        return "서버에서만 쓸 수 있어요."
    cfg = p.cfg
    if cfg.dj_role and not member.guild_permissions.manage_guild:
        if not any(r.name == cfg.dj_role or str(r.id) == cfg.dj_role for r in member.roles):
            return f"`{cfg.dj_role}` 역할이 있어야 조작할 수 있어요."
    if p.vc and p.vc.channel and (not member.voice or member.voice.channel != p.vc.channel):
        return f"{p.vc.channel.mention} 에 들어와야 조작할 수 있어요."
    return None


class PanelView(discord.ui.View):
    def __init__(self, player: "GuildPlayer") -> None:
        super().__init__(timeout=None)
        self.p = player
        self.fx_select = FxSelect(player)
        self.scene_select = SceneSelect(player)
        self.sfx_select = SfxSelect(player)
        self.add_item(self.fx_select)
        self.add_item(self.scene_select)
        self.add_item(self.sfx_select)
        self.sync()

    def sync(self) -> None:
        p = self.p
        self.pause_btn.emoji = "▶️" if p.is_paused else "⏸️"
        self.pause_btn.style = discord.ButtonStyle.success if p.is_paused else discord.ButtonStyle.secondary
        self.repeat_btn.emoji = REPEAT_EMOJI[p.repeat]
        self.repeat_btn.style = discord.ButtonStyle.primary if p.repeat != "off" else discord.ButtonStyle.secondary
        self.auto_btn.style = discord.ButtonStyle.primary if p.autoplay else discord.ButtonStyle.secondary
        self.prev_btn.disabled = not p.history
        self.fx_select.sync()
        self.scene_select.sync()
        self.sfx_select.sync()

    async def interaction_check(self, it: discord.Interaction) -> bool:
        err = check_control(self.p, it.user)
        if err:
            await it.response.send_message(err, ephemeral=True)
            return False
        if self.p.vc is None:
            await it.response.send_message("봇이 음성 채널에 없어요. `/play` 로 시작하세요.", ephemeral=True)
            return False
        self.p.text_channel = it.channel
        return True

    async def _done(self, it: discord.Interaction) -> None:
        self.sync()
        if not it.response.is_done():
            await it.response.edit_message(embed=build_embed(self.p), view=self)
        else:
            await self.p.refresh_panel(force=True)

    # ---- 1행: 재생 조작 ----
    @discord.ui.button(emoji="⏮️", style=discord.ButtonStyle.secondary, row=0)
    async def prev_btn(self, it: discord.Interaction, _b: discord.ui.Button) -> None:
        await it.response.defer()
        await self.p.previous()
        await self._done(it)

    @discord.ui.button(emoji="⏸️", style=discord.ButtonStyle.secondary, row=0)
    async def pause_btn(self, it: discord.Interaction, _b: discord.ui.Button) -> None:
        if not self.p.pause():
            self.p.resume()
        await self._done(it)

    @discord.ui.button(emoji="⏭️", style=discord.ButtonStyle.secondary, row=0)
    async def skip_btn(self, it: discord.Interaction, _b: discord.ui.Button) -> None:
        await it.response.defer()
        await self.p.skip()
        await self._done(it)

    @discord.ui.button(emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
    async def stop_btn(self, it: discord.Interaction, _b: discord.ui.Button) -> None:
        await it.response.defer()
        await self.p.stop()
        await self._done(it)

    @discord.ui.button(emoji="🔀", style=discord.ButtonStyle.secondary, row=0)
    async def shuffle_btn(self, it: discord.Interaction, _b: discord.ui.Button) -> None:
        self.p.shuffle()
        await self._done(it)

    # ---- 2행: 모드 / 볼륨 ----
    @discord.ui.button(emoji="➡️", style=discord.ButtonStyle.secondary, row=1)
    async def repeat_btn(self, it: discord.Interaction, _b: discord.ui.Button) -> None:
        self.p.cycle_repeat()
        await self._done(it)

    @discord.ui.button(emoji="🔉", style=discord.ButtonStyle.secondary, row=1)
    async def vol_down(self, it: discord.Interaction, _b: discord.ui.Button) -> None:
        self.p.set_volume(self.p.volume - 10)
        await self._done(it)

    @discord.ui.button(emoji="🔊", style=discord.ButtonStyle.secondary, row=1)
    async def vol_up(self, it: discord.Interaction, _b: discord.ui.Button) -> None:
        self.p.set_volume(self.p.volume + 10)
        await self._done(it)

    @discord.ui.button(emoji="♾️", style=discord.ButtonStyle.secondary, row=1)
    async def auto_btn(self, it: discord.Interaction, _b: discord.ui.Button) -> None:
        self.p.set_autoplay(not self.p.autoplay)
        await self._done(it)

    @discord.ui.button(emoji="📜", style=discord.ButtonStyle.secondary, row=1)
    async def queue_btn(self, it: discord.Interaction, _b: discord.ui.Button) -> None:
        await it.response.send_message(embed=queue_embed(self.p), ephemeral=True)


class FxSelect(discord.ui.Select):
    def __init__(self, p: "GuildPlayer") -> None:
        self.p = p
        opts = [discord.SelectOption(label=f.label, value=f.key, emoji=f.emoji, description=f.desc) for f in FX.values()][:25]
        super().__init__(placeholder="🎛️ 이펙트 켜기/끄기 (여러 개 선택 가능)", min_values=0,
                         max_values=len(opts), options=opts, row=2)

    def sync(self) -> None:
        for o in self.options:
            o.default = o.value in self.p.effects.active
        n = len(self.p.effects.active)
        self.placeholder = f"🎛️ 이펙트 {n}개 켜짐" if n else "🎛️ 이펙트 켜기/끄기 (여러 개 선택 가능)"

    async def callback(self, it: discord.Interaction) -> None:
        self.p.effects.set_active(list(self.values))
        await it.response.defer()
        await self.p.apply_effects()


class SceneSelect(discord.ui.Select):
    def __init__(self, p: "GuildPlayer") -> None:
        self.p = p
        super().__init__(placeholder="💿 DJ 씬 / 내 프리셋 불러오기", min_values=1, max_values=1,
                         options=[discord.SelectOption(label="-", value="-")], row=3)

    def sync(self) -> None:
        # 디스코드 메뉴는 25개까지: 초기화 + 내 프리셋(최대 8) + 장르별 대표 프리셋 1개씩 (전체는 /scene 또는 웹)
        opts = [discord.SelectOption(label="모든 효과 초기화", value="reset", emoji="🧹")]
        for name in list(self.p.store.presets(self.p.guild.id))[:8]:
            opts.append(discord.SelectOption(label=f"프리셋: {name}"[:100], value=f"preset:{name}"[:100], emoji="💾"))
        for g in GENRES:
            if len(opts) >= 25:
                break
            k = g["scenes"][0][0]
            emoji, _, text = SCENE_LABELS[k].partition(" ")
            opts.append(discord.SelectOption(label=f"{g['label']}: {text}"[:100], value=f"scene:{k}", emoji=emoji))
        self.options = opts

    async def callback(self, it: discord.Interaction) -> None:
        v = self.values[0]
        p = self.p
        if v == "reset":
            p.effects.reset()
        elif v.startswith("scene:"):
            p.effects = EffectState.from_dict(BUILTIN_SCENES[v[6:]])
        elif v.startswith("preset:"):
            data = p.store.presets(p.guild.id).get(v[7:])
            if data is None:
                await it.response.send_message("프리셋이 없어요.", ephemeral=True)
                return
            p.effects = EffectState.from_dict(data)
        await it.response.defer()
        await p.apply_effects()


class SfxSelect(discord.ui.Select):
    def __init__(self, p: "GuildPlayer") -> None:
        self.p = p
        super().__init__(placeholder="📯 효과음 재생 (음악 위에 겹쳐서)", min_values=1, max_values=1,
                         options=[discord.SelectOption(label="-", value="-")], row=4)

    def sync(self) -> None:
        opts = []
        for key, label in list(self.p.sfx_names().items())[:25]:
            emoji, _, text = label.partition(" ")
            opts.append(discord.SelectOption(label=text[:100] or key, value=key[:100], emoji=emoji if len(emoji) <= 2 else None))
        self.options = opts

    async def callback(self, it: discord.Interaction) -> None:
        try:
            self.p.play_sfx(self.values[0])
        except ValueError as e:
            await it.response.send_message(str(e), ephemeral=True)
            return
        # 선택 상태를 풀어주기 위해 패널을 다시 그림
        self.sync()
        await it.response.edit_message(view=self.view)


__all__ = ["PanelView", "build_embed", "queue_embed", "check_control", "progress_bar", "EQ_PRESETS"]
