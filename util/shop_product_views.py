"""상품 ID를 입력하지 않는 점주용 등록·편집·재고 화면이다."""

import time
import uuid

import discord

from util.embed import create_embed
from util.shop_ui import UIModal
from util.economy import nex,active_account
from util.shops import require_shop,shop_row
from util.shop_products import product_item,catalog_item,register_product,restock_product,edit_product,delete_product
from util.shop_portal import PortalView
from util.shop_common import integer
from util.shop_views import safe


class ProductService:
    """점주 상품 화면을 기존 경제 잠금과 상품 엔진에 연결한다."""

    def __init__(self,portal):
        """동일한 개인 상점 포털과 DB를 공유한다."""
        self.portal,self.cog,self.db=portal,portal.cog,portal.db

    def require(self,interaction,shop_id):
        """현재 서버의 점주만 상품 화면을 이용하게 한다."""
        self.cog.require(interaction)
        return require_shop(self.db.cursor(),shop_id,interaction.user.id,owner=True)

    async def listing(self,interaction,shop_id,offset=0,edit=False):
        """삭제되지 않은 상품을 이름·가격·재고·상태로 페이지 표시한다."""
        self.require(interaction,shop_id)
        size=self.cog.policy['shop_policy']['products_per_page']
        rows=self.db.execute('SELECT * FROM products WHERE shop_id=? AND deleted_at IS NULL ORDER BY id LIMIT ? OFFSET ?',(shop_id,size+1,offset)).fetchall()
        embed=create_embed('📦 상품·재고 관리','\n\n'.join(f"**{safe(r['emoji'],80)} {safe(r['name'],60)}**\n{nex(r['price'])} · 재고 {r['quantity']:,}개 · {'판매 중' if r['is_active'] else '판매 중지'}" for r in rows[:size]) or '등록된 상품이 없습니다. 상품 등록을 눌러주세요.')
        embed.set_footer(text=f'Nexus | 점주 전용 · {offset//size+1}페이지')
        view=ProductList(self,interaction.user.id,shop_id,rows[:size],offset,len(rows)>size)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)

    def detail(self,shop_id,ident):
        """상품 이름·설명·입고 기준과 현재 재고를 표시한다."""
        product=product_item(self.db.cursor(),shop_id,ident)
        catalog=catalog_item(self.db.cursor(),product['goods_id'],False)
        embed=create_embed(f"📦 상품 관리 — {safe(product['name'],60)}",safe(product['description'] or '등록된 설명이 없습니다.',200))
        for label,value in [('판매 가격',nex(product['price'])),('현재 재고',f"{product['quantity']:,}개"),
                ('판매 상태','판매 중' if product['is_active'] else '판매 중지'),('표준 상품',safe(catalog['name'],80)),
                ('카탈로그 입고 단가',nex(catalog['supply_price']) if catalog['supply_price'] else '관리자 설정 필요')]:
            embed.add_field(name=label,value=value)
        embed.set_footer(text='Nexus | 상품 삭제 시 남은 재고는 개인 보관함에 반환')
        return embed

    async def open_detail(self,interaction,shop_id,ident,edit=True):
        """점주 권한을 재확인하고 선택 상품의 관리 화면을 연다."""
        self.require(interaction,shop_id)
        embed=self.detail(shop_id,ident)
        view=ProductDetail(self,interaction.user.id,shop_id,ident)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)

    async def catalog(self,interaction,shop_id,offset=0,mode='paid',edit=False):
        """등록할 카탈로그와 초기 입고 방식을 선택한다."""
        self.require(interaction,shop_id)
        rows=self.db.execute('SELECT * FROM goods_catalog WHERE is_active=1 ORDER BY category,name LIMIT 6 OFFSET ?',(offset,)).fetchall()
        embed=create_embed('🗂️ 상품 등록 — 표준 상품 선택','\n'.join(f"{safe(r['emoji'],80)} **{safe(r['name'],70)}** · {safe(r['category'],50)} · 입고 {nex(r['supply_price']) if r['supply_price'] else '단가 미설정'}" for r in rows[:5]) or '등록 가능한 카탈로그가 없습니다.')
        embed.add_field(name='초기 재고',value='유료 입고는 관리자 카탈로그 단가를 국고에 지불합니다. 보유 상품 입고는 상점 지역의 개인 상품을 옮깁니다. 초기 재고 0개로도 등록할 수 있습니다.',inline=False)
        view=CatalogSelect(self,interaction.user.id,shop_id,rows[:5],offset,len(rows)>5,mode)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)


