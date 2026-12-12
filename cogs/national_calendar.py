"""공휴일 축사와 모든 공화국의 역사를 영구 버튼 및 전송 원장으로 게시한다."""

import asyncio
from datetime import datetime, timezone
import json
import logging
import time

import discord
from discord.ext import commands, tasks

from util.embed import create_embed
from util.economy import active_account
from util.moderation import transaction
from util.nation import ensure_republic
from util.national_history import migrate_history, collect_confirmed_events, collect_anniversaries, queue_history

LOGGER = logging.getLogger(__name__)


class HistoryDetails(discord.ui.View):
    """공개 역사 메시지의 상세 설명을 누른 시민에게만 보여준다."""

    def __init__(self, cog, ident):
        """역사 번호가 바뀌지 않는 영구 버튼을 등록한다."""
        super().__init__(timeout=None)
        self.cog, self.ident = cog, ident
        button = discord.ui.Button(label='자세한 설명 보기', style=discord.ButtonStyle.secondary,
                                   custom_id=f'nexus:{"history-test" if cog.test_mode else "history"}:{ident}:details')
        button.callback = self.details
        self.add_item(button)

    async def details(self, interaction):
        """현재 서버에 재적하는 활성 시민에게만 기록 전문을 비공개로 제공한다."""
        self.cog.require(interaction)
        active_account(self.cog.db.cursor(), self.cog.citizen_id(interaction))
        row = self.cog.db.execute('SELECT * FROM history WHERE id=?', (self.ident,)).fetchone()
        if row is None:
            raise ValueError('역사 기록을 찾을 수 없습니다.')
        description = row['description'] or '추가 설명이 없습니다.'
        pages = [description[index:index+3500] for index in range(0, len(description), 3500)]
        options = {}
        if len(pages) > 1:
            options['view'] = HistoryPages(self.cog, interaction.user.id, row['title'], pages)
        await interaction.response.send_message(embed=create_embed(row['title'][:256], pages[0]), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(), **options)

    async def on_error(self, interaction, error, item):
        """시민 자격이나 조회 실패를 비공개로 안내한다."""
        await self.cog.detail_error(interaction, error)


class HistoryPages(discord.ui.View):
    """긴 설명을 본인 전용 페이지로 나누어 표시한다."""

    def __init__(self, cog, user, title, pages, page=0):
        """조회 시민과 원문을 고정하고 페이지 번호만 바꾼다."""
        super().__init__(timeout=300)
        self.cog, self.user, self.title, self.pages, self.page = cog, user, title, pages, page
        self.previous.disabled = page == 0
        self.following.disabled = page == len(pages)-1

    async def interaction_check(self, interaction):
        """다른 이용자가 개인 역사 설명 화면을 조작하지 못하도록 한다."""
        self.cog.require(interaction)
        active_account(self.cog.db.cursor(), self.cog.citizen_id(interaction))
        return interaction.user.id == self.user

    async def change(self, interaction, direction):
        """공개 메시지를 변경하지 않고 비공개 설명 페이지만 넘긴다."""
        page = self.page + direction
        await interaction.response.edit_message(embed=create_embed(self.title[:256], self.pages[page]),
            view=HistoryPages(self.cog, self.user, self.title, self.pages, page))

    @discord.ui.button(label='이전', style=discord.ButtonStyle.secondary)
    async def previous(self, interaction, button):
        """이전 상세 설명 페이지를 표시한다."""
        await self.change(interaction, -1)

    @discord.ui.button(label='다음', style=discord.ButtonStyle.secondary)
    async def following(self, interaction, button):
        """다음 상세 설명 페이지를 표시한다."""
        await self.change(interaction, 1)

    async def on_error(self, interaction, error, item):
        """설명 페이지 오류를 비공개로 표시한다."""
        await self.cog.detail_error(interaction, error)


