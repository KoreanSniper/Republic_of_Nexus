"""상점 방문부터 수량·세금·잔액 확인과 결제까지 개인 화면으로 제공한다."""

import time
import uuid

import discord

from util.embed import create_embed
from util.shop_ui import UIModal
from util.economy import active_account,nex,validate_amount,transfer_tax,policy as economy_policy
from util.shops import shop_row,buy_shop
from util.shop_location import current_location
from util.shop_common import integer
from util.shop_portal import PortalView,STATES
from util.shop_views import safe


class SalesService:
    """기존 결제 엔진과 개인 방문·최종 확인 화면을 연결한다."""

    def __init__(self,portal):
        """상점의 DB·역할 검사·경제 잠금을 공유한다."""
        self.portal,self.cog,self.db=portal,portal.cog,portal.db

    async def visit(self,interaction,shop_id,offset=0,edit=False,back_state=None):
        """판매 상품과 품절 상태를 상점 정보 아래에 직접 표시한다."""
        self.cog.require(interaction)
        shop=shop_row(self.db.cursor(),shop_id)
        buyer=active_account(self.db.cursor(),interaction.user.id)
        size=self.cog.policy['shop_policy']['products_per_page']
        count=self.db.execute('SELECT COUNT(*) FROM products WHERE shop_id=? AND is_active=1 AND deleted_at IS NULL',(shop_id,)).fetchone()[0]
        offset=max(0,min(offset,max(0,(count-1)//size)*size))
        rows=self.db.execute('SELECT * FROM products WHERE shop_id=? AND is_active=1 AND deleted_at IS NULL ORDER BY id LIMIT ? OFFSET ?',(shop_id,size+1,offset)).fetchall()
        embed=self.portal.overview(shop_id,interaction.user.id)
        for row in rows[:size]:
            stock=f"재고 {row['quantity']:,}개" if row['quantity'] else '품절'
            embed.add_field(name=f"{safe(row['emoji'],40)} {safe(row['name'],60)}",value=f"**{nex(row['price'])}** · {stock}\n{safe(row['description'] or '',120)}",inline=False)
        if not rows:
            embed.add_field(name='판매 상품',value='등록된 판매 상품이 없습니다.',inline=False)
        moving=bool(self.db.execute('SELECT 1 FROM travel WHERE user_id=?',(interaction.user.id,)).fetchone())
        available=shop['business_state']=='open' and buyer['department']==shop['department'] and not moving and interaction.user.id!=shop['owner_id']
        if not available:
            embed.add_field(name='구매 조건',value='영업 중이며 현재 위치와 같은 지역의 상점에서 구매할 수 있습니다. 이동 중이거나 자신의 상점인 경우 구매할 수 없습니다.',inline=False)
        embed.set_footer(text=f'Nexus | 상점 대시보드 · {offset//size+1}/{max(1,(count+size-1)//size)}페이지')
        view=VisitSalesView(self,interaction.user.id,shop_id,rows[:size],offset,len(rows)>size,available,back_state)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    def quote(self,user_id,shop_id,ident,quantity):
        """구매 당시 가격·재고·위치·잔액·세금 조건을 다시 계산한다."""
        rules=self.cog.policy['shop_policy']
        validate_amount(quantity)
        if quantity>rules['maximum_purchase_quantity']:
            raise ValueError('한 번에 구매할 수 있는 최대 수량을 초과했습니다.')
        shop=shop_row(self.db.cursor(),shop_id)
        if shop['business_state']!='open':
            raise ValueError('현재 영업 중인 상점이 아닙니다.')
        if shop['owner_id']==user_id:
            raise ValueError('자신의 상점에서 구매할 수 없습니다.')
        if current_location(self.db.cursor(),user_id)!=shop['department']:
            raise ValueError('현재 위치와 같은 지역의 상점에서 구매해주세요.')
        product=self.db.execute('SELECT * FROM products WHERE id=? AND shop_id=? AND is_active=1 AND deleted_at IS NULL',(ident,shop_id)).fetchone()
        if product is None or product['quantity']<quantity:
            raise ValueError('상품이 삭제되거나 판매 중지되었거나 재고가 부족합니다. 상점 화면을 새로고침해주세요.')
        total=quantity*product['price']
        validate_amount(total)
        buyer=active_account(self.db.cursor(),user_id)
        active_account(self.db.cursor(),shop['owner_id'])
        if buyer['balance']<total:
            raise ValueError('상품을 구매할 Nex가 부족합니다.')
        tax=transfer_tax(total,rules['consumer_trade_tax_bps'],economy_policy(self.db.cursor())['rounding'])
        embed=create_embed('🛒 상품 구매 확인',f"**{safe(product['emoji'],40)} {safe(product['name'],60)}**",discord.Color(0x57F287))
        for label,value in [('개당 가격',nex(product['price'])),('구매 수량',f'{quantity:,}개'),('상품 금액',nex(total)),
                ('거래세 · 판매자 부담',nex(tax)),('판매자 수익',nex(total-tax)),('최종 결제 금액',f'**{nex(total)}**'),
                ('구매 전 잔액',nex(buyer['balance'])),('구매 후 잔액',nex(buyer['balance']-total))]:
            embed.add_field(name=label,value=value,inline=label!='최종 결제 금액')
        embed.set_footer(text='Nexus | 정수 Nex · 확정 시 현재 거래 조건 재검사')
        snapshot=dict(shop=shop_id,product=ident,quantity=quantity,price=product['price'],version=product['version'],owner=shop['owner_id'],department=shop['department'],tax_bps=rules['consumer_trade_tax_bps'])
        return embed,snapshot

    async def show_quote(self,interaction,shop_id,ident,quantity,edit=False):
        """계산된 견적을 확인·수량 변경·취소 버튼과 함께 표시한다."""
        self.cog.require(interaction)
        embed,snapshot=self.quote(interaction.user.id,shop_id,ident,quantity)
        view=PurchaseSalesView(self,interaction.user.id,snapshot)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)


class VisitSalesView(PortalView):
    """상품 이름 선택과 수량 입력을 방문 화면에서 처리한다."""

    def __init__(self,service,user_id,shop_id,rows,offset,more,available,back_state):
        """구매 가능 상품만 선택하고 페이지·복귀 상태를 보관한다."""
        super().__init__(service.portal,user_id)
        self.service,self.shop_id,self.offset,self.back_state=service,shop_id,offset,back_state
        eligible=[r for r in rows if r['quantity']>0]
        self.selected=eligible[0]['id'] if eligible else None
        self.menu=discord.ui.Select(placeholder='구매할 상품 선택',options=[discord.SelectOption(label=f"{r['name']} · {r['price']:,} Nex"[:100],value=str(r['id']),default=index==0) for index,r in enumerate(eligible)] or [discord.SelectOption(label='구매 가능한 상품 없음',value='none')],disabled=not eligible)
        self.menu.callback=self.select
        self.add_item(self.menu)
        for action,label,disabled in [('buy','구매하기',not available or not eligible),('previous','이전',offset==0),('next','다음',not more),('refresh','새로고침',False),('back','돌아가기',False)]:
            button=discord.ui.Button(label=label,custom_id=action,row=1,disabled=disabled)
            button.callback=self.action
            self.add_item(button)

    async def select(self,interaction):
        """상품 선택만 갱신하고 아직 결제하지 않는다."""
        self.selected=int(self.menu.values[0])
        for option in self.menu.options:
            option.default=option.value==str(self.selected)
        await interaction.response.edit_message(view=self)

    async def action(self,interaction):
        """수량 양식 또는 현재 페이지·검색 목록으로 연결한다."""
        action=interaction.data['custom_id'].split(':')[-1]
        if action=='buy':
            await interaction.response.send_modal(PurchaseQuantityModal(self.service,self.shop_id,self.selected))
        elif action=='back':
            await self.portal.search(interaction,edit=True,**(self.back_state or {}))
        else:
            size=self.service.cog.policy['shop_policy']['products_per_page']
            offset=max(0,self.offset+(-size if action=='previous' else size if action=='next' else 0))
            await self.service.visit(interaction,self.shop_id,offset,True,self.back_state)


class PurchaseQuantityModal(UIModal):
    """선택 상품의 수량을 입력해 결제 전 견적을 확인한다."""

    def __init__(self,service,shop_id,ident,quantity=1,edit=False):
        """기존 확인 화면의 수량 변경도 같은 양식을 사용한다."""
        super().__init__(service.cog,title='상품 구매 수량')
        self.service,self.shop_id,self.ident,self.edit=service,shop_id,ident,edit
        self.quantity=discord.ui.TextInput(label='구매 수량',default=str(quantity),max_length=13)
        self.add_item(self.quantity)

    async def on_submit(self,interaction):
        """양의 정수만 받아 가격·세금·잔액 견적을 다시 만든다."""
        await self.service.show_quote(interaction,self.shop_id,self.ident,integer(str(self.quantity),'구매 수량'),self.edit)

    async def on_error(self,interaction,error):
        """상품 선택 만료와 수량 오류를 개인 안내로 전달한다."""
        await self.service.cog.error(interaction,error)


class PurchaseSalesView(PortalView):
    """구매 확정·수량 변경·취소와 중복 결제 방지를 제공한다."""

    def __init__(self,service,user_id,snapshot):
        """한 확인 화면의 견적과 고유 요청 키를 고정한다."""
        super().__init__(service.portal,user_id)
        self.service,self.snapshot,self.key=service,snapshot,f'shop-purchase:{uuid.uuid4()}'
        for action,label,style in [('confirm','구매 확정',discord.ButtonStyle.success),('quantity','수량 변경',discord.ButtonStyle.secondary),('cancel','취소',discord.ButtonStyle.secondary)]:
            button=discord.ui.Button(label=label,custom_id=action,style=style)
            button.callback=self.action
            self.add_item(button)
        self.cancelled=False
        self.started=False
        self.failure_logged=False

    async def action(self,interaction):
        """현재 견적을 승인하거나 대금 이동 없이 수량 변경·취소한다."""
        action=interaction.data['custom_id'].split(':')[-1]
        if self.cancelled:
            raise ValueError('취소한 구매입니다. 상점에서 다시 선택해주세요.')
        if self.started and action!='confirm':
            await interaction.response.send_message('이미 구매 확정을 요청했습니다. 처리 결과를 확인해주세요.',ephemeral=True)
            return
        if action=='cancel':
            self.cancelled=True
            await interaction.response.edit_message(embed=create_embed('구매 취소','결제하지 않았습니다.'),view=None)
        elif action=='quantity':
            p=self.snapshot
            await interaction.response.send_modal(PurchaseQuantityModal(self.service,p['shop'],p['product'],p['quantity'],True))
        else:
            await self.confirm(interaction)

    async def confirm(self,interaction):
        """시민 자격과 당시 조건을 재검사해 결제·재고·세금을 한 번만 기록한다."""
        self.service.cog.require(interaction)
        if self.cancelled:
            raise ValueError('이미 취소한 구매입니다.')
        self.started=True
        await interaction.response.defer(ephemeral=True,thinking=True)
        cog,db,p=self.service.cog,self.service.db,self.snapshot
        async with cog.lock:
            await cog.citizen(interaction.user.id)
            await cog.citizen(p['owner'])
            try:
                result=buy_shop(db,p['shop'],interaction.user.id,p['product'],p['quantity'],p['price'],self.key,int(time.time()),cog.policy,
                    p['owner'],p['department'],p['version'],p['tax_bps'])
            except ValueError as error:
                if not self.failure_logged:
                    from util.shop_logging import queue_shop_error
                    queue_shop_error(db,interaction.user.id,str(error),p['shop'])
                    error._shop_logged=True
                    self.failure_logged=True
                try:
                    embed,snapshot=self.service.quote(interaction.user.id,p['shop'],p['product'],p['quantity'])
                except ValueError:
                    raise error
                if snapshot==p:
                    raise error
                embed.title='가격·조건 변경 — 결제하지 않았습니다'
                await interaction.followup.send(embed=embed,view=PurchaseSalesView(self.service,interaction.user.id,snapshot),ephemeral=True)
                return
        await interaction.followup.send(embed=create_embed('✅ 상품 구매 완료',f"상품 {result['quantity']:,}개를 구매했습니다.\n최종 결제 {nex(result['amount'])}\n상품은 상점 지역의 개인 보관함에 저장되었습니다."),ephemeral=True)
