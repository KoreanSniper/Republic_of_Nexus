"""출석 명령어 처리·복구 확인 UI·정상 작동 하트비트를 연결한다."""

import asyncio
from datetime import datetime
import logging
import time

import discord
from discord.ext import commands, tasks

from util.db_setup import db
from util.economy import KST, nex
from util.embed import create_embed
from util.attendance import (HEARTBEAT_SECONDS, migrate_attendance, check_in, quote_repair, confirm_repair,
                             resume_attendance, save_heartbeat, process_offline_batch, tenths_text)

LOGGER = logging.getLogger(__name__)


def date_lines(days):
    """저장된 UTC 자정을 한국 날짜 목록으로 표시한다."""
    return '\n'.join(datetime.fromtimestamp(day, KST).strftime('%Y-%m-%d') for day in days)


def attendance_embed(result):
    """보상 총액·실제 계좌 입금·별도 적립 소수분을 구별해 표시한다."""
    embed = create_embed('✅ 출석 완료' if result['created'] else '📅 이미 출석했습니다',
                         date_lines([result['day']]), discord.Color.green())
    embed.add_field(name='연속 출석', value=f"**{result['streak']:,}일**", inline=False)
    embed.add_field(name='이 날짜의 보상', value=f"{tenths_text(result['reward_tenths'])} Nex", inline=False)
    embed.add_field(name='이 날짜에 입금된 금액', value=nex(result['paid_nex']), inline=False)
    embed.add_field(name='현재 소수 적립 잔액', value=f"{tenths_text(result['fraction_tenths'])} Nex", inline=False)
    embed.set_footer(text='Nexus | KST 00시 초기화 · 소수분은 누적 1 Nex마다 계좌 지급')
    return embed


def repair_embed(result, done=False):
    """날짜·총비용·보상 미지급을 복구 확인 전후 같은 구조로 보여준다."""
    embed = create_embed('✅ 출석 복구 완료' if done else '📅 출석 복구 확인',
                         '복구한 날짜는 연속 출석에 포함되며, 해당 날짜의 보상은 지급하지 않습니다.', discord.Color.gold())
    embed.add_field(name='복구 날짜', value=date_lines(result['days']), inline=False)
    embed.add_field(name='출석 복구 비용', value=nex(result['cost']), inline=False)
    if done:
        embed.add_field(name='현재 연속 출석', value=f"{result['streak']:,}일", inline=False)
    embed.set_footer(text='Nexus | 최근 7일 · 연속 복구 최대 3일 · 확인 유효 시간 5분')
    return embed


class RecoveryView(discord.ui.View):
    """DB에 저장된 복구 견적을 재시작 후에도 한 번만 확정하는 버튼이다."""

    def __init__(self, cog, ident, cost):
        """견적 식별자만 버튼에 포함하고 가격·사용자·날짜는 서버에서 검증한다."""
        super().__init__(timeout=None)
        self.cog, self.ident = cog, ident
        button = discord.ui.Button(label=f'{cost:,} Nex로 복구', style=discord.ButtonStyle.primary,
                                   custom_id=f'nexus:attendance-repair:{ident}')
        button.callback = self.confirm
        self.add_item(button)

    async def confirm(self, interaction):
        """현재 시민·날짜·잔액을 재검사하고 중복 청구 없이 확정한다."""
        try:
            self.cog.require(interaction)
            await interaction.response.defer()
            async with self.cog.lock:
                await self.cog.catch_up()
                result = confirm_repair(db, interaction.user.id, self.ident, int(time.time()))
            await interaction.edit_original_response(embed=repair_embed(result, done=True), view=None)
            self.stop()
            self.cog.views.pop(self.ident, None)
        except Exception as error:
            await self.cog.error(interaction, error)


