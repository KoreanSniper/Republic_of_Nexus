"""국영 상점 전환 뒤에도 기존 개인 보유 상품과 우편 기록을 보존한다."""

import json
from pathlib import Path

import discord
from discord.ext import commands, tasks
from util import mail_runtime
from util.mail_views import InboxView, RecipientView
import logging

from util.db_setup import db
from util.economy import active_account
from util.embed import create_embed


class ArchivedGoods(commands.Cog):
    """시민 상점 운영은 실행하지 않고 이미 소유한 상품의 사용을 연결한다."""

    def __init__(self,bot):
        """기존 경제 잠금과 보유 상품 정책만 연결한다."""
        self.bot,self.lock=bot,bot.get_cog('Economy').lock
        path=Path(__file__).resolve().parents[1]/'config/shops.json'
        self.policy=json.loads(path.read_text(encoding='utf-8-sig'))

    def require(self,interaction):
        """기존 보관함을 지정 서버의 실제 시민에게만 허용한다."""
        if interaction.guild_id!=self.bot.target_guild.id or not isinstance(interaction.user,discord.Member) or interaction.user.bot:
            raise ValueError('지정 서버에서 이용해주세요.')
        if self.bot.citizen_role_id not in {r.id for r in interaction.user.roles}:
            raise ValueError('현재 시민권이 필요합니다.')

    async def citizen(self,user_id):
        """소비·전달 직전에 기존과 동일하게 현재 시민 역할을 확인한다."""
        guild=self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            raise ValueError('지정 서버를 찾을 수 없습니다.')
        member=await guild.fetch_member(user_id)
        if member.bot or self.bot.citizen_role_id not in {r.id for r in member.roles}:
            raise ValueError('현재 시민권이 필요합니다.')
        active_account(db.cursor(),user_id)
        return member

    async def error(self,interaction,error):
        """기존 경제 오류 안내를 사용한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    async def inventory(self,interaction):
        """새 시민 상점을 만들지 않고 기존 보관함만 연결한다."""
        from util.shop_inventory_views import InventoryService
        from util.shop_portal import ShopPortal
        await InventoryService(ShopPortal(self,db)).listing(interaction)


    async def cog_load(self):
        """우편 원장과 배송 알림 기록을 준비한다."""
        mail_runtime.migrate_runtime()

    @commands.Cog.listener()
    async def on_ready(self):
        """재접속 시 배송 작업을 중복 실행하지 않는다."""
        if not self.mail_worker.is_running():
            self.mail_worker.start()

    def cog_unload(self):
        """Cog 종료 시 배송 작업만 중단한다."""
        self.mail_worker.cancel()

    @tasks.loop(seconds=5)
    async def mail_worker(self):
        """도착 예정 우편과 수신 알림을 자동 처리한다."""
        try:
            await mail_runtime.process(self)
        except Exception:
            logging.getLogger(__name__).exception(
                '우편 배송 작업 오류'
            )

    async def inbox(self, interaction):
        """본인의 받은 우편과 발송 우편을 표시한다."""
        self.require(interaction)
        active_account(db.cursor(), interaction.user.id)

        view = InboxView(self, interaction.user.id)

        await interaction.response.send_message(
            embed=view.embed(),
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none()
        )

    async def send_mail(self, interaction):
        """일반 우편의 수신자 선택 화면을 연다."""
        self.require(interaction)
        active_account(db.cursor(), interaction.user.id)

        embed = discord.Embed(
            title='✉️ 우편 발송',
            description='우편을 받을 시민을 선택해주세요.',
            color=0x3498DB
        )

        await interaction.response.send_message(
            embed=embed,
            view=RecipientView(self, interaction.user.id),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none()
        )


async def setup(bot):
    """상품 보관함과 시민 우편 서비스를 등록한다."""
    await bot.add_cog(ArchivedGoods(bot))
