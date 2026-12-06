"""점주의 상점 설정·영업·이전·양도 동의를 이름 선택형으로 제공한다."""

import time
import uuid

import discord

from util.embed import create_embed
from util.economy import nex
from util.shops import require_shop
from util.shop_operations import relocate_shop,set_business_state,set_shop_image,cancel_shop_offer
from util.shop_portal import PortalView,SettingsShopModal,CloseShopModal,STATES
from util.shop_ui import UIModal
from util.shop_views import safe


class OperationService:
    """기존 점주 권한·우편을 실제 운영 기능에 연결한다."""

    def __init__(self,portal):
        """상점 포털과 정책·원장을 공유한다."""
        self.portal,self.cog,self.db=portal,portal.cog,portal.db

    def require(self,interaction,shop_id):
        """현재 점주만 설정 화면과 최종 작업을 사용하게 한다."""
        self.cog.require(interaction)
        return require_shop(self.db.cursor(),shop_id,interaction.user.id,owner=True)

    async def settings(self,interaction,shop_id,edit=False):
        """상점의 현재 상태·이미지·이전비·양도 정책을 표시한다."""
        shop=self.require(interaction,shop_id)
        embed=self.portal.overview(shop_id,interaction.user.id,True)
        embed.title=f"⚙️ 상점 설정 — {safe(shop['name'],60)}"
        embed.add_field(name='이전·양도',value=f"즉시 이전비 {nex(self.cog.policy['shop_policy']['relocation_fee'])}\n양도 요청은 {self.cog.policy['shop_policy']['transfer_expiration_seconds']}초 후 만료됩니다. 수락 전 취소할 수 있습니다.\n양도해도 과거 판매 수익은 이전하지 않습니다.",inline=False)
        view=OwnerSettingsView(self,interaction.user.id,shop_id,shop['business_state'])
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)

    async def pending(self,interaction,shop_id,edit=False):
        """아직 수락되지 않은 유효 양도 요청만 선택해 취소한다."""
        self.require(interaction,shop_id)
        rows=self.db.execute("SELECT * FROM shop_offers WHERE shop_id=? AND status='pending' AND expires_at>? ORDER BY id DESC LIMIT 20",(shop_id,int(time.time()))).fetchall()
        embed=create_embed('✉️ 대기 중인 상점 양도','\n'.join(f"수신 시민 <@{r['recipient_id']}> · <t:{r['expires_at']}:R> 만료" for r in rows) or '대기 중인 양도 요청이 없습니다.')
        view=PendingOffersView(self,interaction.user.id,shop_id,rows)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)


