"""국영 역할 상품의 개인 구매 화면과 재시작 가능한 역할 지급 작업을 연결한다."""

import asyncio
import json
import time
import uuid

import discord

from util.embed import create_embed
from util.economy import nex
from util.moderation import transaction
from util.state_shops import products,REGIONS
from util.state_shop_orders import (buyer_account,product_snapshot,create_quote,order_row,charge_order,
    claim_delivery,delivery_result,refund_order)


def safe(text):
    """상품 이름을 서식이나 멘션을 실행하지 않는 표시 텍스트로 바꾼다."""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(text)))


class RoleProductList(discord.ui.View):
    """분류 목록 아래에서 설정 완료 상품을 본인만 선택하는 개인 화면이다."""

    def __init__(self,service,user,region,category,config,stamp):
        """미설정 상품은 구매 선택지에서 제외한다."""
        super().__init__(timeout=300)
        self.service,self.user,self.region,self.category=service,user,region,category
        options=[discord.SelectOption(label=item['name'][:100],value=item['id'],description=f"{nex(item['price'])} · 역할 상품")
            for item in products(config,region,category,stamp) if item.get('role_id') and item.get('price') is not None]
        menu=discord.ui.Select(placeholder='구매할 역할 상품을 선택하세요' if options else '판매 설정이 완료된 상품이 없습니다',
            custom_id=f'nexus:state-products:{user}:{region}:{category}:{uuid.uuid4().hex[:8]}',
            options=options or [discord.SelectOption(label='상품 설정 대기',value='none')],disabled=not options)
        menu.callback=self.selected
        self.menu_id=menu.custom_id
        service.cog.product_views[self.menu_id]=self
        self.add_item(menu)

    async def on_timeout(self):
        """개인 목록의 메모리 등록을 정리하고 이후 클릭은 최신 설정으로 복구하게 한다."""
        self.service.cog.product_views.pop(self.menu_id,None)

    async def interaction_check(self,interaction):
        """다른 사용자가 개인 구매 화면을 사용할 수 없도록 한다."""
        if interaction.user.id!=self.user:
            await interaction.response.send_message('본인의 상품 목록에서 선택해주세요.',ephemeral=True)
            return False
        return True

    async def selected(self,interaction):
        """현재 상품의 가격과 역할을 다시 읽고 결제 전 확인 화면을 연다."""
        if interaction.user.id!=self.user:
            raise ValueError('본인의 상품 목록에서 선택해주세요.')
        await self.service.show_quote(interaction,self.region,self.category,interaction.data['values'][0])

    async def on_error(self,interaction,error,item):
        """선택 오류를 기존 경제 오류 안내로 전달한다."""
        await self.service.error(interaction,error)


class RolePurchaseView(discord.ui.View):
    """주문 ID를 DB와 연결하여 재시작 뒤에도 한 번만 결제하는 확인 버튼이다."""

    def __init__(self,service,ident,user):
        """고유 주문 ID와 구매자 검사를 영구 버튼에 연결한다."""
        super().__init__(timeout=None)
        self.service,self.ident,self.user=service,ident,user
        button=discord.ui.Button(label='구매 확정',style=discord.ButtonStyle.success,custom_id=f'nexus:state-purchase:{ident}')
        button.callback=self.confirm
        self.add_item(button)

    async def interaction_check(self,interaction):
        """다른 사용자의 주문을 대신 결제하지 못하게 한다."""
        if interaction.user.id!=self.user:
            await interaction.response.send_message('본인의 구매 확인 버튼을 이용해주세요.',ephemeral=True)
            return False
        return True

    async def confirm(self,interaction):
        """권한·가격·기간·잔액을 재검사한 뒤 결과를 원래 확인 화면에 표시한다."""
        await self.service.confirm(interaction,self.ident)

    async def on_error(self,interaction,error,item):
        """이미 응답한 경우에도 기존 경제 안내로 오류를 전달한다."""
        await self.service.error(interaction,error)