class Attendance(commands.Cog):
    """지정 서버의 출석 보상과 중단 날짜 보정을 기존 원장에 기록한다."""

    def __init__(self, bot):
        """출석 전용 잠금과 복구 버튼 연결 정보를 준비한다."""
        self.bot = bot
        self.lock = asyncio.Lock()
        self.views = {}
        self.online = False

    async def cog_load(self):
        """출석 스키마와 만료되지 않은 기존 복구 버튼을 복구한다."""
        migrate_attendance(db)
        for row in db.execute("SELECT id,cost FROM attendance_repairs WHERE status='quoted' AND expires_at>?", (int(time.time()),)).fetchall():
            self.register_view(row['id'], row['cost'])

    def cog_unload(self):
        """봇 종료·확장 해제 시 하트비트와 View를 정리한다."""
        self.online = False
        self.worker.cancel()
        for view in self.views.values():
            view.stop()

    def register_view(self, ident, cost):
        """견적별 영구 버튼을 한 번만 등록한다."""
        if ident not in self.views:
            view = RecoveryView(self, ident, cost)
            self.views[ident] = view
            self.bot.add_view(view)
        return self.views[ident]

    def require(self, interaction):
        """지정 서버의 실제 사용자만 출석 명령어와 버튼을 사용하게 한다."""
        if interaction.guild_id != self.bot.target_guild.id or interaction.user.bot:
            raise ValueError('지정된 서버에서 시민 계정으로 사용해주세요.')

    async def error(self, interaction, error):
        """기존 경제 시스템의 비공개 오류 안내를 재사용한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        await self.bot.get_cog('Economy').cog_app_command_error(interaction, error)

    async def catch_up(self):
        """새 출석 전에 중단된 날짜를 먼저 정산해 연속 일수와 보상을 맞춘다."""
        while process_offline_batch(db, int(time.time())):
            await asyncio.sleep(0)

    async def attend(self, interaction):
        """두 출석 별칭이 공유하는 처리기로 오늘 보상과 적립 소수분을 보여준다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            result = check_in(db, interaction.user.id, int(time.time()))
        await interaction.followup.send(embed=attendance_embed(result), ephemeral=True)

    async def repair(self, interaction):
        """최근 연속 미출석을 선택하고 비용 확인 버튼을 비공개로 보낸다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            quote = quote_repair(db, interaction.user.id, int(time.time()))
        await interaction.followup.send(embed=repair_embed(quote), view=self.register_view(quote['id'], quote['cost']), ephemeral=True)

    @commands.Cog.listener()
    async def on_ready(self):
        """최초 시작·재접속 시 중단 날짜를 등록하고 하트비트 작업을 시작한다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None or getattr(guild, 'unavailable', False):
            return
        async with self.lock:
            resume_attendance(db, int(time.time()))
            self.online = True
        if not self.worker.is_running():
            self.worker.start()

    @commands.Cog.listener()
    async def on_disconnect(self):
        """Gateway 연결이 끊긴 동안 정상 작동 시각을 갱신하지 않는다."""
        self.online = False

    @commands.Cog.listener()
    async def on_resumed(self):
        """세션 재개로 READY 없이 복귀해도 중단 검사와 하트비트를 다시 켠다."""
        await self.on_ready()

    @commands.Cog.listener()
    async def on_guild_unavailable(self, guild):
        """지정 서버 장애 동안 정상 작동 기록을 중단한다."""
        if guild.id == self.bot.target_guild.id:
            self.online = False

    @commands.Cog.listener()
    async def on_guild_available(self, guild):
        """서버 장애에서 복구될 때도 완전 중단 날짜를 확인한다."""
        if guild.id == self.bot.target_guild.id:
            await self.on_ready()

    @commands.Cog.listener()
    async def on_interaction(self, interaction):
        """재시작 후 만료되어 등록하지 않은 옛 복구 버튼에도 안내한다."""
        custom = (interaction.data or {}).get('custom_id', '')
        if not custom.startswith('nexus:attendance-repair:') or custom.split(':')[-1] in self.views:
            return
        if interaction.guild_id == self.bot.target_guild.id and not interaction.response.is_done():
            await interaction.response.send_message('종료되었거나 만료된 복구 화면입니다. /출석복구를 다시 실행하세요.', ephemeral=True)

    @tasks.loop(seconds=HEARTBEAT_SECONDS)
    async def worker(self):
        """연결 중에만 하트비트·보상 복구·만료 버튼 정리를 수행한다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if not self.online or not self.bot.is_ready() or guild is None or getattr(guild, 'unavailable', False):
            return
        try:
            async with self.lock:
                now = int(time.time())
                save_heartbeat(db, now)
                await self.catch_up()
                for ident in list(self.views):
                    row = db.execute('SELECT status,expires_at FROM attendance_repairs WHERE id=?', (ident,)).fetchone()
                    if row is None or row['status'] != 'quoted' or row['expires_at'] <= now:
                        self.views.pop(ident).stop()
        except Exception:
            LOGGER.exception('출석 하트비트·중단 보상 처리 실패')


async def setup(bot):
    """명령어 등록은 공식 명세 Cog에 맡기고 출석 처리 기능만 연결한다."""
    await bot.add_cog(Attendance(bot))