class ProductView(PortalView):
    """상품 개인 화면에 현재 점주 소유권 검사를 더한다."""

    def __init__(self,service,user_id,shop_id):
        """대상 상점과 상품 처리기를 보관한다."""
        super().__init__(service.portal,user_id)
        self.service,self.shop_id=service,shop_id

    async def interaction_check(self,interaction):
        """사용자와 현재 점주를 모두 다시 검사한다."""
        if not await super().interaction_check(interaction):
            return False
        self.service.require(interaction,self.shop_id)
        return True


class ProductList(ProductView):
    """상품 선택·등록·페이지 이동을 이름으로 제공한다."""

    def __init__(self,service,user_id,shop_id,rows,offset,more):
        """현재 보이는 상품을 선택 메뉴에 연결한다."""
        super().__init__(service,user_id,shop_id)
        self.offset=offset
        if rows:
            self.menu=discord.ui.Select(placeholder='관리할 상품 선택',options=[discord.SelectOption(label=f"{r['name']} · {r['quantity']:,}개"[:100],value=str(r['id'])) for r in rows])
            self.menu.callback=self.select
            self.add_item(self.menu)
        for action,label,disabled in [('previous','이전',offset==0),('next','다음',not more),('register','상품 등록',False),('back','돌아가기',False)]:
            button=discord.ui.Button(label=label,custom_id=action,disabled=disabled,row=1)
            button.callback=self.action
            self.add_item(button)

    async def select(self,interaction):
        """선택한 상품의 관리 화면으로 같은 메시지를 바꾼다."""
        await self.service.open_detail(interaction,self.shop_id,int(self.menu.values[0]))

    async def action(self,interaction):
        """상품 등록·페이지 이동 또는 점주 대시보드로 복귀한다."""
        action=interaction.data['custom_id'].split(':')[-1]
        if action=='register':
            await self.service.catalog(interaction,self.shop_id,edit=True)
        elif action=='back':
            await self.portal.manage(interaction,str(self.shop_id),True)
        else:
            size=self.service.cog.policy['shop_policy']['products_per_page']
            await self.service.listing(interaction,self.shop_id,max(0,self.offset+(-size if action=='previous' else size)),True)


class CatalogSelect(ProductView):
    """표준 상품과 초기 재고의 유료/보유 방식을 고른다."""

    def __init__(self,service,user_id,shop_id,rows,offset,more,mode):
        """선택한 카탈로그 내부 값은 사용자에게 입력받지 않는다."""
        super().__init__(service,user_id,shop_id)
        self.offset,self.mode,self.selected=offset,mode,rows[0]['id'] if rows else None
        self.menu=discord.ui.Select(placeholder='표준 상품 선택',options=[discord.SelectOption(label=r['name'][:100],value=r['id'],default=index==0) for index,r in enumerate(rows)] or [discord.SelectOption(label='카탈로그 없음',value='none')],disabled=not rows)
        self.menu.callback=self.select
        self.add_item(self.menu)
        self.source=discord.ui.Select(placeholder='초기 입고 방식',options=[discord.SelectOption(label=label,value=value,default=value==mode) for value,label in [('paid','유료 입고 · 국고에 입고비 지급'),('inventory','보유 상품 입고 · 개인 보관함에서 이동')]],row=1)
        self.source.callback=self.choose_source
        self.add_item(self.source)
        for action,label,disabled in [('previous','이전',offset==0),('next','다음',not more),('form','등록 양식',not rows),('back','돌아가기',False)]:
            button=discord.ui.Button(label=label,custom_id=action,disabled=disabled,row=2)
            button.callback=self.action
            self.add_item(button)

    async def select(self,interaction):
        """선택 상품을 화면에 유지하고 실제 등록은 양식에서 진행한다."""
        self.selected=self.menu.values[0]
        for option in self.menu.options:
            option.default=option.value==self.selected
        await interaction.response.edit_message(view=self)

    async def choose_source(self,interaction):
        """유료 또는 보유 상품 입고 선택을 갱신한다."""
        self.mode=self.source.values[0]
        for option in self.source.options:
            option.default=option.value==self.mode
        await interaction.response.edit_message(view=self)

    async def action(self,interaction):
        """등록 양식을 열거나 카탈로그 페이지를 바꾼다."""
        action=interaction.data['custom_id'].split(':')[-1]
        if action=='form':
            await interaction.response.send_modal(RegisterProductModal(self.service,self.shop_id,self.selected,self.mode))
        elif action=='back':
            await self.service.listing(interaction,self.shop_id,edit=True)
        else:
            await self.service.catalog(interaction,self.shop_id,max(0,self.offset+(-5 if action=='previous' else 5)),self.mode,True)