class NationalCalendar(commands.Cog):
    """시간 기반 기념일과 확정 사건을 수집하여 국가 뉴스·역사 채널에 전달한다."""

    def __init__(self, bot, connection, test_mode=False):
        """경제 DB 잠금과 외부 전송 잠금을 분리한다."""
        self.bot, self.db, self.test_mode = bot, connection, test_mode
        self.lock = bot.get_cog('ElectionTestCog' if test_mode else 'Economy').lock
        self.delivery_lock = asyncio.Lock()
        self.views, self.errors = {}, {}

    async def cog_load(self):
        """기존 기록을 유지하고 과거 메시지의 영구 상세 버튼을 등록한다."""
        migrate_history(self.db, self.event_time())
        for row in self.db.execute('SELECT id FROM history'):
            self.view(row['id'])
        if not self.test_mode:
            self.worker.start()

    def cog_unload(self):
        """재로드 시 작업과 메모리의 뷰만 종료하고 저장된 이력은 남긴다."""
        self.worker.cancel()
        for view in self.views.values():
            view.stop()

    def require(self, interaction):
        """국가 역사 조회를 지정한 단일 서버의 이용자로 제한한다."""
        if self.test_mode:
            self.bot.get_cog('ElectionTestCog').require(interaction)
        else:
            self.bot.get_cog('Economy').require_guild(interaction)

    def citizen_id(self, interaction):
        """테스트는 선택 가상 시민을 사용하고 운영은 실제 시민 ID를 유지한다."""
        if self.test_mode:
            return self.bot.model.operator(interaction.user.id)['persona']
        return interaction.user.id

    def event_time(self):
        """네트워크 재시도 시각과 분리된 역사 사건의 가상 시각을 제공한다."""
        if self.test_mode:
            from util.history_sandbox import history_time
            return history_time(self.bot.model)
        return int(time.time())

    async def detail_error(self, interaction, error):
        """모드별 오류 처리기를 사용하여 운영 Cog가 없는 실습도 지원한다."""
        if self.test_mode:
            await self.bot.get_cog('ElectionTestCog').error(interaction,error)
        else:
            await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    def view(self, ident):
        """공화국 변경 이후에도 같은 역사 번호의 버튼을 유지한다."""
        if ident not in self.views:
            self.views[ident] = HistoryDetails(self, ident)
            self.bot.add_view(self.views[ident])
        return self.views[ident]

    async def ensure_history_access(self, guild):
        """기존 다른 권한은 보존하고 시민 역할의 역사 열람·기록 읽기만 허용한다."""
        if self.test_mode:
            return
        raw = str(getattr(self.bot, 'public_config', {}).get('NATIONAL_HISTORY_CHANNEL_ID') or '')
        channel = guild.get_channel(int(raw)) if raw.isascii() and raw.isdecimal() else None
        role = guild.get_role(self.bot.citizen_role_id) if self.bot.citizen_role_id else None
        if not isinstance(channel, discord.TextChannel) or role is None:
            return
        overwrite = channel.overwrites_for(role)
        if overwrite.view_channel is not True or overwrite.read_message_history is not True:
            overwrite.view_channel = True
            overwrite.read_message_history = True
            await channel.set_permissions(role, overwrite=overwrite, reason='모든 시민의 국가 역사 열람 허용')

    async def flush(self, guild):
        """전송 결과가 불명확하면 고유 footer를 찾아 중복 게시를 막고 미전송만 재시도한다."""
        stamp = int(time.time())
        rows = self.db.execute("SELECT * FROM national_publications WHERE status!='done' AND due_at<=? AND next_run<=? ORDER BY due_at,id LIMIT 5", (self.event_time(), stamp)).fetchall()
        for row in rows:
            ident = row['id']
            try:
                key = 'NATIONAL_HISTORY_CHANNEL_ID' if row['kind'] == 'history' else 'NATIONAL_NEWS_CHANNEL_ID'
                value = self.bot.test_settings['channel_id'] if self.test_mode else row['channel_id'] or getattr(self.bot, 'public_config', {}).get(key)
                if not str(value).isascii() or not str(value).isdecimal():
                    raise ValueError(f'{key}를 설정하세요.')
                channel = guild.get_channel(int(value)) or await guild.fetch_channel(int(value))
                if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
                    raise ValueError(f'{key}는 지정 서버의 텍스트 채널이어야 합니다.')
                marker = f'Nexus | 국가 기록 전송 #{ident}' + (' · TEST' if self.test_mode else '')
                message = None
                if row['status'] in ('sending', 'uncertain'):
                    async for candidate in channel.history(limit=None,
                            after=datetime.fromtimestamp(row['attempt_at']-30, timezone.utc),
                            before=datetime.fromtimestamp(row['attempt_at']+120, timezone.utc)):
                        if candidate.author.id == self.bot.user.id and any(embed.footer.text == marker for embed in candidate.embeds):
                            message = candidate
                            break
                    if message is None and stamp < row['attempt_at']+120:
                        continue
                if message is None:
                    data = json.loads(row['payload'])
                    description = ('🧪 가상 역사 테스트 · 운영 기록이 아닙니다.\n' if self.test_mode else '') + data['description']
                    embed = create_embed(data['title'], description, discord.Color(0xD4AF37))
                    embed.set_footer(text=marker)
                    async with self.lock:
                        with transaction(self.db) as cursor:
                            cursor.execute("UPDATE national_publications SET status='sending',channel_id=?,attempt_at=? WHERE id=?", (channel.id, stamp, ident))
                    message = await channel.send(embed=embed, view=self.view(row['history_id']) if row['history_id'] else None,
                        allowed_mentions=discord.AllowedMentions.none(), nonce=f'national-{ident}')
                async with self.lock:
                    with transaction(self.db) as cursor:
                        cursor.execute("UPDATE national_publications SET status='done',channel_id=?,message_id=?,error=NULL WHERE id=?", (channel.id, message.id, ident))
                self.errors.pop(ident, None)
            except Exception as error:
                detail = str(error)
                async with self.lock:
                    with transaction(self.db) as cursor:
                        cursor.execute("UPDATE national_publications SET status=CASE WHEN status='sending' THEN 'uncertain' ELSE status END,next_run=?,error=? WHERE id=?", (stamp+120, detail[:500], ident))
                if self.errors.get(ident) != detail:
                    LOGGER.warning('국가 기념일·역사 전송 대기 · #%s · %s', ident, detail)
                self.errors[ident] = detail

    @tasks.loop(seconds=30)
    async def worker(self):
        """재접속 직후부터 누락된 정오 기록과 확정 사건을 복구한다."""
        if self.test_mode or not self.bot.is_ready():
            return
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        try:
            async with self.lock:
                stamp = int(time.time())
                ensure_republic(self.db, self.bot.public_config, guild.owner_id, stamp)
                collect_confirmed_events(self.db)
                collect_anniversaries(self.db, stamp)
                queue_history(self.db)
            async with self.delivery_lock:
                try:
                    await self.ensure_history_access(guild)
                except discord.HTTPException:
                    if self.errors.get('access') != 'permission':
                        LOGGER.warning('국가 역사 채널의 시민 열람 권한 설정을 확인하세요.')
                    self.errors['access'] = 'permission'
                await self.flush(guild)
        except Exception:
            LOGGER.exception('국가 기념일·역사 기록 처리 오류')


async def setup(bot):
    """공식 명령을 추가하지 않고 국가 기념일 및 역사 버튼을 연결한다."""
    from util.db_setup import db
    await bot.add_cog(NationalCalendar(bot, db))
