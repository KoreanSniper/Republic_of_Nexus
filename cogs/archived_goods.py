"""국영 상점 전환 뒤에도 기존 개인 보유 상품과 우편 기록을 보존한다."""

import json
from pathlib import Path

import discord
from discord.ext import commands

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
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    async def inventory(self,interaction):
        """새 시민 상점을 만들지 않고 기존 보관함만 연결한다."""
        from util.shop_inventory_views import InventoryService
        from util.shop_portal import ShopPortal
        await InventoryService(ShopPortal(self,db)).listing(interaction)

    async def inbox(self,interaction):
        """기존 우편은 남기고 전환 전 상점 양도는 조회만 제공한다."""
        self.require(interaction)
        rows=db.execute('SELECT id,kind,created_at FROM mailbox_messages WHERE recipient_id=? ORDER BY id DESC LIMIT 10',(interaction.user.id,)).fetchall()
        lines=[f"우편 #{r['id']} · <t:{r['created_at']}:f> · {'기존 상점 양도 기록' if r['kind']=='shop_offer' else '보관 우편'}" for r in rows]
        embed=create_embed('📬 우편함',('\n'.join(lines) or '보관된 우편이 없습니다.')+'\n\n시민 상점은 보관 상태로 전환되어 기존 상점 양도는 실행하지 않습니다.')
        parties=self.bot.get_cog('Parties')
        elections=self.bot.get_cog('ElectionCandidates')
        if elections:
            from cogs.election_candidates import ElectionInbox
            embed.add_field(name='정당·후보 동의 요청',value='아래 목록에서 창당·초대·대표 양도·해산 투표·후보 등록 동의를 확인하세요.',inline=False)
            await interaction.response.send_message(embed=embed,view=ElectionInbox(elections,interaction.user.id),ephemeral=True)
        elif parties:
            from cogs.parties import PartyMailbox
            embed.add_field(name='정당 동의 요청',value='아래 목록에서 공동 창당·초대·대표 양도·해산 투표를 확인하세요.',inline=False)
            await interaction.response.send_message(embed=embed,view=PartyMailbox(parties,interaction.user.id),ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed,ephemeral=True)


async def setup(bot):
    """기존 상품 보관함과 읽기 전용 우편 연결만 등록한다."""
    await bot.add_cog(ArchivedGoods(bot))