class RegisterProductModal(UIModal):
    """상품명·설명·가격·초기 재고·이모지 다섯 항목을 입력받는다."""

    def __init__(self,service,shop_id,catalog,mode):
        """선택한 표준 상품을 기본 이름과 이모지에 반영한다."""
        super().__init__(service.cog,title='상품 등록')
        self.service,self.shop_id,self.catalog,self.mode=service,shop_id,catalog,mode
        item=catalog_item(service.db.cursor(),catalog)
        self.inputs={}
        for key,label,maximum,required,default in [('name','상품 이름',40,True,item['name'][:40]),('description','상품 설명',200,False,''),
                ('price','판매 가격 (정수 Nex)',13,True,''),('quantity','초기 재고 (0 이상)',13,True,'0'),('emoji','상품 이모지',80,False,item['emoji'])]:
            field=discord.ui.TextInput(label=label,max_length=maximum,required=required,default=default,
                style=discord.TextStyle.paragraph if key=='description' else discord.TextStyle.short)
            self.inputs[key]=field
            self.add_item(field)

    async def on_submit(self,interaction):
        """입력값을 검사하고 초기 입고 대금을 최종 확인시킨다."""
        self.service.require(interaction,self.shop_id)
        values={key:str(field).strip() for key,field in self.inputs.items()}
        values['price']=integer(values['price'],'판매 가격')
        values['quantity']=integer(values['quantity'],'초기 재고',zero=True)
        item=catalog_item(self.service.db.cursor(),self.catalog)
        cost=(item['supply_price'] or 0)*values['quantity'] if self.mode=='paid' else 0
        if self.mode=='paid' and values['quantity'] and not item['supply_price']:
            raise ValueError('관리자가 입고 단가를 먼저 설정해야 합니다. 초기 재고 0 또는 보유 입고를 선택해주세요.')
        embed=create_embed('📦 상품 등록 확인',f"**{safe(values['name'],60)}** · 판매가 {nex(values['price'])}\n초기 재고 {values['quantity']:,}개 · {'유료 입고' if self.mode=='paid' else '개인 상품 입고'}\n입고 비용 **{nex(cost)}** → 국고")
        await interaction.response.send_message(embed=embed,view=ProductConfirm(self.service,interaction.user.id,self.shop_id,'register',dict(catalog=self.catalog,mode=self.mode,unit=item['supply_price'],**values)),ephemeral=True)

    async def on_error(self,interaction,error):
        """상품 등록 오류를 기존 개인 안내로 전달한다."""
        await self.service.cog.error(interaction,error)


