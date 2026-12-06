"""ID 입력 없이 이용하는 상점 신설·탐색·점주 화면이다."""

import time
import uuid

import discord

from util.embed import create_embed
from util.economy import active_account,nex,midnight
from util.shops import shop_row,require_shop,found_shop,close_shop,update_shop
from util.shop_location import current_location
from util.shop_common import integer,text_value
from util.shop_views import safe
from util.shop_ui import UIFrame,UIModal

STATES={'open':'영업 중','resting':'영업 종료','moving':'이전 중','suspended':'운영 정지'}


class ShopPortal:
    """상점 원장과 개인 화면·자동완성의 조회를 연결한다."""

    def __init__(self,cog,db):
        """기존 경제 잠금·설정을 사용하는 상점 Cog를 보관한다."""
        self.cog,self.db=cog,db

    def selected(self,value):
        """자동완성에서 선택한 내부 값을 해석하고 폐점 여부를 확인한다."""
        if str(value).isascii() and str(value).isdecimal():
            row=self.db.execute("SELECT id FROM shops WHERE id=? AND status='active'",(int(value),)).fetchone()
            if row:
                return shop_row(self.db.cursor(),row['id'])
        from util.shop_common import normalized_name
        row=self.db.execute("SELECT id FROM shops WHERE name_key=? AND status='active'",(normalized_name(str(value)),)).fetchone()
        if row:
            return shop_row(self.db.cursor(),row['id'])
        raise ValueError('자동완성 목록에서 상점 이름을 선택하거나 /상점 검색으로 찾아주세요.')

    async def autocomplete(self,interaction,current,owned=False):
        """현재 지역 상점을 우선하며 관리는 본인 상점만 최대 스물다섯 개 제시한다."""
        if interaction.guild_id!=self.cog.bot.target_guild.id or interaction.user.bot:
            return []
        user=self.db.execute('SELECT department FROM citizens WHERE user_id=? AND is_active=1',(interaction.user.id,)).fetchone()
        if user is None:
            return []
        query='%'+current[:80].replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
        rows=self.db.execute('''SELECT s.*,d.name region FROM shops s JOIN departments d ON d.id=s.department
            WHERE s.status='active' AND s.name LIKE ? ESCAPE '\\' AND (?=0 OR s.owner_id=?)
            ORDER BY (s.department=?) DESC,s.name_key,s.id LIMIT 25''',(query,int(owned),interaction.user.id,user[0])).fetchall()
        return [discord.app_commands.Choice(name=f"{r['name']} | {r['region']}"[:100],value=str(r['id'])) for r in rows]

    async def open_found(self,interaction):
        """명령 인자 없이 현재 시민·이동 상태를 확인하고 신설 모달을 연다."""
        self.cog.require(interaction)
        current_location(self.db.cursor(),interaction.user.id)
        await interaction.response.send_modal(FoundShopModal(self))

    def overview(self,shop_id,viewer,manage=False):
        """상점 기본 정보와 점주용 매출 지표를 짧은 임베드로 만든다."""
        shop=shop_row(self.db.cursor(),shop_id)
        if manage:
            require_shop(self.db.cursor(),shop_id,viewer,owner=True)
        region=self.db.execute('SELECT name FROM departments WHERE id=?',(shop['department'],)).fetchone()[0]
        embed=create_embed(f"{'⚙️ 상점 관리' if manage else '🏪'} — {safe(shop['name'],60)}",
            f"**{STATES.get(shop['business_state'],'상태 확인 필요')}** · 📍 {safe(region)}\n점주 <@{shop['owner_id']}>\n{safe(shop['description'] or '등록된 소개가 없습니다.',300)}",discord.Color(0xD4AF37))
        if manage:
            stamp=int(time.time())
            today=self.db.execute('SELECT COALESCE(SUM(total_price-tax),0),COALESCE(SUM(quantity),0) FROM purchases WHERE shop_id=? AND purchased_at>=?',(shop_id,midnight(stamp))).fetchone()
            total=self.db.execute('SELECT COALESCE(SUM(total_price-tax),0) FROM purchases WHERE shop_id=?',(shop_id,)).fetchone()[0]
            count=self.db.execute('SELECT COUNT(*) FROM products WHERE shop_id=? AND deleted_at IS NULL',(shop_id,)).fetchone()[0]
            for label,value in [('오늘 순매출',nex(today[0])),('누적 순매출',nex(total)),('등록 상품',f'{count}종'),('오늘 판매량',f'{today[1]:,}개')]:
                embed.add_field(name=label,value=value)
        if shop['image_url']:
            embed.set_image(url=shop['image_url'])
        embed.set_footer(text='Nexus | 점주 전용 대시보드' if manage else 'Nexus | 상점 방문')
        return embed

    async def manage(self,interaction,value,edit=False):
        """소유자만 비공개 관리 대시보드를 열 수 있게 한다."""
        self.cog.require(interaction)
        shop=self.selected(value)
        embed=self.overview(shop['id'],interaction.user.id,True)
        view=ManageShopView(self,interaction.user.id,shop['id'])
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def visit(self,interaction,value,edit=False,back_state=None):
        """상점 정보와 상품 목록을 직접 표시하는 방문 화면을 연다."""
        from util.shop_sales_views import SalesService
        shop=self.selected(value)
        await SalesService(self).visit(interaction,shop['id'],edit=edit,back_state=back_state)

    async def search(self,interaction,query='',offset=0,edit=False,region=None,state='all',order='name'):
        """지역·영업 상태·상품/상점 이름과 정렬을 같은 메시지에 반영한다."""
        self.cog.require(interaction)
        user=active_account(self.db.cursor(),interaction.user.id)
        region=user['department'] if region is None else region
        if state not in ('all',*STATES) or order not in ('name','recent','sales'):
            raise ValueError('검색 상태 또는 정렬을 다시 선택해주세요.')
        if type(region) is not int or not 0<=region<=10:
            raise ValueError('검색할 지역을 선택해주세요.')
        pattern='%'+query[:80].replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
        where=["s.status='active'", "(s.name LIKE ? ESCAPE '\\' OR EXISTS(SELECT 1 FROM products p WHERE p.shop_id=s.id AND p.deleted_at IS NULL AND p.name LIKE ? ESCAPE '\\'))"]
        args=[pattern,pattern]
        if region:
            where.append('s.department=?');args.append(region)
        if state!='all':
            where.append('s.business_state=?');args.append(state)
        predicate=' AND '.join(where)
        total=self.db.execute('SELECT COUNT(*) FROM shops s WHERE '+predicate,args).fetchone()[0]
        size=self.cog.policy['shop_policy']['shops_per_page']
        offset=max(0,min(offset,max(0,(total-1)//size)*size))
        order_sql={'name':'s.name_key,s.id','recent':'s.created_at DESC,s.id DESC','sales':'COALESCE((SELECT SUM(quantity) FROM purchases b WHERE b.shop_id=s.id),0) DESC,s.id DESC'}[order]
        rows=self.db.execute(f"""SELECT s.*,d.name region,(SELECT COUNT(*) FROM products p WHERE p.shop_id=s.id AND p.deleted_at IS NULL) products
            FROM shops s JOIN departments d ON d.id=s.department WHERE {predicate} ORDER BY {order_sql} LIMIT ? OFFSET ?""",(*args,size+1,offset)).fetchall()
        region_name='전체 지역' if not region else self.db.execute('SELECT name FROM departments WHERE id=?',(region,)).fetchone()[0]
        summary=f"📍 {safe(region_name)} · 검색 결과 {total}개 · {STATES.get(state,'모든 영업 상태')}"
        listing='\n\n'.join(f"**{safe(r['name'],60)}**\n📍 {safe(r['region'],60)} · {STATES.get(r['business_state'],'상태 확인')} · 상품 {r['products']}종" for r in rows[:size]) or '검색 결과가 없습니다.'
        embed=create_embed('🔎 상점 검색',(summary+'\n\n'+listing)[:3900])
        embed.set_footer(text=f'Nexus | {offset//size+1}/{max(1,(total+size-1)//size)}페이지')
        view=SearchShopView(self,interaction.user.id,rows[:size],query,offset,len(rows)>size,region,state,order)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)

    async def history(self,interaction,offset=0,edit=False):
        """시민 본인의 구매 당시 상품명·대금·시각을 조회한다."""
        self.cog.require(interaction)
        rows=self.db.execute('SELECT * FROM purchases WHERE buyer_id=? ORDER BY id DESC LIMIT 6 OFFSET ?',(interaction.user.id,offset)).fetchall()
        embed=create_embed('🧾 나의 상품 구매 내역','\n\n'.join(f"**{safe(r['product_name'] or '이전 상품',60)} {r['quantity']:,}개** · {nex(r['total_price'])}\n<t:{r['purchased_at']}:f>" for r in rows[:5]) or '구매 기록이 없습니다.')
        embed.set_footer(text=f'Nexus | 본인 전용 · {offset//5+1}페이지')
        view=HistoryShopView(self,interaction.user.id,offset,len(rows)>5)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)


class PortalView(UIFrame):
    """상점 포털의 현재 사용자·자격·만료 검사를 공유한다."""

    def __init__(self,portal,user_id,require_citizen=True):
        """포털을 개인 UI 수명 관리에 연결한다."""
        self.portal=portal
        super().__init__(portal.cog,user_id,require_citizen)


class FoundShopModal(UIModal):
    """상점 이름과 소개를 입력받는 인자 없는 신설 양식이다."""

    def __init__(self,portal):
        """공개 설정의 이름·소개 제한과 신설비를 양식에 표시한다."""
        super().__init__(portal.cog,title='상점 신설')
        self.portal=portal
        rules=portal.cog.policy['shop_policy']
        self.name=discord.ui.TextInput(label='상점 이름',min_length=rules['name_minimum'],max_length=rules['name_maximum'])
        self.description=discord.ui.TextInput(label='상점 소개',required=False,max_length=rules['description_maximum'],style=discord.TextStyle.paragraph,
            placeholder=f"현재 위치에 개설 · 비용 {nex(rules['registration_fee'])}")
        self.add_item(self.name)
        self.add_item(self.description)

    async def on_submit(self,interaction):
        """실제 시민 자격을 확인하고 돈을 옮기기 전 최종 확인을 표시한다."""
        cog,db=self.portal.cog,self.portal.db
        cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await cog.citizen(interaction.user.id)
        region=current_location(db.cursor(),interaction.user.id)
        name=str(self.name).strip()
        description=str(self.description).strip()
        fee=cog.policy['shop_policy']['registration_fee']
        region_name=db.execute('SELECT name FROM departments WHERE id=?',(region,)).fetchone()[0]
        embed=create_embed('🏪 상점 신설 확인',f"**{safe(name,60)}**\n{safe(description or '소개 없음',300)}\n\n📍 {safe(region_name)}\n개설 비용 **{nex(fee)}** → 국고\n개인 계좌에서 지불하며 폐점 시 개설비를 환불하지 않습니다.")
        await interaction.followup.send(embed=embed,view=FoundShopConfirm(self.portal,interaction.user.id,name,description,region,fee),ephemeral=True)

    async def on_error(self,interaction,error):
        """양식 오류를 안전한 비공개 안내로 전달한다."""
        await self.portal.cog.error(interaction,error)


class FoundShopConfirm(PortalView):
    """신설 견적과 동일한 위치·정책일 때 한 번만 상점을 생성한다."""

    def __init__(self,portal,user_id,name,description,region,fee):
        """확인 당시 개설 조건과 고유 요청 키를 보관한다."""
        super().__init__(portal,user_id)
        self.name,self.description,self.region,self.fee=name,description,region,fee
        self.key=f'shop-found:{uuid.uuid4()}'
        button=discord.ui.Button(label='상점 신설 확정',style=discord.ButtonStyle.success)
        button.callback=self.confirm
        self.add_item(button)

    async def confirm(self,interaction):
        """확인 시 자격·이동·현재 위치·비용·잔액·한도를 재검사한다."""
        cog,db=self.portal.cog,self.portal.db
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with cog.lock:
            await cog.citizen(interaction.user.id)
            if current_location(db.cursor(),interaction.user.id)!=self.region or cog.policy['shop_policy']['registration_fee']!=self.fee:
                raise ValueError('위치 또는 신설 비용이 변경되었습니다. 다시 신청해주세요.')
            result=found_shop(db,interaction.user.id,self.name,None,self.key,int(time.time()),cog.policy,description=self.description)
        await interaction.followup.send(embed=self.portal.overview(result['shop_id'],interaction.user.id,True),view=ManageShopView(self.portal,interaction.user.id,result['shop_id']),ephemeral=True)


class ManageShopView(PortalView):
    """점주가 ID 입력 없이 관리 분야를 고르는 개인 대시보드다."""

    def __init__(self,portal,user_id,shop_id):
        """확정 단계의 관리 버튼을 연결하고 다음 단계는 준비 상태로 구분한다."""
        super().__init__(portal,user_id)
        self.shop_id=shop_id
        shop=shop_row(portal.db.cursor(),shop_id)
        for index,(action,label,disabled) in enumerate([('register','상품 등록',False),('products','상품 관리',False),('stock','재고 관리',False),
                ('sales','판매 내역',False),('graph','매출 통계·그래프',False),('settings','상점 설정',False),
                ('business','영업 종료' if shop['business_state']=='open' else '영업 시작',shop['business_state'] in ('suspended','moving')),('refresh','새로고침',False),('close','상점 폐점',False)]):
            button=discord.ui.Button(label=label,custom_id=action,row=index//3,disabled=disabled)
            button.callback=self.action
            self.add_item(button)

    async def action(self,interaction):
        """매 클릭마다 현재 소유권을 확인하고 필요한 화면을 연다."""
        require_shop(self.portal.db.cursor(),self.shop_id,interaction.user.id,owner=True)
        action=interaction.data['custom_id'].split(':')[-1]
        if action in ('products','stock','register'):
            from util.shop_product_views import ProductService
            service=ProductService(self.portal)
            if action=='register':
                await service.catalog(interaction,self.shop_id,edit=True)
            else:
                await service.listing(interaction,self.shop_id,edit=True)
        elif action=='refresh':
            await self.portal.manage(interaction,str(self.shop_id),True)
        elif action=='close':
            await interaction.response.send_modal(CloseShopModal(self.portal,self.shop_id))
        elif action=='settings':
            from util.shop_operation_views import OperationService
            await OperationService(self.portal).settings(interaction,self.shop_id,True)
        elif action in ('graph','sales'):
            from util.shop_stats_views import StatisticsService
            service=StatisticsService(self.portal)
            if action=='graph':
                await service.show(interaction,self.shop_id,edit=True)
            else:
                await service.transactions(interaction,self.shop_id,edit=True)
        elif action=='business':
            from util.shop_operation_views import OperationService,OwnerOperationConfirm
            shop=shop_row(self.portal.db.cursor(),self.shop_id)
            state='resting' if shop['business_state']=='open' else 'open'
            await interaction.response.send_message(embed=create_embed('영업 상태 변경 확인',f'상점을 {STATES[state]} 상태로 변경합니다.'),
                view=OwnerOperationConfirm(OperationService(self.portal),interaction.user.id,self.shop_id,'business',dict(state=state)),ephemeral=True)


class SettingsShopModal(UIModal):
    """상점 이름과 소개만 모달에서 편집한다."""

    def __init__(self,portal,shop_id):
        """현재 상점의 기존 값을 양식에 채운다."""
        super().__init__(portal.cog,title='상점 설정')
        self.portal,self.shop_id=portal,shop_id
        shop=shop_row(portal.db.cursor(),shop_id)
        rules=portal.cog.policy['shop_policy']
        self.name=discord.ui.TextInput(label='상점 이름',default=shop['name'],min_length=rules['name_minimum'],max_length=max(len(shop['name']),rules['name_maximum']))
        self.description=discord.ui.TextInput(label='상점 소개',default=shop['description'],max_length=max(len(shop['description']),rules['description_maximum']),required=False,style=discord.TextStyle.paragraph)
        self.add_item(self.name)
        self.add_item(self.description)

    async def on_submit(self,interaction):
        """현재 시민권·소유권과 새 이름 제한을 재검사한다."""
        cog=self.portal.cog
        cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with cog.lock:
            await cog.citizen(interaction.user.id)
            name=text_value(str(self.name),'상점 이름',cog.policy['shop_policy']['name_maximum'])
            if len(name)<cog.policy['shop_policy']['name_minimum']:
                raise ValueError('상점 이름이 너무 짧습니다.')
            description=text_value(str(self.description),'상점 소개',cog.policy['shop_policy']['description_maximum'],empty=True)
            update_shop(self.portal.db,self.shop_id,interaction.user.id,name,description,int(time.time()))
        await interaction.followup.send(embed=self.portal.overview(self.shop_id,interaction.user.id,True),view=ManageShopView(self.portal,interaction.user.id,self.shop_id),ephemeral=True)

    async def on_error(self,interaction,error):
        """설정 오류를 기존 안내에 전달한다."""
        await self.portal.cog.error(interaction,error)


class CloseShopModal(UIModal):
    """이름을 직접 확인한 점주만 폐점하도록 한다."""

    def __init__(self,portal,shop_id):
        """확인 대상 상점명을 입력 안내에 표시한다."""
        super().__init__(portal.cog,title='상점 폐점 확인')
        self.portal,self.shop_id=portal,shop_id
        self.name=discord.ui.TextInput(label='폐점할 상점 이름을 정확히 입력',placeholder=shop_row(portal.db.cursor(),shop_id)['name'],max_length=100)
        self.add_item(self.name)

    async def on_submit(self,interaction):
        """현재 이름·시민권·소유권을 확인하고 남은 상품을 반환한다."""
        cog,db=self.portal.cog,self.portal.db
        cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with cog.lock:
            await cog.citizen(interaction.user.id)
            shop=require_shop(db.cursor(),self.shop_id,interaction.user.id,owner=True)
            if str(self.name).strip()!=shop['name']:
                raise ValueError('상점 이름이 일치하지 않습니다. 폐점하지 않았습니다.')
            close_shop(db,self.shop_id,interaction.user.id,int(time.time()),cog.policy)
        await interaction.followup.send('상점을 폐점했습니다. 남은 상품은 해당 지역 보관함에 반환했고 개설비는 환불하지 않았습니다.',ephemeral=True)

    async def on_error(self,interaction,error):
        """폐점 조건이 맞지 않으면 기존 원장을 유지하고 안내한다."""
        await self.portal.cog.error(interaction,error)


class SearchShopView(PortalView):
    """상점·지역·영업 상태·정렬 선택을 기존 메시지에서 갱신한다."""

    def __init__(self,portal,user_id,rows,query,offset,more,region,state,order):
        """검색 상태와 실제 선택 가능한 상점·지역 이름을 보관한다."""
        super().__init__(portal,user_id)
        self.query,self.offset,self.region,self.state,self.order=query,offset,region,state,order
        self.menu=discord.ui.Select(placeholder='방문할 상점 선택',options=[discord.SelectOption(label=f"{r['name']} | {r['region']}"[:100],value=str(r['id'])) for r in rows] or [discord.SelectOption(label='검색 결과 없음',value='none')],disabled=not rows,row=0)
        self.menu.callback=self.select
        self.add_item(self.menu)
        regions=portal.db.execute('SELECT id,name FROM departments ORDER BY id').fetchall()
        self.region_menu=discord.ui.Select(placeholder='지역 선택',options=[discord.SelectOption(label='전체 지역',value='0',default=region==0)]+[discord.SelectOption(label=r['name'][:100],value=str(r['id']),default=r['id']==region) for r in regions],row=1)
        self.region_menu.callback=self.filter
        self.add_item(self.region_menu)
        self.state_menu=discord.ui.Select(placeholder='영업 상태',options=[discord.SelectOption(label=label,value=value,default=value==state) for value,label in [('all','모든 영업 상태'),*STATES.items()]],row=2)
        self.state_menu.callback=self.filter
        self.add_item(self.state_menu)
        self.order_menu=discord.ui.Select(placeholder='정렬',options=[discord.SelectOption(label=label,value=value,default=value==order) for value,label in [('name','이름순'),('recent','최근 개설순'),('sales','판매량순')]],row=3)
        self.order_menu.callback=self.filter
        self.add_item(self.order_menu)
        for action,label,disabled in [('previous','이전',offset==0),('next','다음',not more),('query','검색',False),('refresh','새로고침',False)]:
            button=discord.ui.Button(label=label,custom_id=action,row=4,disabled=disabled)
            button.callback=self.action
            self.add_item(button)

    def state_values(self):
        """방문 후 복귀 시 동일한 검색 조건을 복원한다."""
        return dict(query=self.query,offset=self.offset,region=self.region,state=self.state,order=self.order)

    async def select(self,interaction):
        """선택 상점으로 이동하면서 검색 조건을 함께 보관한다."""
        await self.portal.visit(interaction,self.menu.values[0],True,self.state_values())

    async def filter(self,interaction):
        """선택한 필터만 변경하고 첫 페이지부터 다시 조회한다."""
        custom=interaction.data.get('custom_id')
        if custom==self.region_menu.custom_id:
            self.region=int(self.region_menu.values[0])
        elif custom==self.state_menu.custom_id:
            self.state=self.state_menu.values[0]
        else:
            self.order=self.order_menu.values[0]
        values=self.state_values();values['offset']=0
        await self.portal.search(interaction,edit=True,**values)

    async def action(self,interaction):
        """페이지 이동·검색 양식·새로고침에도 공개 메시지를 만들지 않는다."""
        action=interaction.data['custom_id'].split(':')[-1]
        if action=='query':
            await interaction.response.send_modal(SearchQueryModal(self))
            return
        size=self.portal.cog.policy['shop_policy']['shops_per_page']
        values=self.state_values()
        values['offset']=max(0,self.offset+(-size if action=='previous' else size if action=='next' else 0))
        await self.portal.search(interaction,edit=True,**values)


class SearchQueryModal(UIModal):
    """현재 필터를 유지하며 이름 검색어를 바꾼다."""

    def __init__(self,parent):
        """현재 검색어를 기본값으로 입력 양식을 만든다."""
        super().__init__(parent.portal.cog,title='상점·상품 검색')
        self.parent=parent
        self.query=discord.ui.TextInput(label='상점 또는 판매 상품 이름',required=False,max_length=80,default=parent.query)
        self.add_item(self.query)

    async def on_submit(self,interaction):
        """새 검색어를 같은 탐색 메시지에 반영한다."""
        values=self.parent.state_values()
        values.update(query=str(self.query).strip(),offset=0)
        await self.parent.portal.search(interaction,edit=True,**values)

    async def on_error(self,interaction,error):
        """검색 양식 오류를 기존 안내로 전달한다."""
        await self.parent.portal.cog.error(interaction,error)


class HistoryShopView(PortalView):
    """개인 구매 내역의 이전·다음 페이지를 연결한다."""

    def __init__(self,portal,user_id,offset,more):
        """같은 사용자의 내역 페이지 위치를 보관한다."""
        super().__init__(portal,user_id)
        self.offset=offset
        for action,label,disabled in [('previous','이전',offset==0),('next','다음',not more)]:
            button=discord.ui.Button(label=label,custom_id=action,disabled=disabled)
            button.callback=self.action
            self.add_item(button)

    async def action(self,interaction):
        """본인 구매 내역만 같은 메시지에서 갱신한다."""
        offset=max(0,self.offset+(-5 if interaction.data['custom_id'].split(':')[-1]=='previous' else 5))
        await self.portal.history(interaction,offset,True)
