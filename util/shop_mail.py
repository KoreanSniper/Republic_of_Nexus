"""상점 양도 우편과 재시작 후 수락·거절 버튼을 제공한다."""

import discord
from util.shop_ui import UIFrame


class ShopOfferView(discord.ui.View):
    """상점 제안별 영속 버튼과 삭제 전 버튼의 호환 연결이다."""

    def __init__(self, cog, offer_id, legacy=False):
        """기존 DM의 식별자도 등록하되 상점 제안만 처리한다."""
        super().__init__(timeout=None)
        self.cog,self.offer_id=cog,offer_id
        prefix=f'nexus:company-offer:shop:{offer_id}' if legacy else f'nexus:shop-offer:{offer_id}'
        for action,label,style in [('accept','수락',discord.ButtonStyle.success),('reject','거절',discord.ButtonStyle.danger)]:
            button=discord.ui.Button(label=label,style=style,custom_id=f'{prefix}:{action}')
            button.callback=self.respond
            self.add_item(button)

    async def respond(self, interaction):
        """정확한 상점 우편 수신자만 제안을 처리하게 한다."""
        await self.cog.resolve(interaction,self.offer_id,interaction.data['custom_id'].endswith(':accept'))

    async def on_error(self, interaction, error, item):
        """DM 처리 실패도 기존 경제 오류 안내로 연결한다."""
        await self.cog.error(interaction,error)


class ShopInboxView(UIFrame):
    """기업 계약과 분리하여 본인의 상점 우편만 조회한다."""

    def __init__(self, cog, user_id, offset=0):
        """수신자별 스무 개 우편과 페이지 버튼을 만든다."""
        super().__init__(cog,user_id)
        self.cog,self.user_id,self.offset=cog,user_id,max(0,offset)
        self.rows=cog.mail_rows(user_id,self.offset)
        self.selected=self.rows[0]['offer_id'] if self.rows else None
        self.menu=discord.ui.Select(placeholder='상점 양도 우편 선택',options=[discord.SelectOption(label=f"상점 양도 #{r['offer_id']}",value=str(r['offer_id'])) for r in self.rows] or [discord.SelectOption(label='우편 없음',value='none')],disabled=not self.rows)
        self.menu.callback=self.select_mail
        self.add_item(self.menu)
        for action,label,disabled in [('previous','이전',self.offset==0),('next','다음',len(self.rows)<20),('accept','수락',not self.rows),('reject','거절',not self.rows)]:
            button=discord.ui.Button(label=label,custom_id=action,row=1,disabled=disabled)
            button.callback=self.action
            self.add_item(button)

    def embed(self):
        """본인의 선택된 상점 제안 또는 빈 우편함을 표시한다."""
        if self.selected:
            return self.cog.offer_embed(self.selected,self.user_id)
        return discord.Embed(title='✉️ 우편함',description='보관된 상점 양도 우편이 없습니다.',color=0x3498DB)

    async def interaction_check(self, interaction):
        """다른 사용자·서버의 우편함 조작을 차단한다."""
        if interaction.user.id!=self.user_id or interaction.guild_id!=self.cog.bot.target_guild.id:
            await interaction.response.send_message('본인의 우편함에서 이용해주세요.',ephemeral=True)
            return False
        return True

    async def select_mail(self, interaction):
        """선택한 상점 우편의 최신 상태를 표시한다."""
        self.selected=int(self.menu.values[0])
        await interaction.response.edit_message(embed=self.embed(),view=self)

    async def action(self, interaction):
        """우편 응답 또는 페이지 이동을 현재 수신자로 처리한다."""
        action=interaction.data['custom_id'].split(':')[-1]
        if action in ('accept','reject') and self.selected:
            await self.cog.resolve(interaction,self.selected,action=='accept')
        elif action in ('previous','next'):
            view=ShopInboxView(self.cog,self.user_id,self.offset+(-20 if action=='previous' else 20))
            await interaction.response.edit_message(embed=view.embed(),view=view)

    async def on_error(self, interaction, error, item):
        """우편 UI 오류를 공통 안내에 전달한다."""
        await self.cog.error(interaction,error)