class RolePurchaseService:
    """Nex 원장과 Discord 역할 사이의 지급 대기·재시도·환불을 관리한다."""

    def __init__(self,cog,db):
        """한 봇의 경제 잠금과 보존형 주문 원장을 공유한다."""
        self.cog,self.db=cog,db
        self.lock=cog.bot.get_cog('Economy').lock

    async def error(self,interaction,error):
        """알려진 오류는 비공개로 안내하는 기존 처리기를 재사용한다."""
        await self.cog.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    def require_channel(self,interaction,region):
        """지정 서버와 현재 설정된 지역 상점에서만 구매를 허용한다."""
        if interaction.guild_id!=self.cog.bot.target_guild.id or interaction.user.bot or interaction.channel_id!=self.cog.channels.get(region):
            raise ValueError('지정된 지역 상점 채널에서 이용해주세요.')

    def guild(self):
        """현재 연결된 단일 서버를 반환한다."""
        guild=self.cog.bot.get_guild(self.cog.bot.target_guild.id)
        if guild is None:
            raise ValueError('서버 연결을 확인할 수 없습니다. 잠시 후 다시 시도해주세요.')
        return guild

    def require_citizen(self,member):
        """현재 실제 시민 역할이 있는 사람만 새 역할 상품을 구매하게 한다."""
        citizen=getattr(self.cog.bot,'citizen_role_id',None)
        if member.bot or not citizen or citizen not in {role.id for role in member.roles}:
            raise ValueError('현재 시민권을 가진 시민만 구매할 수 있습니다.')

    def sale_role(self,guild,role_id):
        """관리·제재·지역 역할이나 봇이 변경할 수 없는 역할의 판매를 차단한다."""
        role=guild.get_role(role_id)
        protected={row[0] for row in self.db.execute('SELECT role_id FROM departments WHERE role_id IS NOT NULL')}
        protected.update(getattr(self.cog.bot,key,None) for key in ('citizen_role_id','prison_role_id','travel_role_id'))
        for key,value in self.cog.bot.public_config.items():
            if key.endswith(('ROLE_ID','ROLE_IDS')):
                for ident in value if isinstance(value,list) else [value]:
                    if str(ident).isascii() and str(ident).isdecimal():
                        protected.add(int(ident))
        dangerous=('administrator','manage_roles','manage_guild','manage_channels','manage_messages','manage_webhooks','ban_members','kick_members','moderate_members','mention_everyone')
        if role is None or role.id in protected or role.is_default() or role.managed or any(getattr(role.permissions,name,False) for name in dangerous):
            raise ValueError('해당 역할은 삭제되었거나 판매할 수 없는 관리·시스템 역할입니다.')
        if guild.me is None or not guild.me.guild_permissions.manage_roles or role>=guild.me.top_role:
            raise ValueError('봇의 역할 관리 권한과 판매 역할의 순서를 확인해주세요.')
        return role

    def register_view(self,row):
        """재시작과 새 견적에서 같은 주문의 확인 버튼을 한 번만 등록한다."""
        if row['id'] not in self.cog.purchase_views:
            view=RolePurchaseView(self,row['id'],row['user_id'])
            self.cog.purchase_views[row['id']]=view
            self.cog.bot.add_view(view)
        return self.cog.purchase_views[row['id']]

    def quote_embed(self,row,balance):
        """결제 금액 소각과 지급 역할을 결제 전에 명확히 표시한다."""
        item=json.loads(row['snapshot'])
        embed=create_embed('🛒 역할 상품 구매 확인',f"**{safe(item['name'])}** · {REGIONS[item['region']-1]}",discord.Color(0xD4AF37))
        for name,value in [('지급 역할',f"<@&{row['role_id']}>"),('최종 결제 금액',f"**{nex(row['price'])}**"),('구매 전 잔액',nex(balance)),('구매 후 잔액',nex(balance-row['price']))]:
            embed.add_field(name=name,value=value,inline=False)
        if item.get('discount_percent'):
            embed.add_field(name='공휴일 할인', value=f"당일 변동 가격 {nex(item['market_price'])} · 최고 할인율 {item['discount_percent']}%\n할인 후 소수 금액은 정수 Nex로 올림합니다.", inline=False)
        if item['period_end']:
            embed.add_field(name='한정 상품 판매 종료',value=f"<t:{item['period_end']}:F>\n구매한 역할은 교체 이후에도 유지됩니다.",inline=False)
        embed.set_footer(text='Nexus | 수수료 없음 · 5분 내 구매 확인')
        return embed

    async def show_quote(self,interaction,region,category,product):
        """실제 시민·역할·잔액을 확인하고 아직 차감하지 않은 견적을 생성한다."""
        self.require_channel(interaction,region)
        await interaction.response.defer(ephemeral=True,thinking=True)
        stamp=int(time.time())
        item=product_snapshot(self.cog.load_catalog(),region,category,product,stamp)
        member=await self.guild().fetch_member(interaction.user.id)
        self.require_citizen(member)
        role=self.sale_role(member.guild,item['role_id'])
        if role in member.roles:
            raise ValueError('이미 보유한 역할은 다시 구매할 수 없습니다.')
        async with self.lock:
            account=buyer_account(self.db,member.id,region,stamp)
            if account['balance']<item['price']:
                raise ValueError('역할 상품을 구매할 Nex가 부족합니다.')
            row=create_quote(self.db,member.id,item,stamp)
        await interaction.followup.send(embed=self.quote_embed(row,account['balance']),view=self.register_view(row),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def confirm(self,interaction,ident):
        """현재 조건으로 한 번만 결제하고 지급 결과 또는 복구 대기를 표시한다."""
        row=order_row(self.db,ident,interaction.user.id)
        if row['status']=='expired':
            raise ValueError('구매 확인 시간이 만료되었습니다. 상품을 다시 선택해주세요.')
        item=json.loads(row['snapshot'])
        self.require_channel(interaction,item['region'])
        await interaction.response.defer()
        if row['status']=='quoted':
            member=await self.guild().fetch_member(interaction.user.id)
            self.require_citizen(member)
            async with self.lock:
                stamp=int(time.time())
                current=product_snapshot(self.cog.load_catalog(),item['region'],item['category'],item['product_id'],stamp)
                role=self.sale_role(member.guild,current['role_id'])
                if role in member.roles:
                    raise ValueError('이미 보유한 역할은 다시 결제하지 않습니다.')
                row=charge_order(self.db,ident,interaction.user.id,current,stamp)
        await self.deliver(ident)
        row=order_row(self.db,ident,interaction.user.id)
        await interaction.edit_original_response(embed=self.receipt_embed(row),view=None,allowed_mentions=discord.AllowedMentions.none())

    def receipt_embed(self,row):
        """실제 지급·환불 상태를 성공으로 오인하지 않게 구분한다."""
        states={'delivered':('✅ 구매 완료','결제와 역할 지급이 완료되었습니다.'),
            'pending':('⏳ 역할 지급 확인 중','결제는 기록되었습니다. 역할 지급을 자동 재시도하므로 다시 결제하지 마세요.'),
            'refund_pending':('↩️ 환불 처리 대기','역할을 지급할 수 없어 전액 환불을 재시도하고 있습니다.'),
            'refunded':('↩️ 전액 환불 완료','역할을 지급하지 못해 결제 금액을 모두 돌려드렸습니다.')}
        title,description=states.get(row['status'],('구매 요청 안내','상품 목록에서 새 구매 요청을 확인해주세요.'))
        embed=create_embed(title,description,discord.Color(0x57F287 if row['status']=='delivered' else 0xE67E22))
        embed.add_field(name='상품',value=safe(json.loads(row['snapshot'])['name']))
        embed.add_field(name='금액',value=nex(row['price']))
        embed.set_footer(text=f"Nexus | 주문번호 {row['id'][:12]}")
        return embed

    async def deliver(self,ident):
        """보관된 결제 스냅샷으로 지급을 확인하고 불확실한 HTTP 결과는 다시 조회한다."""
        stamp=int(time.time())
        row=order_row(self.db,ident)
        if row['status']=='refund_pending':
            await self.refund(ident)
            return
        token=claim_delivery(self.db,ident,stamp)
        if token is None:
            return
        try:
            guild=self.guild()
            try:
                member=await asyncio.wait_for(guild.fetch_member(row['user_id']),20)
            except discord.NotFound:
                delivery_result(self.db,ident,token,'refund_pending',int(time.time()),'서버를 떠나 역할 지급 불가')
                await self.refund(ident)
                return
            if row['role_id'] in {role.id for role in member.roles}:
                delivery_result(self.db,ident,token,'delivered',int(time.time()))
                return
            try:
                self.require_citizen(member)
                buyer_account(self.db,member.id,json.loads(row['snapshot'])['region'],int(time.time()))
                role=self.sale_role(guild,row['role_id'])
            except ValueError as error:
                delivery_result(self.db,ident,token,'refund_pending',int(time.time()),str(error))
                await self.refund(ident)
                return
            try:
                await asyncio.wait_for(member.add_roles(role,reason=f'Nexus 국영 상점 구매 {ident[:12]}',atomic=True),20)
            except (discord.Forbidden,discord.NotFound):
                fresh=await asyncio.wait_for(guild.fetch_member(row['user_id']),20)
                if row['role_id'] in {role.id for role in fresh.roles}:
                    delivery_result(self.db,ident,token,'delivered',int(time.time()))
                else:
                    delivery_result(self.db,ident,token,'refund_pending',int(time.time()),'역할 지급 권한 또는 대상 확인 실패')
                    await self.refund(ident)
                return
            delivery_result(self.db,ident,token,'delivered',int(time.time()))
        except Exception as error:
            delivery_result(self.db,ident,token,'pending',int(time.time()),type(error).__name__)

    async def refund(self,ident):
        """환불도 기존 경제 잠금과 트랜잭션으로 실행하고 자금 부족은 기록하여 재시도한다."""
        try:
            async with self.lock:
                refund_order(self.db,ident,int(time.time()))
        except Exception as error:
            with transaction(self.db) as cursor:
                cursor.execute("UPDATE state_shop_orders SET error=?,next_attempt=? WHERE id=? AND status='refund_pending'",(type(error).__name__,int(time.time())+30,ident))

    async def recover(self):
        """재시작 뒤 미완료 지급·환불을 처리하고 만료된 미결제 견적은 닫는다."""
        now=int(time.time())
        with transaction(self.db) as cursor:
            cursor.execute("UPDATE state_shop_orders SET status='expired' WHERE status='quoted' AND expires_at<=?",(now,))
        rows=self.db.execute("SELECT id FROM state_shop_orders WHERE status IN ('pending','refund_pending') AND next_attempt<=? AND lease_until<=? ORDER BY created_at,id LIMIT 20",(now,now)).fetchall()
        for row in rows:
            await self.deliver(row['id'])
        for ident,view in list(self.cog.purchase_views.items()):
            row=order_row(self.db,ident)
            if row['status'] in ('delivered','refunded','expired'):
                view.stop()
                self.cog.purchase_views.pop(ident,None)