class OwnerSettingsView(PortalView):
    """점주가 운영 변경 항목을 버튼으로 고른다."""

    def __init__(self,service,user_id,shop_id,state):
        """정지 상태에 따라 영업 제어 표시를 조정한다."""
        super().__init__(service.portal,user_id)
        self.service,self.shop_id,self.state=service,shop_id,state
        for index,(action,label,disabled) in enumerate([('identity','이름·소개 변경',False),('image','상점 이미지',False),
                ('business','영업 종료' if state=='open' else '영업 시작',state in ('suspended','moving')),
                ('relocate','상점 이전',state in ('suspended','moving')),('transfer','상점 양도',not service.cog.policy['shop_policy']['allow_shop_transfer']),
                ('pending','대기 양도·취소',False),('close','상점 폐점',False),('back','돌아가기',False)]):
            button=discord.ui.Button(label=label,custom_id=action,row=index//3,disabled=disabled)
            button.callback=self.action
            self.add_item(button)

    async def interaction_check(self,interaction):
        """이미 양도된 상점이면 설정 버튼도 사용할 수 없게 한다."""
        if not await super().interaction_check(interaction):
            return False
        self.service.require(interaction,self.shop_id)
        return True

    async def action(self,interaction):
        """변경 항목에 맞는 선택 메뉴·모달·최종 확인을 연다."""
        shop=self.service.require(interaction,self.shop_id)
        action=interaction.data['custom_id'].split(':')[-1]
        if action=='identity':
            await interaction.response.send_modal(SettingsShopModal(self.portal,self.shop_id))
        elif action=='image':
            await interaction.response.send_modal(ImageShopModal(self.service,self.shop_id,shop['image_url']))
        elif action=='business':
            state='resting' if shop['business_state']=='open' else 'open'
            await interaction.response.send_message(embed=create_embed('상점 영업 상태 확인',f"상점을 **{STATES[state]}** 상태로 변경합니다."),
                view=OwnerOperationConfirm(self.service,interaction.user.id,self.shop_id,'business',dict(state=state)),ephemeral=True)
        elif action=='relocate':
            await interaction.response.edit_message(embed=create_embed('🚚 상점 즉시 이전',f"이전할 지역을 선택해주세요.\n이전비 {nex(self.service.cog.policy['shop_policy']['relocation_fee'])}\n상품·상점 ID·이력은 유지하며 별도 화물 운송은 없습니다."),
                view=RelocateRegionView(self.service,interaction.user.id,self.shop_id,shop['department']))
        elif action=='transfer':
            await interaction.response.edit_message(embed=create_embed('✉️ 상점 양도','양도할 시민을 선택해주세요. 상대방의 우편 수락 전에는 소유권을 변경하지 않습니다.'),view=TransferShopUserView(self.service,interaction.user.id,self.shop_id))
        elif action=='pending':
            await self.service.pending(interaction,self.shop_id,True)
        elif action=='close':
            await interaction.response.send_modal(CloseShopModal(self.portal,self.shop_id))
        else:
            await self.portal.manage(interaction,str(self.shop_id),True)


class RelocateRegionView(PortalView):
    """상점 이전 목적지를 지역 이름으로 선택한다."""

    def __init__(self,service,user_id,shop_id,departure):
        """현재 지역을 제외한 실제 행정구역 목록을 연결한다."""
        super().__init__(service.portal,user_id)
        self.service,self.shop_id=service,shop_id
        rows=service.db.execute('SELECT id,name FROM departments WHERE id!=? ORDER BY id',(departure,)).fetchall()
        self.menu=discord.ui.Select(placeholder='이전할 지역 선택',options=[discord.SelectOption(label=r['name'][:100],value=str(r['id'])) for r in rows])
        self.menu.callback=self.select
        self.add_item(self.menu)

    async def select(self,interaction):
        """목적지·현재 이전비를 확인한 뒤 최종 확정하도록 한다."""
        self.service.require(interaction,self.shop_id)
        region=int(self.menu.values[0])
        name=self.service.db.execute('SELECT name FROM departments WHERE id=?',(region,)).fetchone()[0]
        fee=self.service.cog.policy['shop_policy']['relocation_fee']
        await interaction.response.edit_message(embed=create_embed('🚚 상점 이전 최종 확인',f"목적지 **{safe(name)}**\n이전비 **{nex(fee)}** → 국고\n기존 판매 상품과 재고를 유지해 즉시 이전합니다."),
            view=OwnerOperationConfirm(self.service,interaction.user.id,self.shop_id,'relocate',dict(region=region,fee=fee)))


class TransferShopUserView(PortalView):
    """상점 양도 수신자를 네이티브 사용자 선택으로 지정한다."""

    def __init__(self,service,user_id,shop_id):
        """상점 ID나 사용자 ID를 직접 입력하지 않는 메뉴를 만든다."""
        super().__init__(service.portal,user_id)
        self.service,self.shop_id=service,shop_id
        self.menu=discord.ui.UserSelect(placeholder='상점을 양도할 시민 선택',min_values=1,max_values=1)
        self.menu.callback=self.select
        self.add_item(self.menu)

    async def select(self,interaction):
        """수신자 시민 자격을 확인한 뒤 양도 제안 전송을 확인시킨다."""
        self.service.require(interaction,self.shop_id)
        user=self.menu.values[0]
        if user.bot or user.id==interaction.user.id:
            raise ValueError('본인이나 봇에게 상점을 양도할 수 없습니다.')
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.service.cog.citizen(user.id)
        await interaction.followup.send(embed=create_embed('✉️ 상점 양도 제안 확인',f"수신 시민 <@{user.id}>\n우편 수락 전에는 소유권을 변경하지 않습니다. 요청은 설정된 기한 이후 만료됩니다.\n재고/설정/판매 기록은 유지하고 과거 판매 수익은 옮기지 않습니다."),
            view=OwnerOperationConfirm(self.service,interaction.user.id,self.shop_id,'transfer',dict(recipient=user.id)),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())


class PendingOffersView(PortalView):
    """점주가 대기 양도를 이름 선택 후 취소한다."""

    def __init__(self,service,user_id,shop_id,rows):
        """현재 유효한 요청만 선택 메뉴에 연결한다."""
        super().__init__(service.portal,user_id)
        self.service,self.shop_id,self.selected=service,shop_id,rows[0]['id'] if rows else None
        options=[]
        guild=getattr(service.cog.bot,'get_guild',lambda _:None)(service.cog.bot.target_guild.id)
        for index,row in enumerate(rows):
            member=guild.get_member(row['recipient_id']) if guild else None
            name=member.display_name if member else f'양도 요청 {index+1}'
            options.append(discord.SelectOption(label=name[:100],value=str(row['id']),default=index==0))
        self.menu=discord.ui.Select(placeholder='취소할 양도 요청',options=options or [discord.SelectOption(label='요청 없음',value='none')],disabled=not rows)
        self.menu.callback=self.select
        self.add_item(self.menu)
        for action,label,disabled in [('cancel','선택 양도 취소',not rows),('back','돌아가기',False)]:
            button=discord.ui.Button(label=label,custom_id=action,disabled=disabled,row=1)
            button.callback=self.action
            self.add_item(button)

    async def select(self,interaction):
        """현재 취소 대상을 갱신한다."""
        self.selected=int(self.menu.values[0])
        for option in self.menu.options:
            option.default=option.value==str(self.selected)
        await interaction.response.edit_message(view=self)

    async def action(self,interaction):
        """취소 시 현재 소유권과 시민 자격을 다시 확인한다."""
        self.service.require(interaction,self.shop_id)
        if interaction.data['custom_id'].split(':')[-1]=='back':
            await self.service.settings(interaction,self.shop_id,True)
            return
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.service.cog.lock:
            await self.service.cog.citizen(interaction.user.id)
            state=cancel_shop_offer(self.service.db,interaction.user.id,self.selected,int(time.time()))
        names={'cancelled':'취소 완료','expired':'이미 만료','accepted':'이미 수락','rejected':'이미 거절'}
        await interaction.followup.send(names.get(state,'처리 완료'),ephemeral=True)


class ImageShopModal(UIModal):
    """원격 이미지를 내려받지 않고 상점 이미지 주소를 저장한다."""

    def __init__(self,service,shop_id,url):
        """기존 HTTPS 이미지 주소를 입력 기본값으로 표시한다."""
        super().__init__(service.cog,title='상점 이미지 설정')
        self.service,self.shop_id=service,shop_id
        self.url=discord.ui.TextInput(label='HTTPS 이미지 URL · 비우면 제거',required=False,max_length=2048,default=url or '')
        self.add_item(self.url)

    async def on_submit(self,interaction):
        """현재 점주의 자격과 URL 형식을 검사한 뒤 저장한다."""
        self.service.require(interaction,self.shop_id)
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.service.cog.lock:
            await self.service.cog.citizen(interaction.user.id)
            set_shop_image(self.service.db,interaction.user.id,self.shop_id,str(self.url),f'shop-image:{interaction.id}',int(time.time()))
        await interaction.followup.send('상점 이미지를 변경했습니다.',ephemeral=True)

    async def on_error(self,interaction,error):
        """주소·권한 오류를 기존 안내로 전달한다."""
        await self.service.cog.error(interaction,error)


class OwnerOperationConfirm(PortalView):
    """현재 점주의 이전·영업 변경·양도 요청을 최종 확인한다."""

    def __init__(self,service,user_id,shop_id,action,payload):
        """한 확인 화면의 고유 요청 키를 고정한다."""
        super().__init__(service.portal,user_id)
        self.service,self.shop_id,self.action_name,self.payload=service,shop_id,action,payload
        self.key=f'shop-operation:{uuid.uuid4()}'
        button=discord.ui.Button(label='확정',style=discord.ButtonStyle.success)
        button.callback=self.confirm
        self.add_item(button)

    async def confirm(self,interaction):
        """현재 시민·소유권과 실제 비용을 재검사하고 작업한다."""
        self.service.require(interaction,self.shop_id)
        if self.action_name=='transfer':
            await self.service.cog.shop_transfer(interaction,self.payload['recipient'],self.shop_id,self.key)
            return
        await interaction.response.defer(ephemeral=True,thinking=True)
        cog=self.service.cog
        async with cog.lock:
            await cog.citizen(interaction.user.id)
            if self.action_name=='relocate':
                relocate_shop(self.service.db,interaction.user.id,self.shop_id,self.payload['region'],self.key,int(time.time()),cog.policy,self.payload['fee'])
            else:
                set_business_state(self.service.db,interaction.user.id,self.shop_id,self.payload['state'],self.key,int(time.time()),cog.policy)
        await interaction.followup.send(embed=self.portal.overview(self.shop_id,interaction.user.id,True),ephemeral=True)
