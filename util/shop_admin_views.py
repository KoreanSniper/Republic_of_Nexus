"""경제 관리자가 사유를 남기며 상점·카탈로그를 관리하는 개인 화면이다."""

import time
import uuid

import discord

from util.embed import create_embed
from util.economy import nex
from util.shops import shop_row
from util.shop_common import integer
from util.shop_admin import admin_shop_action,admin_product_action,admin_catalog_update
from util.shop_ui import UIFrame,UIModal
from util.shop_views import safe
from util.shop_portal import STATES


class AdminService:
    """현재 경제 관리 권한 또는 지정 역할을 매 실행마다 검증한다."""

    def __init__(self,portal):
        """독립 상점 원장과 실제 서버 권한을 연결한다."""
        self.portal,self.cog,self.db=portal,portal.cog,portal.db

    def require(self,interaction):
        """서버 소유자·경제 관리자·명시된 상점 관리자 역할만 허용한다."""
        economy=self.cog.bot.get_cog('Economy')
        economy.require_guild(interaction)
        role=self.cog.bot.public_config.get('SHOP_ADMIN_ROLE_ID')
        if role:
            try:
                role=int(role)
            except (ValueError,TypeError):
                raise ValueError('SHOP_ADMIN_ROLE_ID를 올바른 역할 ID로 설정해주세요.') from None
        if role and role in {r.id for r in interaction.user.roles}:
            return
        economy.require_admin(interaction)

    async def recheck(self,interaction):
        """최종 변경 직전에 실제 서버 멤버의 현재 경제 권한을 다시 조회한다."""
        self.require(interaction)
        guild=self.cog.bot.get_guild(self.cog.bot.target_guild.id)
        if guild is None:
            raise ValueError('지정 서버를 찾을 수 없습니다.')
        member=await guild.fetch_member(interaction.user.id)
        role=self.cog.bot.public_config.get('SHOP_ADMIN_ROLE_ID')
        designated=bool(role and int(role) in {r.id for r in member.roles})
        if member.bot or not (designated or self.cog.bot.get_cog('Economy').is_economy_admin(member)):
            raise discord.app_commands.CheckFailure('현재 상점 관리 권한이 없습니다.')

    async def listing(self,interaction,offset=0,edit=False,query=''):
        """전체 지역의 영업·폐점 상점을 이름으로 탐색한다."""
        self.require(interaction)
        pattern='%'+query.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')[:80]+'%'
        rows=self.db.execute("SELECT s.*,d.name region FROM shops s JOIN departments d ON d.id=s.department WHERE s.name LIKE ? ESCAPE '\\' ORDER BY s.id DESC LIMIT 6 OFFSET ?",(pattern,offset)).fetchall()
        embed=create_embed('🛡️ 경제 상점관리','\n\n'.join(f"**{safe(r['name'],60)}** · {safe(r['region'])}\n점주 <@{r['owner_id']}> · {'폐점' if r['status']=='closed' else STATES.get(r['business_state'],'상태 확인')}" for r in rows[:5]) or '검색 결과가 없습니다.',discord.Color(0xE67E22))
        embed.set_footer(text=f'Nexus | 경제 관리자 전용 · {offset//5+1}페이지 · 모든 변경에 사유 기록')
        view=AdminListView(self,interaction.user.id,rows[:5],offset,len(rows)>5,query)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def detail(self,interaction,shop_id,edit=False,product_offset=0):
        """폐점 자료도 유지하며 상태·상품 제한과 거래 조사를 연결한다."""
        self.require(interaction)
        shop=shop_row(self.db.cursor(),shop_id,False)
        place=self.db.execute('SELECT name FROM departments WHERE id=?',(shop['department'],)).fetchone()[0]
        embed=create_embed(f"🛡️ 상점 관리 — {safe(shop['name'],60)}",f"점주 <@{shop['owner_id']}> · 📍 {safe(place)}\n상태: {'폐점' if shop['status']=='closed' else STATES.get(shop['business_state'],'상태 확인')}\n정지 사유: {safe(shop['suspension_reason'] or '없음',500)}",discord.Color(0xE67E22))
        rows=self.db.execute('SELECT * FROM products WHERE shop_id=? AND deleted_at IS NULL ORDER BY id LIMIT 26 OFFSET ?',(shop_id,product_offset)).fetchall()
        view=AdminShopView(self,interaction.user.id,shop_id,shop,rows[:25],product_offset,len(rows)>25)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)

    async def catalog(self,interaction,offset=0,edit=False):
        """국가 카탈로그의 현재 입고 원가·소비·활성 상태를 조회한다."""
        self.require(interaction)
        rows=self.db.execute('SELECT * FROM goods_catalog ORDER BY name LIMIT 6 OFFSET ?',(offset,)).fetchall()
        embed=create_embed('🗂️ 국가 상품 카탈로그','\n\n'.join(f"**{safe(r['name'],60)}** · {safe(r['category'],40)}\n입고 {nex(r['supply_price']) if r['supply_price'] else '미설정'} · {'소비 가능' if r['consumable'] else '소비 불가'} · {'입고 가능' if r['is_active'] else '입고 중지'}" for r in rows[:5]) or '카탈로그가 없습니다.')
        view=AdminCatalogView(self,interaction.user.id,rows[:5],offset,len(rows)>5)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)


