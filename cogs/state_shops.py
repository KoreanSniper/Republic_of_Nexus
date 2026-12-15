"""열 지역의 국영 역할 상점 패널과 월별 상품 분류 조회를 제공한다."""

import hashlib
import json
import logging
import time
from util.config_values import read_config
from pathlib import Path

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.embed import create_embed
from util.civic_runtime import ensure_panel
from util.economy import nex
from util.state_shops import REGIONS,validate_catalog,products,period_key,next_rotation,migrate_state_shops,activate_month
from util.state_shop_orders import migrate_orders
from util.state_shop_prices import migrate_prices,priced_catalog

ROOT=Path(__file__).resolve().parents[1]
LOGGER=logging.getLogger(__name__)


def safe(text):
    """설정된 상품 이름과 설명을 멘션 없는 일반 텍스트로 표시한다."""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(text)))


class RegionShopView(discord.ui.View):
    """기존 메시지를 재시작 후에도 연결하는 지역별 공용 분류 메뉴다."""

    def __init__(self,cog,region):
        """고정 상품과 해당 지역 한정 상품 두 선택지만 연결한다."""
        super().__init__(timeout=None)
        self.cog,self.region=cog,region
        menu=discord.ui.Select(custom_id=f'nexus:state-shop:{region}:category',placeholder='보고 싶은 상품 분류를 선택하세요',options=[
            discord.SelectOption(label='고정상품 · 공통 역할 9개',value='fixed',emoji='📦',description='모든 지역 상점에서 공통으로 취급하는 역할 상품'),
            discord.SelectOption(label='지역한정상품 · 전용 역할 4개',value='limited',emoji='✨',description='이 지역에서만 취급하는 이번 기간 한정 상품'),
            discord.SelectOption(label='공휴일 한정상품',value='holiday',emoji='🎉',description='오늘의 공휴일 전용 역할 상품'),
            discord.SelectOption(label='가상 수집품',value='virtual',emoji='🎁',description='인벤토리에 보관하는 칭호·배지·아이템·꾸미기 상품')])
        menu.callback=self.selected
        self.add_item(menu)

    async def selected(self,interaction):
        """공용 패널은 바꾸지 않고 선택한 사용자에게 현재 월 상품 목록을 보여준다."""
        if interaction.guild_id!=self.cog.bot.target_guild.id or interaction.user.bot:
            raise ValueError('지정 서버에서 이용해주세요.')
        if interaction.channel_id!=self.cog.channels.get(self.region):
            raise ValueError('현재 설정된 지역 상점 채널에서 이용해주세요.')
        values=interaction.data.get('values') or ['']
        category=values[0]
        await interaction.response.defer(ephemeral=True,thinking=True)
        if category=='virtual':
            from util.virtual_shop_views import VirtualShopView
            view=VirtualShopView(self.cog,interaction.user.id,self.region)
            await interaction.followup.send(embed=view.render(),view=view,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
            tutorial=self.cog.bot.get_cog('Tutorial')
            if tutorial:tutorial.service.mark(interaction.user.id,'shop_seen')
            return
        config=self.cog.load_catalog()
        stamp=int(time.time())
        activate_month(db,stamp,config)
        from util.state_shop_purchase import RoleProductList
        await interaction.followup.send(embed=self.cog.list_embed(self.region,category,stamp,config),ephemeral=True,
            view=RoleProductList(self.cog.purchases(),interaction.user.id,self.region,category,config,stamp),allowed_mentions=discord.AllowedMentions.none())
        tutorial=self.cog.bot.get_cog('Tutorial')
        if tutorial:tutorial.service.mark(interaction.user.id,'shop_seen')

    async def on_error(self,interaction,error,item):
        """잘못된 설정과 조회 오류를 기존 비공개 경제 오류 안내로 전달한다."""
        await self.cog.bot.get_cog('Economy').cog_app_command_error(interaction,error)


class StateShops(commands.Cog):
    """공용 채널마다 한 개의 패널을 유지하고 한국 시간 월 교체를 복구한다."""

    def __init__(self,bot):
        """새 국영 상점 설정만 보관하고 기존 시민 상점 작업자를 실행하지 않는다."""
        self.bot=bot
        self.channels,self.views,self.signatures={},{},{}
        self.purchase_views={}
        self.product_views={}
        self.purchase_service=None
        path=Path(bot.public_config.get('STATE_SHOP_CONFIG_PATH') or 'config/state_shops.json')
        self.path=path if path.is_absolute() else ROOT/path

    def load_catalog(self):
        """기본 상품 설정을 읽고 누락된 가격 정산 후 당일 조회·결제 가격을 반환한다."""
        config=validate_catalog(read_config(self.path))
        return priced_catalog(db,config,int(time.time()))

    async def cog_load(self):
        """열 지역 채널을 검증하고 각 패널의 영구 Select를 등록한다."""
        migrate_prices(db)
        self.load_catalog()
        migrate_state_shops(db)
        migrate_orders(db)
        for region in range(1,11):
            raw=str(self.bot.public_config.get(f'STATE_SHOP_CHANNEL_{region}_ID') or '').strip()
            if raw:
                if not raw.isascii() or not raw.isdecimal() or not 0<int(raw)<2**63:
                    raise ValueError(f'STATE_SHOP_CHANNEL_{region}_ID에 채널 ID를 입력해주세요.')
                if int(raw) in self.channels.values():
                    raise ValueError('하나의 상점 채널을 여러 지역에 중복 설정할 수 없습니다.')
                self.channels[region]=int(raw)
            view=RegionShopView(self,region)
            self.views[region]=view
            self.bot.add_view(view)
        now=int(time.time())
        for row in db.execute("SELECT * FROM state_shop_orders WHERE status IN ('pending','refund_pending') OR (status='quoted' AND expires_at>?)",(now,)).fetchall():
            self.purchases().register_view(dict(row))

    def purchases(self):
        """국영 상점 원장과 연결된 하나의 구매·지급 처리기를 재사용한다."""
        if self.purchase_service is None:
            from util.state_shop_purchase import RolePurchaseService
            self.purchase_service=RolePurchaseService(self,db)
        return self.purchase_service

    def cog_unload(self):
        """기존 상품 자료와 메시지를 남기고 새 갱신 작업과 View만 종료한다."""
        self.worker.cancel()
        for view in (*self.views.values(),*self.purchase_views.values(),*self.product_views.values()):
            view.stop()

    def panel_embed(self,region,stamp):
        """한 지역의 공용 입구와 월별 교체 시각을 표시한다."""
        config=self.load_catalog()
        embed=create_embed(f'🏛️ {REGIONS[region-1]} 국영지역상점',
            '상품 분류를 선택하세요.\n목록은 **본인에게만** 표시됩니다.',discord.Color(0xD4AF37))
        embed.add_field(name='📦 고정상품',value='모든 지역 공통 역할 상품 **9개**',inline=False)
        embed.add_field(name='✨ 지역한정상품',value=f"{safe(REGIONS[region-1])} 독점 역할 상품 **4개**\n{period_key(config,stamp)}부터 {config.get('limited_rotation_months',3)}개월",inline=False)
        embed.add_field(name='🎁 가상 수집품',value='칭호·배지·아이템·프로필 꾸미기 상품 · 구매 후 인벤토리 보관',inline=False)
        embed.add_field(name='🗓️ 다음 한정 상품 교체',value=f'<t:{next_rotation(config,stamp)}:F>',inline=False)
        embed.set_footer(text=f"Nexus | 국영 상점 · {config.get('limited_rotation_months',3)}개월마다 1일 00:00 KST")
        return embed

    def list_embed(self,region,category,stamp,config=None):
        """공통 아홉 개 또는 현재 지역의 이번 달 네 개만 목록으로 표시한다."""
        config=config or self.load_catalog()
        items=products(config,region,category,stamp)
        limited=category=='limited'
        label='🎉 공휴일 한정상품' if category=='holiday' else '✨ 지역한정상품' if limited else '📦 고정상품'
        period=period_key(config,stamp)
        note=f'{period} 시작 · {safe(REGIONS[region-1])} 지역 독점' if limited else '모든 지역 상점 공통 상품'
        embed=create_embed(f'{label} | {REGIONS[region-1]}',note,discord.Color(0x9B59B6 if limited else 0x3498DB))
        if limited and period not in config['monthly_products']:
            embed.description+='\n이번 기간 상품 등록을 기다리고 있습니다. 이전 기간 상품을 계속 판매하지 않습니다.'
        if config.get('_holiday_names'):
            embed.description+='\n공휴일: '+', '.join(config['_holiday_names'])+' · 당일 가격에 최고 할인율 적용'
        if category=='holiday' and not items:
            embed.description+='\n오늘 판매 중인 공휴일 한정 역할 상품이 없습니다.'
        for index,item in enumerate(items,1):
            ready=bool(item.get('role_id')) and item.get('price') is not None
            value=(f"역할: <@&{item['role_id']}>\n가격: **{nex(item['price'])}**" if ready else '역할·가격 설정 대기')
            if ready and item.get('discount_percent'):
                value+=f"\n당일 변동가 {nex(item['market_price'])} → {item['discount_percent']}% 할인"
            if item.get('description'):
                value+='\n'+safe(item['description'])
            embed.add_field(name=f'{index}. {safe(item["name"])}',value=value,inline=False)
        embed.set_footer(text=f'Nexus | 총 {len(items)}개 · 역할 상품 목록 안내')
        return embed

    async def refresh_panels(self,stamp):
        """판매 월·설정이 바뀐 지역 패널만 기존 메시지에 갱신한다."""
        config=self.load_catalog()
        activate_month(db,stamp,config)
        digest=hashlib.sha256(json.dumps(config,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        for region,channel_id in self.channels.items():
            signature=(period_key(config,stamp),digest,channel_id)
            if self.signatures.get(region)==signature:
                continue
            try:
                channel=self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
                if not isinstance(channel,discord.TextChannel) or channel.guild.id!=self.bot.target_guild.id:
                    raise ValueError('국영 상점 채널은 지정 서버의 텍스트 채널이어야 합니다.')
                await ensure_panel(self.bot,db,channel,f'state_shop.panel.{region}',self.panel_embed(region,stamp),self.views[region])
                self.signatures[region]=signature
            except Exception:
                LOGGER.exception('국영지역상점 패널 갱신 실패 · 지역 %s',region)

    @commands.Cog.listener()
    async def on_interaction(self,interaction):
        """전환 전 공용 상점·양도 버튼은 기록을 바꾸지 않고 보관 상태를 안내한다."""
        custom_id=(interaction.data or {}).get('custom_id','')
        if custom_id.startswith('nexus:state-products:'):
            view=self.product_views.get(custom_id)
            if view is not None and not view.is_finished():
                return
            try:
                parts=custom_id.split(':')
                if len(parts)!=6 or int(parts[2])!=interaction.user.id:
                    raise ValueError('본인의 상품 목록에서 선택해주세요.')
                values=(interaction.data or {}).get('values') or ['']
                await self.purchases().show_quote(interaction,int(parts[3]),parts[4],values[0])
            except Exception as error:
                await self.purchases().error(interaction,error)
            return
        if custom_id.startswith('nexus:state-purchase:') and custom_id.split(':')[-1] not in self.purchase_views:
            if not interaction.response.is_done():
                await interaction.response.send_message('만료되었거나 종료된 구매 화면입니다. 지역 상점에서 상품을 다시 선택해주세요.',ephemeral=True)
            return
        if custom_id.startswith(('nexus:shop-offer:','nexus:company-offer:shop:')) or (custom_id.startswith('nexus:shop:') and custom_id.endswith(':pages')):
            if not interaction.response.is_done():
                await interaction.response.send_message('기존 시민 상점은 보관 상태입니다. 국영지역상점 채널에서 새 상품 목록을 확인해주세요.',ephemeral=True)

    @commands.Cog.listener()
    async def on_ready(self):
        """접속 이후 한 개의 월별 패널 복구 작업만 실행한다."""
        if not self.worker.is_running():
            self.worker.start()

    @tasks.loop(seconds=30)
    async def worker(self):
        """오프라인 후에는 현재 판매 월을 즉시 반영하고 설정 오류는 재시도한다."""
        try:
            await self.purchases().recover()
        except Exception:
            LOGGER.exception('국영 상점 역할 지급·환불 복구 실패')
        try:
            await self.refresh_panels(int(time.time()))
        except Exception:
            LOGGER.exception('국영지역상점 상품 설정 확인 실패')


async def setup(bot):
    """기존 상점과 분리된 국영 지역 상점 Cog를 등록한다."""
    await bot.add_cog(StateShops(bot))