class ProductDetail(ProductView):
    """상품 편집·판매 상태·입고/회수·삭제 버튼을 제공한다."""

    def __init__(self,service,user_id,shop_id,ident):
        """현재 상품의 각 조작을 세 줄로 나눠 배치한다."""
        super().__init__(service,user_id,shop_id)
        self.ident=ident
        product=product_item(service.db.cursor(),shop_id,ident)
        for index,(action,label) in enumerate([('name','이름 변경'),('price','가격 변경'),('description','설명 변경'),('emoji','이모지 변경'),
                ('paid','유료 입고'),('inventory','보유 상품 입고'),('withdraw','보관함 회수'),('discard','재고 폐기'),
                ('toggle','판매 중지' if product['is_active'] else '판매 재개'),('delete','상품 삭제'),('back','돌아가기')]):
            button=discord.ui.Button(label=label,custom_id=action,row=index//3,style=discord.ButtonStyle.danger if action in ('delete','discard') else discord.ButtonStyle.secondary)
            button.callback=self.action
            self.add_item(button)

    async def action(self,interaction):
        """실제 실행 직전 다시 검증하는 모달·최종 확인을 연다."""
        self.service.require(interaction,self.shop_id)
        action=interaction.data['custom_id'].split(':')[-1]
        product=product_item(self.service.db.cursor(),self.shop_id,self.ident)
        if action=='back':
            await self.service.listing(interaction,self.shop_id,edit=True)
        elif action in ('name','price','description','emoji','paid','inventory','withdraw','discard'):
            await interaction.response.send_modal(ProductActionModal(self.service,self.shop_id,self.ident,action))
        else:
            embed=create_embed('⚠️ 상품 삭제 확인' if action=='delete' else '상품 판매 상태 변경',
                f"**{safe(product['name'])}**\n"+('남은 상품은 개인 보관함에 반환하며 과거 거래와 판매된 상품은 유지합니다.' if action=='delete' else '선택한 상품의 판매 상태만 변경합니다.'))
            await interaction.response.send_message(embed=embed,view=ProductConfirm(self.service,interaction.user.id,self.shop_id,action,dict(ident=self.ident,version=product['version'],is_active=1-product['is_active'])),ephemeral=True)


class ProductActionModal(UIModal):
    """한 상품의 수정값 또는 입고/회수할 수량을 받는다."""

    def __init__(self,service,shop_id,ident,action):
        """수정 항목과 현재 상품 버전을 저장한다."""
        super().__init__(service.cog,title='상품 관리')
        self.service,self.shop_id,self.ident,self.action=service,shop_id,ident,action
        product=product_item(service.db.cursor(),shop_id,ident)
        self.version=product['version']
        numeric=action in ('price','paid','inventory','withdraw','discard')
        label={'name':'새 상품 이름','price':'새 판매 가격 (Nex)','description':'상품 설명','emoji':'상품 이모지'}.get(action,'상품 수량')
        self.value=discord.ui.TextInput(label=label,max_length=13 if numeric else 200 if action=='description' else 80 if action=='emoji' else 40,
            required=action!='description',default=str(product[action] or '') if action in ('name','price','description','emoji') else '',
            style=discord.TextStyle.paragraph if action=='description' else discord.TextStyle.short)
        self.add_item(self.value)

    async def on_submit(self,interaction):
        """입고 비용 또는 변경값을 확인한 뒤 최종 버튼으로 넘긴다."""
        self.service.require(interaction,self.shop_id)
        product=product_item(self.service.db.cursor(),self.shop_id,self.ident)
        payload=dict(ident=self.ident,version=self.version)
        if self.action in ('paid','inventory','withdraw','discard'):
            quantity=integer(str(self.value),'상품 수량')
            item=catalog_item(self.service.db.cursor(),product['goods_id'],False)
            payload.update(quantity=quantity,unit=item['supply_price'])
            cost=(item['supply_price'] or 0)*quantity if self.action=='paid' else 0
            detail=f"{quantity:,}개 · 입고 비용 {nex(cost)}\n{'입고 단가 미설정 시 실행할 수 없습니다.' if self.action=='paid' and not item['supply_price'] else ''}"
        else:
            value=integer(str(self.value),'판매 가격') if self.action=='price' else str(self.value).strip()
            payload['changes']={self.action:value}
            detail=safe(value,300)
        embed=create_embed('📦 상품 변경 확인',f"**{safe(product['name'])}**\n{detail}")
        await interaction.response.send_message(embed=embed,view=ProductConfirm(self.service,interaction.user.id,self.shop_id,self.action,payload),ephemeral=True)

    async def on_error(self,interaction,error):
        """수량·가격 입력 실패를 기존 안내로 전달한다."""
        await self.service.cog.error(interaction,error)


class ProductConfirm(ProductView):
    """상품 변경 요청의 고유 키와 현재 시민권·점주 검사를 유지한다."""

    def __init__(self,service,user_id,shop_id,action,payload):
        """확인 화면에 한 번의 변경 요청 키를 부여한다."""
        super().__init__(service,user_id,shop_id)
        self.action,self.payload,self.key=action,payload,f'product:{uuid.uuid4()}'
        button=discord.ui.Button(label='변경 확정',style=discord.ButtonStyle.danger if action in ('delete','discard') else discord.ButtonStyle.success)
        button.callback=self.confirm
        self.add_item(button)

    async def confirm(self,interaction):
        """최종 클릭 때 자격·권한·단가·재고를 재확인하고 원자적으로 처리한다."""
        cog,db=self.service.cog,self.service.db
        self.service.require(interaction,self.shop_id)
        await interaction.response.defer(ephemeral=True,thinking=True)
        p=self.payload
        async with cog.lock:
            await cog.citizen(interaction.user.id)
            stamp=int(time.time())
            if self.action=='register':
                result=register_product(db,interaction.user.id,self.shop_id,p['catalog'],p['name'],p['description'],p['price'],p['quantity'],p['emoji'],p['mode'],self.key,stamp,cog.policy,p['unit'])
            elif self.action in ('paid','inventory','withdraw','discard'):
                result=restock_product(db,interaction.user.id,self.shop_id,p['ident'],p['quantity'],self.action,self.key,stamp,cog.policy,p['unit'])
            elif self.action=='delete':
                delete_product(db,interaction.user.id,self.shop_id,p['ident'],self.key,stamp,cog.policy)
                result=None
            else:
                result=edit_product(db,interaction.user.id,self.shop_id,p['ident'],{'is_active':p['is_active']} if self.action=='toggle' else p['changes'],self.key,stamp,cog.policy,p['version'])
        if result is None:
            await interaction.followup.send('상품을 삭제하고 남은 재고를 개인 보관함에 반환했습니다.',ephemeral=True)
        else:
            await interaction.followup.send(embed=self.service.detail(self.shop_id,result['product_id']),view=ProductDetail(self.service,interaction.user.id,self.shop_id,result['product_id']),ephemeral=True)