class AdminView(UIFrame):
    """개인 화면 사용자와 현재 경제 관리 권한을 함께 검사한다."""

    def __init__(self,service,user_id):
        """관리자는 시민 역할과 별개로 현재 경제 권한을 사용한다."""
        super().__init__(service.cog,user_id,require_citizen=False)
        self.service=service

    async def interaction_check(self,interaction):
        """권한이 제거된 관리자는 이전 버튼을 사용할 수 없게 한다."""
        if not await super().interaction_check(interaction):
            return False
        self.service.require(interaction)
        return True


class AdminListView(AdminView):
    """상점 이름 선택·검색과 카탈로그 진입을 제공한다."""

    def __init__(self,service,user_id,rows,offset,more,query):
        """전체 지역 상점의 실제 이름을 선택지로 연결한다."""
        super().__init__(service,user_id)
        self.offset,self.query=offset,query
        self.menu=discord.ui.Select(placeholder='관리할 상점 선택',options=[discord.SelectOption(label=f"{r['name']} | {r['region']}"[:100],value=str(r['id'])) for r in rows] or [discord.SelectOption(label='상점 없음',value='none')],disabled=not rows)
        self.menu.callback=self.select
        self.add_item(self.menu)
        for action,label,disabled in [('previous','이전',offset==0),('next','다음',not more),('query','상점 검색',False),('catalog','카탈로그 관리',False),('refresh','새로고침',False)]:
            button=discord.ui.Button(label=label,custom_id=action,row=1,disabled=disabled)
            button.callback=self.action
            self.add_item(button)

    async def select(self,interaction):
        """선택한 상점의 관리자 화면을 연다."""
        await self.service.detail(interaction,int(self.menu.values[0]),True)

    async def action(self,interaction):
        """조회 페이지·검색·카탈로그를 같은 개인 화면에서 전환한다."""
        action=interaction.data['custom_id'].split(':')[-1]
        if action=='catalog':
            await self.service.catalog(interaction,edit=True)
        elif action=='query':
            await interaction.response.send_modal(AdminSearchModal(self.service,self.query))
        else:
            offset=max(0,self.offset+(-5 if action=='previous' else 5 if action=='next' else 0))
            await self.service.listing(interaction,offset,True,self.query)


class AdminSearchModal(UIModal):
    """경제 관리자에게 전체 지역 상점 이름 검색을 제공한다."""

    def __init__(self,service,query):
        """현재 검색어를 개인 양식에 채운다."""
        super().__init__(service.cog,title='관리할 상점 검색',require_citizen=False)
        self.service=service
        self.query=discord.ui.TextInput(label='상점 이름',required=False,max_length=80,default=query)
        self.add_item(self.query)

    async def on_submit(self,interaction):
        """현재 관리 권한으로 검색 결과를 갱신한다."""
        await self.service.listing(interaction,edit=True,query=str(self.query).strip())

    async def on_error(self,interaction,error):
        """관리 검색 오류를 기존 안내에 연결한다."""
        await self.service.cog.error(interaction,error)


