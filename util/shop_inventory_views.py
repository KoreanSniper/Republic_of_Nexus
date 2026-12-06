"""개인·지역별 보관 상품을 이름으로 선택해 소비하거나 전달한다."""

import time
import uuid

import discord

from util.embed import create_embed
from util.shop_ui import UIModal
from util.economy import active_account
from util.goods_use import consume_goods,transfer_goods
from util.shop_location import current_location
from util.shop_common import integer
from util.shop_portal import PortalView
from util.shop_views import safe


class InventoryService:
    """상점과 동일한 개인 상품 원장을 보관함 화면에 연결한다."""

    def __init__(self,portal):
        """시민권·경제 잠금·공개 정책을 공유한다."""
        self.portal,self.cog,self.db=portal,portal.cog,portal.db

    async def listing(self,interaction,region=None,offset=0,edit=False):
        """어느 지역의 보관 상품도 조회하되 사용은 현재 지역만 허용한다."""
        self.cog.require(interaction)
        user=active_account(self.db.cursor(),interaction.user.id)
        region=user['department'] if region is None else region
        place=self.db.execute('SELECT name FROM departments WHERE id=?',(region,)).fetchone()
        if place is None:
            raise ValueError('보관 지역을 선택해주세요.')
        size=self.cog.policy['shop_policy']['products_per_page']
        count=self.db.execute('SELECT COUNT(*) FROM citizen_inventory WHERE user_id=? AND department=? AND quantity>0',(interaction.user.id,region)).fetchone()[0]
        offset=max(0,min(offset,max(0,(count-1)//size)*size))
        rows=self.db.execute('''SELECT i.*,g.name,g.emoji,g.consumable FROM citizen_inventory i JOIN goods_catalog g ON g.id=i.product_id
            WHERE i.user_id=? AND i.department=? AND i.quantity>0 ORDER BY g.name LIMIT ? OFFSET ?''',(interaction.user.id,region,size+1,offset)).fetchall()
        embed=create_embed('🎒 상품 보관함',f"📍 **{safe(place['name'])}**\n\n"+('\n\n'.join(f"{safe(r['emoji'],40)} **{safe(r['name'],60)}** · {r['quantity']:,}개" for r in rows[:size]) or '보관 중인 상품이 없습니다.'))
        embed.add_field(name='상품 사용',value='현재 위치의 상품만 자발적으로 소비하거나 같은 지역 시민에게 전달할 수 있습니다. 다른 지역의 보관 상품은 이동해도 그대로 유지됩니다. 소비 보상·미소비 불이익은 없습니다.',inline=False)
        embed.set_footer(text=f'Nexus | 본인 전용 · {offset//size+1}/{max(1,(count+size-1)//size)}페이지')
        moving=bool(self.db.execute('SELECT 1 FROM travel WHERE user_id=?',(interaction.user.id,)).fetchone())
        view=InventoryView(self,interaction.user.id,region,rows[:size],offset,len(rows)>size,not moving and user['department']==region)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)

    def available(self,user,product,region):
        """선택한 보관 상품의 현재 이름·수량·소비 속성을 조회한다."""
        row=self.db.execute('''SELECT i.*,g.name,g.emoji,g.consumable FROM citizen_inventory i JOIN goods_catalog g ON g.id=i.product_id
            WHERE i.user_id=? AND i.product_id=? AND i.department=? AND i.quantity>0''',(user,product,region)).fetchone()
        if row is None:
            raise ValueError('선택한 보관 상품이 없습니다. 보관함을 새로고침해주세요.')
        return row


class InventoryView(PortalView):
    """상품·지역 선택과 현재 위치의 소비·전달을 연결한다."""

    def __init__(self,service,user_id,region,rows,offset,more,usable):
        """본인 상품만 선택할 수 있는 개인 메뉴를 만든다."""
        super().__init__(service.portal,user_id)
        self.service,self.region,self.offset,self.usable=service,region,offset,usable
        self.selected=rows[0]['product_id'] if rows else None
        self.menu=discord.ui.Select(placeholder='보관 상품 선택',options=[discord.SelectOption(label=f"{r['name']} · {r['quantity']:,}개"[:100],value=r['product_id'],default=index==0) for index,r in enumerate(rows)] or [discord.SelectOption(label='보관 상품 없음',value='none')],disabled=not rows,row=0)
        self.menu.callback=self.select
        self.add_item(self.menu)
        places=service.db.execute('SELECT id,name FROM departments ORDER BY id').fetchall()
        self.places=discord.ui.Select(placeholder='보관 지역 선택',options=[discord.SelectOption(label=r['name'][:100],value=str(r['id']),default=r['id']==region) for r in places],row=1)
        self.places.callback=self.change_region
        self.add_item(self.places)
        self.buttons={}
        for action,label,disabled in [('use','사용·소비',not rows or not usable or not rows[0]['consumable']),
                ('transfer','다른 시민에게 전달',not rows or not usable or not service.cog.policy['shop_policy']['allow_product_transfer']),
                ('previous','이전',offset==0),('next','다음',not more),('refresh','새로고침',False)]:
            button=discord.ui.Button(label=label,custom_id=action,row=2 if action in ('use','transfer') else 3,disabled=disabled)
            button.callback=self.action
            self.buttons[action]=button
            self.add_item(button)

    async def select(self,interaction):
        """선택 상품에 따라 소비 가능 여부를 즉시 표시한다."""
        self.selected=self.menu.values[0]
        product=self.service.available(interaction.user.id,self.selected,self.region)
        self.buttons['use'].disabled=not self.usable or not product['consumable']
        for option in self.menu.options:
            option.default=option.value==self.selected
        await interaction.response.edit_message(view=self)

    async def change_region(self,interaction):
        """지역별 재고를 합치거나 이동시키지 않고 선택 지역만 조회한다."""
        await self.service.listing(interaction,int(self.places.values[0]),edit=True)

    async def action(self,interaction):
        """현재 선택 상품의 소비·전달 또는 보관함 페이지를 연다."""
        action=interaction.data['custom_id'].split(':')[-1]
        if action in ('use','transfer'):
            if current_location(self.service.db.cursor(),interaction.user.id)!=self.region:
                raise ValueError('현재 위치와 같은 지역의 보관 상품만 사용할 수 있습니다.')
            self.service.available(interaction.user.id,self.selected,self.region)
            if action=='use':
                await interaction.response.send_modal(InventoryQuantity(self.service,self.region,self.selected,'consume'))
            else:
                await interaction.response.send_message('상품을 전달할 같은 지역의 시민을 선택해주세요.',view=TransferUserView(self.service,interaction.user.id,self.region,self.selected),ephemeral=True)
        else:
            size=self.service.cog.policy['shop_policy']['products_per_page']
            offset=max(0,self.offset+(-size if action=='previous' else size if action=='next' else 0))
            await self.service.listing(interaction,self.region,offset,True)


class TransferUserView(PortalView):
    """Discord 사용자 선택으로 상품 전달 대상을 지정한다."""

    def __init__(self,service,user_id,region,product):
        """직접 사용자 ID를 입력하지 않는 단일 대상 메뉴를 만든다."""
        super().__init__(service.portal,user_id)
        self.service,self.region,self.product=service,region,product
        self.menu=discord.ui.UserSelect(placeholder='상품을 전달할 시민 선택',min_values=1,max_values=1)
        self.menu.callback=self.select
        self.add_item(self.menu)

    async def select(self,interaction):
        """봇·본인을 제외하고 실제 시민 대상 수량을 입력받는다."""
        user=self.menu.values[0]
        if user.bot or user.id==interaction.user.id:
            raise ValueError('본인이나 봇에게 상품을 전달할 수 없습니다.')
        if current_location(self.service.db.cursor(),user.id)!=self.region:
            raise ValueError('같은 지역의 시민을 선택해주세요.')
        await interaction.response.send_modal(InventoryQuantity(self.service,self.region,self.product,'transfer',user.id))


class InventoryQuantity(UIModal):
    """선택한 상품의 소비·전달 수량만 입력받는다."""

    def __init__(self,service,region,product,mode,recipient=None):
        """상품과 대상은 선택 메뉴 결과로 고정한다."""
        super().__init__(service.cog,title='상품 소비 수량' if mode=='consume' else '상품 전달 수량')
        self.service,self.region,self.product,self.mode,self.recipient=service,region,product,mode,recipient
        self.quantity=discord.ui.TextInput(label='상품 수량',default='1',max_length=13)
        self.add_item(self.quantity)

    async def on_submit(self,interaction):
        """현재 보유량·위치로 실행 전 최종 확인을 표시한다."""
        self.service.cog.require(interaction)
        product=self.service.available(interaction.user.id,self.product,self.region)
        quantity=integer(str(self.quantity),'상품 수량')
        if quantity>product['quantity'] or current_location(self.service.db.cursor(),interaction.user.id)!=self.region:
            raise ValueError('현재 지역의 보유 상품 수량을 확인해주세요.')
        if self.mode=='consume' and not product['consumable']:
            raise ValueError('소비 가능한 상품을 선택해주세요.')
        if self.recipient is not None and current_location(self.service.db.cursor(),self.recipient)!=self.region:
            raise ValueError('전달 대상이 다른 지역으로 이동했습니다.')
        target=f'수신 시민 <@{self.recipient}>' if self.recipient else '자발적 소비 · Nex 보상 없음'
        embed=create_embed('🎒 상품 전달 확인' if self.recipient else '🎒 상품 소비 확인',f"**{safe(product['name'],60)} {quantity:,}개**\n{target}\n선택한 상품 수량만 보관함에서 차감됩니다.")
        await interaction.response.send_message(embed=embed,view=InventoryConfirm(self.service,interaction.user.id,self.region,self.product,quantity,self.mode,self.recipient),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def on_error(self,interaction,error):
        """수량·보관 지역 오류를 기존 안내로 전달한다."""
        await self.service.cog.error(interaction,error)


class InventoryConfirm(PortalView):
    """시민 자격·지역·보유량을 최종 재검사하고 한 번만 실행한다."""

    def __init__(self,service,user_id,region,product,quantity,mode,recipient=None):
        """확인 조건과 중복 방지 요청 키를 보관한다."""
        super().__init__(service.portal,user_id)
        self.service,self.region,self.product,self.quantity,self.mode,self.recipient=service,region,product,quantity,mode,recipient
        self.key=f'goods-use:{uuid.uuid4()}'
        button=discord.ui.Button(label='전달 확정' if recipient else '소비 확정',style=discord.ButtonStyle.success)
        button.callback=self.confirm
        self.add_item(button)

    async def confirm(self,interaction):
        """점유 중 이동이나 시민권 상실이면 상품을 옮기지 않는다."""
        cog=self.service.cog
        cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with cog.lock:
            await cog.citizen(interaction.user.id)
            if self.recipient is not None:
                await cog.citizen(self.recipient)
                result=transfer_goods(self.service.db,interaction.user.id,self.recipient,self.product,self.region,self.quantity,self.key,int(time.time()),cog.policy)
            else:
                result=consume_goods(self.service.db,interaction.user.id,self.product,self.region,self.quantity,self.key,int(time.time()),cog.policy)
        await interaction.followup.send(f"상품 {result['quantity']:,}개 {'전달' if self.recipient else '소비'}를 완료했습니다.",ephemeral=True)