class AdminShopView(AdminView):
    """상점 정지·재개·강제 폐점과 개별 상품 제한을 연결한다."""

    def __init__(self,service,user_id,shop_id,shop,products,product_offset=0,more=False):
        """상점 상태에 맞는 관리자 버튼과 상품 선택을 만든다."""
        super().__init__(service,user_id)
        self.shop_id,self.selected=shop_id,products[0]['id'] if products else None
        self.product_offset=product_offset
        self.menu=discord.ui.Select(placeholder='판매 제한할 상품 선택',options=[discord.SelectOption(label=f"{r['name']} · {'제한 중' if r['admin_restricted'] else '제한 없음'}"[:100],value=str(r['id']),default=index==0) for index,r in enumerate(products[:25])] or [discord.SelectOption(label='상품 없음',value='none')],disabled=not products)
        self.menu.callback=self.select
        self.add_item(self.menu)
        closed=shop['status']=='closed'
        for index,(action,label,disabled) in enumerate([('suspend','운영 정지',closed or shop['business_state']=='suspended'),('resume','운영 재개',closed or shop['business_state']!='suspended'),
                ('close','강제 폐점',closed),('restrict','상품 판매 제한',closed or not products),('release','상품 제한 해제',closed or not products),
                ('sales','거래 조사',False),('stats','매출 통계',False),('back','돌아가기',False)]):
            button=discord.ui.Button(label=label,custom_id=action,disabled=disabled,row=1+index//3)
            button.callback=self.action
            self.add_item(button)

        for action,label,disabled in [('products_previous','이전 상품',product_offset==0),('products_next','다음 상품',not more)]:
            button=discord.ui.Button(label=label,custom_id=action,disabled=disabled,row=4)
            button.callback=self.action
            self.add_item(button)

    async def select(self,interaction):
        """상품 ID를 입력받지 않고 제한 대상을 바꾼다."""
        self.selected=int(self.menu.values[0])
        for option in self.menu.options:
            option.default=option.value==str(self.selected)
        await interaction.response.edit_message(view=self)

    async def action(self,interaction):
        """현재 경제 권한으로 조회하거나 사유 필수 변경 양식을 연다."""
        self.service.require(interaction)
        action=interaction.data['custom_id'].split(':')[-1]
        if action in ('products_previous','products_next'):
            await self.service.detail(interaction,self.shop_id,True,max(0,self.product_offset+(-25 if action=='products_previous' else 25)))
        elif action=='back':
            await self.service.listing(interaction,edit=True)
        elif action in ('sales','stats'):
            from util.shop_stats_views import StatisticsService
            stats=StatisticsService(self.service.portal,self.service)
            if action=='sales':
                await stats.transactions(interaction,self.shop_id,edit=True)
            else:
                await stats.show(interaction,self.shop_id,edit=True)
        else:
            await interaction.response.send_modal(AdminReasonModal(self.service,self.shop_id,action,self.selected))


class AdminReasonModal(UIModal):
    """관리 변경에는 항상 사유를 받고 강제 폐점은 상점명도 확인한다."""

    def __init__(self,service,shop_id,action,product):
        """대상과 변경 유형을 양식에 고정한다."""
        super().__init__(service.cog,title={'suspend':'상점 운영 정지','resume':'상점 운영 재개','close':'상점 강제 폐점','restrict':'상품 판매 제한','release':'상품 제한 해제'}[action],require_citizen=False)
        self.service,self.shop_id,self.action,self.product=service,shop_id,action,product
        self.key=f'admin-shop:{uuid.uuid4()}'
        self.reason=discord.ui.TextInput(label='관리 사유',max_length=500,style=discord.TextStyle.paragraph)
        self.add_item(self.reason)
        if action=='close':
            self.name=discord.ui.TextInput(label='확인을 위해 상점 이름 입력',max_length=100)
            self.add_item(self.name)

    async def on_submit(self,interaction):
        """현재 관리 권한·상점·사유를 재검증하여 변경을 기록한다."""
        self.service.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.service.recheck(interaction)
        async with self.service.cog.lock:
            self.service.require(interaction)
            if self.action=='close' and str(self.name).strip()!=shop_row(self.service.db.cursor(),self.shop_id)['name']:
                raise ValueError('상점 이름이 일치하지 않습니다. 강제 폐점하지 않았습니다.')
            if self.action in ('restrict','release'):
                admin_product_action(self.service.db,interaction.user.id,self.shop_id,self.product,self.action=='restrict',str(self.reason),self.key,int(time.time()))
            else:
                admin_shop_action(self.service.db,interaction.user.id,self.shop_id,self.action,str(self.reason),self.key,int(time.time()))
        await interaction.followup.send('상점 관리 작업을 완료하고 사유와 실행자를 기록했습니다.',ephemeral=True)

    async def on_error(self,interaction,error):
        """관리 실패도 부분 처리 없이 개인 안내에 전달한다."""
        await self.service.cog.error(interaction,error)


class AdminCatalogView(AdminView):
    """표준 상품을 이름으로 선택해 단가·소비/입고 정책을 편집한다."""

    def __init__(self,service,user_id,rows,offset,more):
        """현재 카탈로그와 페이지·추가·수정 동작을 연결한다."""
        super().__init__(service,user_id)
        self.offset,self.selected=offset,rows[0]['id'] if rows else None
        self.menu=discord.ui.Select(placeholder='표준 상품 선택',options=[discord.SelectOption(label=r['name'][:100],value=r['id'],default=index==0) for index,r in enumerate(rows)] or [discord.SelectOption(label='카탈로그 없음',value='none')],disabled=not rows)
        self.menu.callback=self.select
        self.add_item(self.menu)
        for index,(action,label,disabled) in enumerate([('previous','이전',offset==0),('next','다음',not more),('add','상품 추가',False),('edit','원가·소비 설정',not rows),('toggle','입고 허용/중지',not rows),('back','돌아가기',False)]):
            button=discord.ui.Button(label=label,custom_id=action,disabled=disabled,row=1+index//3)
            button.callback=self.action
            self.add_item(button)

    async def select(self,interaction):
        """카탈로그 내부 식별자를 노출하지 않고 대상을 선택한다."""
        self.selected=self.menu.values[0]
        for option in self.menu.options:
            option.default=option.value==self.selected
        await interaction.response.edit_message(view=self)

    async def action(self,interaction):
        """관리자가 직접 설정하는 카탈로그 양식을 연다."""
        self.service.require(interaction)
        action=interaction.data['custom_id'].split(':')[-1]
        if action in ('add','edit','toggle'):
            await interaction.response.send_modal(AdminCatalogModal(self.service,None if action=='add' else self.selected,action=='toggle'))
        elif action=='back':
            await self.service.listing(interaction,edit=True)
        else:
            await self.service.catalog(interaction,max(0,self.offset+(-5 if action=='previous' else 5)),True)


class AdminCatalogModal(UIModal):
    """상품 카탈로그 정보와 필수 관리 사유 다섯 항목을 입력받는다."""

    def __init__(self,service,ident,toggle=False):
        """현재 표준 상품을 기본값으로 채우고 내부 ID는 입력받지 않는다."""
        super().__init__(service.cog,title='국가 상품 카탈로그 설정',require_citizen=False)
        self.service,self.ident,self.toggle=service,ident,toggle
        row=service.db.execute('SELECT * FROM goods_catalog WHERE id=?',(ident,)).fetchone() if ident else None
        self.active=not bool(row['is_active']) if row and toggle else bool(row['is_active']) if row else True
        self.key=f'admin-catalog:{uuid.uuid4()}'
        self.inputs={}
        for name,label,maximum,default in [('name','표준 상품 이름',100,row['name'] if row else ''),('category','상품 분류',60,row['category'] if row else ''),
                ('price','관리자 입고 단가 (양의 정수 Nex)',13,str(row['supply_price'] or '') if row else ''),('consumable','소비 가능 여부: 예 / 아니요',10,'예' if row and row['consumable'] else '아니요'),('reason','관리 사유',500,'')]:
            field=discord.ui.TextInput(label=label,max_length=maximum,default=default,style=discord.TextStyle.paragraph if name=='reason' else discord.TextStyle.short)
            self.inputs[name]=field
            self.add_item(field)

    async def on_submit(self,interaction):
        """현재 관리 권한과 양의 단가·참/거짓 값을 검사한다."""
        self.service.require(interaction)
        values={k:str(v).strip() for k,v in self.inputs.items()}
        truth={'예':True,'네':True,'true':True,'1':True,'아니요':False,'아니오':False,'false':False,'0':False}
        if values['consumable'].lower() not in truth:
            raise ValueError('소비 가능 여부는 예 또는 아니요로 입력해주세요.')
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.service.recheck(interaction)
        async with self.service.cog.lock:
            self.service.require(interaction)
            admin_catalog_update(self.service.db,interaction.user.id,self.ident,values['name'],values['category'],integer(values['price'],'입고 단가'),
                truth[values['consumable'].lower()],self.active,values['reason'],self.key,int(time.time()))
        await interaction.followup.send('카탈로그를 변경하고 관리자·사유를 기록했습니다.',ephemeral=True)

    async def on_error(self,interaction,error):
        """카탈로그 입력·권한 오류를 기존 경제 안내로 전달한다."""
        await self.service.cog.error(interaction,error)
