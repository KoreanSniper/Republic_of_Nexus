"""독립 주식 Cog의 공개 시세와 본인 전용 거래·계좌 화면을 제공한다."""

import asyncio
import json
import logging
import time
import uuid

import discord
from discord import app_commands
from discord.ext import commands, tasks

from util.embed import create_embed
from util.stock_market import StockMarket, SYMBOLS, SCALE, load_config, money, day_key
from util.chart_process import chart_image
from util.persistent_messages import find_existing_message

LOGGER = logging.getLogger(__name__)


def percent(current, previous):
    """가격 비율을 정수 백분율의 소수 둘째 자리로 표시한다."""
    if not previous:
        return '기록 부족'
    change = (current-previous)*10000//previous
    return ('+' if change>=0 else '-') + f'{abs(change)//100}.{abs(change)%100:02d}%'


def market_embed(snapshot):
    """열다섯 종목과 두 지수만 담고 개인 자산은 공개하지 않는다."""
    embed = create_embed('📈 Nexus 가상 주식시장',
        ('⏳ 시세 갱신 중 · 잠시 후 거래할 수 있습니다.\n' if snapshot['recovering'] else '') +
        '매분 정각 독립 변동 · 실제 화폐로 환전할 수 없습니다.\n'
        '표시: 현재가 | 직전 변동률', discord.Color(0x3498DB))
    for stock in snapshot['symbols']:
        embed.add_field(name=stock['symbol'],value=f'**{money(stock["price"])} Nex**\n'
            f'{percent(stock["price"],stock["previous_price"])}',inline=True)
    embed.add_field(name='주가지수 · 최초 1,000',value=' · '.join(f'{key} **{money(value)}**' for key,value in snapshot['indices'].items()),inline=False)
    updated=time.strftime('%Y-%m-%d %H:%M:%S',time.gmtime(snapshot['state']['last_tick']+9*3600))
    embed.set_footer(text=f'Nexus | 주식시장 · 갱신 {updated} KST')
    return embed


class QuantityModal(discord.ui.Modal,title='주식 거래 수량'):
    """필수 수량을 입력받고 결제 전 가격 확인 화면을 연다."""

    def __init__(self, cog, symbol, side):
        """종목과 매수·매도 방향을 고정하고 수량만 입력받는다."""
        super().__init__()
        self.cog,self.symbol,self.side = cog,symbol,side
        self.count = discord.ui.TextInput(label='거래 수량 (1주 이상)',max_length=5)
        self.add_item(self.count)

    async def on_submit(self, interaction):
        """문자·소수·음수 수량을 거부하고 본인 거래 견적을 생성한다."""
        value = str(self.count).strip()
        if not value.isascii() or not value.isdecimal():
            raise ValueError('수량은 1 이상의 정수로 입력하세요.')
        await self.cog.quote(interaction,self.symbol,self.side,int(value))

    async def on_error(self, interaction, error):
        """거래 입력 오류를 본인에게만 전달한다."""
        await self.cog.error(interaction,error)


class QuoteView(discord.ui.View):
    """견적 번호별 영구 확인 버튼으로 중복 결제를 차단한다."""

    def __init__(self, cog, ident):
        """정확히 한 견적 번호를 확인 버튼에 연결한다."""
        super().__init__(timeout=None)
        self.cog,self.ident = cog,ident
        button = discord.ui.Button(label='거래 확정',style=discord.ButtonStyle.success,
                                   custom_id=f'nexus:stocks:confirm:{ident}')
        button.callback = self.confirm
        self.add_item(button)

    async def confirm(self, interaction):
        """현재 시민권과 최신 가격을 재검사한 후 완료 결과를 비공개로 표시한다."""
        await self.cog.require_citizen(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        try:
            result = await asyncio.to_thread(self.cog.market.execute,interaction.user.id,self.ident,int(time.time()))
        except ValueError as error:
            if '새로운 가격' in str(error):
                await interaction.followup.send(str(error)+' 종목을 다시 선택해 확인해주세요.',ephemeral=True)
                return
            raise
        embed = create_embed('✅ 주식 거래 완료',
            f'{result["symbol"]} · {"매수" if result["side"]=="buy" else "매도"} **{result["quantity"]}주**\n'
            f'체결가 {money(result["price"])} Nex · 대금 {money(result["gross"])} Nex\n'
            f'수수료 {money(result["fee"])} Nex')
        await interaction.followup.send(embed=embed,ephemeral=True)

    async def on_error(self, interaction, error, item):
        """실패한 거래를 성공으로 표시하지 않고 이유를 안내한다."""
        await self.cog.error(interaction,error)


class StockControls(discord.ui.View):
    """선택한 종목의 매수·매도·차트 버튼을 제공한다."""

    def __init__(self, cog, symbol):
        """버튼을 현재 선택 종목에만 연결한다."""
        super().__init__(timeout=300)
        self.cog,self.symbol = cog,symbol

    @discord.ui.button(label='매수',style=discord.ButtonStyle.success)
    async def buy(self, interaction, button):
        """선택한 종목의 매수 수량 입력을 연다."""
        await self.cog.require_citizen(interaction)
        await interaction.response.send_modal(QuantityModal(self.cog,self.symbol,'buy'))

    @discord.ui.button(label='매도',style=discord.ButtonStyle.danger)
    async def sell(self, interaction, button):
        """선택한 종목의 매도 수량 입력을 연다."""
        await self.cog.require_citizen(interaction)
        await interaction.response.send_modal(QuantityModal(self.cog,self.symbol,'sell'))

    @discord.ui.button(label='주가 차트',style=discord.ButtonStyle.secondary)
    async def chart(self, interaction, button):
        """가격 계산 작업을 멈추지 않고 차트를 별도 프로세스에서 생성한다."""
        await self.cog.show_chart(interaction,self.symbol)

    async def on_error(self, interaction, error, item):
        """종목 화면 오류를 비공개로 표시한다."""
        await self.cog.error(interaction,error)


class MarketView(discord.ui.View):
    """공개 시세 메시지와 재시작 후에도 동작하는 개인 조회 진입점이다."""

    def __init__(self, cog):
        """종목 선택과 본인 계좌·거래 내역·지수를 분리한다."""
        super().__init__(timeout=None)
        self.cog = cog
        select = discord.ui.Select(custom_id='nexus:stocks:symbol',placeholder='종목 선택 · 거래 및 차트',
            options=[discord.SelectOption(label=name,value=name) for name in SYMBOLS])
        select.callback = self.choose
        self.add_item(select)

    async def choose(self, interaction):
        """선택자에게만 해당 종목의 현재 가격과 거래 버튼을 표시한다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        symbol = interaction.data['values'][0]
        snapshot = await asyncio.to_thread(self.cog.market.snapshot,int(time.time()))
        stock = next(row for row in snapshot['symbols'] if row['symbol']==symbol)
        await interaction.followup.send(embed=create_embed('📊 '+symbol,f'현재가 **{money(stock["price"])} Nex**\n매수·매도 수수료 각각 {self.cog.market.config["fee_bps"]/100:g}%'),
            view=StockControls(self.cog,symbol),ephemeral=True)

    @discord.ui.button(label='내 주식·계좌',custom_id='nexus:stocks:portfolio',row=1)
    async def portfolio(self, interaction, button):
        """본인의 수량·평가액·평균 원가·실현손익만 표시한다."""
        await self.cog.portfolio(interaction)

    @discord.ui.button(label='내 거래 내역',custom_id='nexus:stocks:trades',row=1)
    async def trades(self, interaction, button):
        """본인 거래만 개인 페이지로 제공한다."""
        await self.cog.portfolio(interaction,True)

    @discord.ui.button(label='NEX10 차트',custom_id='nexus:stocks:nex10',row=1)
    async def index10(self, interaction, button):
        """지역 이름 열 종목의 지수 차트를 표시한다."""
        await self.cog.show_chart(interaction,'NEX10')

    @discord.ui.button(label='NEX15 차트',custom_id='nexus:stocks:nex15',row=1)
    async def index15(self, interaction, button):
        """전체 열다섯 종목의 지수 차트를 표시한다."""
        await self.cog.show_chart(interaction,'NEX15')

    @discord.ui.button(label='거래 현황',custom_id='nexus:stocks:metrics',row=1)
    async def metrics(self, interaction, button):
        """개인 자료 없이 오늘 발행·소각과 적용 중인 거래 한도를 표시한다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        value = await asyncio.to_thread(self.cog.market.metrics,day_key(int(time.time())))
        config = self.cog.market.config
        await interaction.followup.send(embed=create_embed('🏦 주식시장 거래 현황',
            f'오늘 매도 지급액: {money(value["minted"])} Nex\n'
            f'오늘 매수 결제·수수료: {money(value["burned"])} Nex\n'
            f'정산 차액: {money(value["minted"]-value["burned"])} Nex\n'
            f'거래 대금: {money(value["turnover"])} Nex · 체결 {value["trades"]}건\n\n'
            f'개인 일일 매도 지급 한도: {money(config["daily_user_mint_units"])} Nex\n'
            f'시장 일일 매도 지급 한도: {money(config["daily_global_mint_units"])} Nex\n'
            f'개인 일일 거래 수량: {config["daily_user_shares"]}주\n'
            f'개인 일일 거래 대금: {money(config["daily_user_turnover_units"])} Nex'),ephemeral=True)

    async def on_error(self, interaction, error, item):
        """시장 버튼의 오류를 공개 채널에 노출하지 않는다."""
        await self.cog.error(interaction,error)


class PersonalPages(discord.ui.View):
    """개인 보유·거래 내역을 다른 사용자에게 공개하지 않고 페이지로 제공한다."""

    def __init__(self, cog, user, pages, page=0):
        """조회자와 결과 스냅샷을 고정한다."""
        super().__init__(timeout=300)
        self.cog,self.user,self.pages,self.page = cog,user,pages,page
        self.previous.disabled = page==0
        self.next_page.disabled = page==len(pages)-1

    async def interaction_check(self, interaction):
        """원래 조회자만 본인 전용 페이지를 넘길 수 있게 한다."""
        self.cog.require(interaction)
        return interaction.user.id==self.user

    async def change(self, interaction, direction):
        """공개 메시지를 수정하지 않고 개인 조회 페이지만 변경한다."""
        page = self.page+direction
        await interaction.response.edit_message(embed=self.pages[page],view=PersonalPages(self.cog,self.user,self.pages,page))

    @discord.ui.button(label='이전')
    async def previous(self, interaction, button):
        """이전 보유·체결 내역 페이지로 이동한다."""
        await self.change(interaction,-1)

    @discord.ui.button(label='다음')
    async def next_page(self, interaction, button):
        """다음 보유·체결 내역 페이지로 이동한다."""
        await self.change(interaction,1)

    async def on_error(self, interaction, error, item):
        """개인 페이지 오류를 비공개로 전달한다."""
        await self.cog.error(interaction,error)


class StockMarketCog(commands.Cog):
    """순수 가격 엔진과 API 전달을 분리하고 공식 주식 명령 네 개를 등록한다."""

    stocks = app_commands.Group(name='주식',description='Nex 전용 가상 주식시장을 이용합니다.',guild_only=True)

    def __init__(self, bot, market, channel_id=None, test_mode=False):
        """테스트에서는 운영 DB·다른 Cog·명령 동기화를 요구하지 않는다."""
        self.bot,self.market,self.channel_id,self.test_mode = bot,market,channel_id,test_mode
        self.home_view = MarketView(self)
        self.quote_views = {}
        self.quote_expiries = {}
        self.last_rendered = None

    async def cog_load(self):
        """초기 시세와 최근 확인 버튼을 복구하고 독립 작업을 시작한다."""
        await asyncio.to_thread(self.market.initialize,int(time.time()))
        self.bot.add_view(self.home_view)
        db = self.market.connect()
        try:
            for row in db.execute('SELECT id FROM market_quotes WHERE expires_at>?', (int(time.time()),)):
                self.quote_view(row[0])
        finally:
            db.close()
        self.pricing.start()
        self.display.start()
        self.maintenance.start()

    def cog_unload(self):
        """가격·표시·보존 작업과 메모리 뷰만 종료하고 영구 원장은 유지한다."""
        self.pricing.cancel()
        self.display.cancel()
        self.maintenance.cancel()
        self.home_view.stop()
        for view in self.quote_views.values():
            view.stop()

    def require(self, interaction):
        """단일 서버와 테스트 전용 채널 제한을 모든 명령·버튼에 적용한다."""
        if interaction.guild_id != self.bot.target_guild.id or interaction.user.bot:
            raise ValueError('지정 서버에서만 이용할 수 있습니다.')
        if self.test_mode and interaction.channel_id != self.channel_id:
            raise ValueError('주식 테스트 전용 채널에서만 사용할 수 있습니다.')

    async def require_citizen(self, interaction):
        """거래 직전에 실제 시민 역할과 테스트 데이터 준비 범위를 확인한다."""
        self.require(interaction)
        member = await interaction.guild.fetch_member(interaction.user.id)
        if not any(role.id==self.bot.citizen_role_id for role in member.roles):
            raise ValueError('시민권 역할을 보유한 시민만 주식을 거래할 수 있습니다.')
        if self.test_mode:
            await asyncio.to_thread(self.bot.ensure_stock_test_user,member.id)

    async def error(self, interaction, error):
        """실패 이유를 비공개로 보여주고 토큰·운영 자료는 출력하지 않는다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        error = getattr(error,'original',error)
        text = str(error) if isinstance(error,ValueError) else '주식 처리에 실패했습니다. 봇 로그를 확인하세요.'
        if not isinstance(error,ValueError):
            LOGGER.error('주식 요청 실패: %s',type(error).__name__)
        if interaction.response.is_done():
            await interaction.followup.send(text,ephemeral=True)
        else:
            await interaction.response.send_message(text,ephemeral=True)

    async def cog_app_command_error(self, interaction, error):
        """공식 명령 오류도 같은 비공개 안내 경로를 사용한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        await self.error(interaction,error)

    def quote_view(self, ident):
        """같은 견적 확인 버튼을 중복 등록하지 않는다."""
        if ident not in self.quote_views:
            self.quote_views[ident] = QuoteView(self,ident)
            self.quote_expiries[ident] = int(time.time())+180
            self.bot.add_view(self.quote_views[ident])
        return self.quote_views[ident]

    async def quote(self, interaction, symbol, side, quantity):
        """거래 전 수수료·정확한 최신 가격·확인 유효 시간을 보여준다."""
        await self.require_citizen(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        row = await asyncio.to_thread(self.market.quote,interaction.user.id,symbol,side,quantity,int(time.time()),uuid.uuid4().hex)
        gross = row['price']*quantity
        fee = (gross*self.market.config['fee_bps']+9999)//10000
        embed = create_embed('주식 거래 확인',f'{symbol} · {"매수" if side=="buy" else "매도"} **{quantity}주**\n'
            f'주당 {money(row["price"])} Nex · 수수료 {money(fee)} Nex\n'
            f'{"결제" if side=="buy" else "수령"} 금액 **{money(gross+fee if side=="buy" else gross-fee)} Nex**\n'
            '주가가 갱신되면 새 가격으로 다시 확인해야 합니다.\n'
            '실제 화폐로 환전할 수 없습니다.')
        await interaction.followup.send(embed=embed,view=self.quote_view(row['id']),ephemeral=True)

    @stocks.command(name='구매',description='선택 종목의 매수 가격과 수수료를 확인합니다.')
    @app_commands.rename(stock='stock',count='count')
    @app_commands.choices(stock=[app_commands.Choice(name=s,value=s) for s in SYMBOLS])
    async def buy(self, interaction:discord.Interaction, stock:app_commands.Choice[str], count:int=None):
        """공식 필수 종목·선택 수량을 매수 확인 화면으로 연결한다."""
        if count is None:
            await self.require_citizen(interaction)
            await interaction.response.send_modal(QuantityModal(self,stock.value,'buy'))
        else:
            await self.quote(interaction,stock.value,'buy',count)

    @stocks.command(name='판매',description='선택 종목의 매도 가격과 수수료를 확인합니다.')
    @app_commands.rename(stock='stock',count='count')
    @app_commands.choices(stock=[app_commands.Choice(name=s,value=s) for s in SYMBOLS])
    async def sell(self, interaction:discord.Interaction, stock:app_commands.Choice[str], count:int=None):
        """공식 필수 종목·선택 수량을 매도 확인 화면으로 연결한다."""
        if count is None:
            await self.require_citizen(interaction)
            await interaction.response.send_modal(QuantityModal(self,stock.value,'sell'))
        else:
            await self.quote(interaction,stock.value,'sell',count)

    @stocks.command(name='대시보드',description='현재 시장과 본인 주식 조회 버튼을 비공개로 표시합니다.')
    async def dashboard(self, interaction:discord.Interaction):
        """개인 명령 응답은 비공개로 표시하고 공용 시세 메시지와 분리한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        snapshot = await asyncio.to_thread(self.market.snapshot,int(time.time()))
        await interaction.followup.send(embed=market_embed(snapshot),view=self.home_view,ephemeral=True)

    @stocks.command(name='그래프',description='선택 종목 또는 전체 시장 지수의 가격 차트를 확인합니다.')
    @app_commands.rename(stock='stock')
    @app_commands.choices(stock=[app_commands.Choice(name=s,value=s) for s in (*SYMBOLS,'NEX10','NEX15')])
    async def graph(self, interaction:discord.Interaction, stock:app_commands.Choice[str]=None):
        """종목을 생략하면 전체 열다섯 종목 지수를 표시한다."""
        await self.show_chart(interaction,stock.value if stock else 'NEX15')

    async def show_chart(self, interaction, symbol):
        """OHLC 조회와 PNG 생성을 Discord 가격 표시 작업과 분리한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        points = await asyncio.to_thread(self.market.chart,symbol,int(time.time()),'hour')
        if len(points)<2:
            points = await asyncio.to_thread(self.market.chart,symbol,int(time.time()),'minute')
        if not points:
            await interaction.followup.send('차트 기록이 쌓이는 중입니다. 첫 가격 갱신 후 다시 확인하세요.',ephemeral=True)
            return
        picture = await chart_image('stock',points)
        try:
            file = discord.File(picture,filename='stock-chart.png')
            embed = create_embed('📉 '+symbol+' 가격 차트','종목은 캔들 · 지수는 종가선 · 최근 최대 240개 기록 · KST')
            embed.set_image(url='attachment://stock-chart.png')
            await interaction.followup.send(embed=embed,file=file,ephemeral=True)
        finally:
            picture.close()

    async def portfolio(self, interaction, trades=False):
        """소수 현금·보유·평균 원가·평가손익·실현손익을 본인에게만 보여준다."""
        await self.require_citizen(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        data = await asyncio.to_thread(self.market.portfolio,interaction.user.id)
        lines = []
        if trades:
            for row in data['trades']:
                lines.append(f'<t:{row["created_at"]}:f> · {row["symbol"]} · {"매수" if row["side"]=="buy" else "매도"} {row["quantity"]}주\n'
                    f'단가 {money(row["price"])} · 수수료 {money(row["fee"])} · 실현손익 {money(row["realized"])} Nex')
        else:
            for row in data['holdings']:
                value = row['quantity']*row['price']
                average = row['cost']//row['quantity'] if row['quantity'] else 0
                lines.append(f'**{row["symbol"]}** · {row["quantity"]}주\n평균 원가 {money(average)} · 평가액 {money(value)} Nex\n'
                    f'평가손익 {money(value-row["cost"])} · 실현손익 {money(row["realized"])} Nex\n수익률 {percent(value,row["cost"])}')
        chunks = [lines[index:index+5] for index in range(0,len(lines),5)] or [['기록이 없습니다.']]
        pages = []
        for index, chunk in enumerate(chunks):
            embed = create_embed('📋 내 거래 내역' if trades else '💼 내 주식 계좌',
                f'보유 현금 **{money(data["cash"])} Nex** · 주식 소수 잔액 포함\n\n'+'\n\n'.join(chunk))
            embed.set_footer(text=f'본인 전용 · {index+1}/{len(chunks)} · 평균 원가에 매수 수수료 포함')
            pages.append(embed)
        await interaction.followup.send(embed=pages[0],view=PersonalPages(self,interaction.user.id,pages),ephemeral=True)

    @tasks.loop(seconds=1)
    async def pricing(self):
        """Discord API를 호출하지 않고 정각 도달과 제한된 오프라인 복구만 처리한다."""
        try:
            await asyncio.to_thread(self.market.recover,int(time.time()))
        except Exception:
            LOGGER.exception('주식 가격 갱신 실패')

    @tasks.loop(seconds=5)
    async def display(self):
        """기존 공용 시세 메시지만 가격 정각마다 수정하고 실패가 가격 엔진에 전파되지 않게 한다."""
        if not self.bot.is_ready() or not self.channel_id:
            return
        try:
            snapshot = await asyncio.to_thread(self.market.snapshot,int(time.time()))
            signature = (snapshot['state']['last_tick'],snapshot['recovering'])
            if signature==self.last_rendered:
                return
            await self.publish(snapshot)
            self.last_rendered = signature
        except Exception:
            LOGGER.warning('주식 시세 메시지 갱신 실패 · 가격·거래 엔진은 계속 동작합니다.')

    async def publish(self, snapshot):
        """동시 갱신 요청을 직렬화하여 같은 패널을 중복 게시하지 않는다."""
        if not hasattr(self, '_publish_lock'):
            self._publish_lock = asyncio.Lock()
        async with self._publish_lock:
            await self._publish_message(snapshot)

    async def _publish_message(self, snapshot):
        """저장된 메시지를 수정하고 연결 유실 시 전체 기록에서 같은 패널을 복구한다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        channel = guild.get_channel(self.channel_id) or await guild.fetch_channel(self.channel_id)
        if not isinstance(channel,discord.TextChannel) or channel.guild.id!=guild.id:
            raise ValueError('주식 시세 채널은 지정 서버의 텍스트 채널이어야 합니다.')
        db = self.market.connect()
        try:
            row = db.execute('SELECT * FROM market_panel WHERE channel_id=?', (channel.id,)).fetchone()
        finally:
            db.close()
        marker = 'Nexus | 독립 주식시장' + (' · TEST' if self.test_mode else '')
        embed = market_embed(snapshot)
        embed.set_footer(text=marker)
        message_id = row['message_id'] if row else None
        if message_id:
            try:
                await channel.get_partial_message(message_id).edit(embed=embed,view=self.home_view,allowed_mentions=discord.AllowedMentions.none())
            except discord.NotFound:
                message_id = None
        if not message_id:
            message = await find_existing_message(channel, self.bot.user.id, footers=(marker,))
            if message is not None:
                await message.edit(embed=embed,view=self.home_view,allowed_mentions=discord.AllowedMentions.none())
                message_id = message.id
            elif row and row['status']=='sending' and time.time()-row['attempt_at']<120:
                # 전송 응답이 유실되었을 수 있으므로 즉시 새로 보내지 않는다.
                return
        if not message_id:
            with self.market.transaction() as db:
                db.execute("INSERT INTO market_panel(channel_id,status,attempt_at) VALUES (?,'sending',?) ON CONFLICT(channel_id) DO UPDATE SET status='sending',message_id=NULL,attempt_at=excluded.attempt_at", (channel.id,int(time.time())))
            message = await channel.send(embed=embed,view=self.home_view,allowed_mentions=discord.AllowedMentions.none())
            message_id = message.id
        with self.market.transaction() as db:
            db.execute("INSERT INTO market_panel(channel_id,message_id,rendered_tick,status) VALUES (?,?,?,'done') ON CONFLICT(channel_id) DO UPDATE SET message_id=excluded.message_id,rendered_tick=excluded.rendered_tick,status='done'", (channel.id,message_id,snapshot['state']['last_tick']))

    @tasks.loop(minutes=5)
    async def maintenance(self):
        """정기 체크포인트와 백업을 별도 작업 스레드에서 실행한다."""
        try:
            for ident, expiry in list(self.quote_expiries.items()):
                if expiry < time.time():
                    self.quote_views.pop(ident).stop()
                    self.quote_expiries.pop(ident)
            await asyncio.to_thread(self.market.maintenance,int(time.time()))
        except Exception:
            LOGGER.exception('주식 체크포인트·백업 실패')


def operating_wallet(cursor, user, delta, stamp, ident):
    """운영 모드에서만 기존 Nex 거래 장부에 정수 현금 정산을 함께 기록한다."""
    from util.economy import move_money
    if delta > 0:
        move_money(cursor,'mint',f'user:{user}',delta,'stock_settlement',f'stock:{ident}',stamp,'주식 매도 대금 정산')
    elif delta < 0:
        move_money(cursor,f'user:{user}','sink',-delta,'stock_settlement',f'stock:{ident}',stamp,'주식 매수 대금 정산')


async def setup(bot):
    """운영에서만 기존 DB 경로를 주입하고 테스트 실행기는 이 함수를 호출하지 않는다."""
    from util.db_setup import db
    config = load_config()
    path = db.execute('PRAGMA database_list').fetchone()[2]
    market = StockMarket(path,config,operating_wallet)
    channel = int(config['channel_id']) if config.get('channel_id') else None
    await bot.add_cog(StockMarketCog(bot,market,channel),guild=bot.target_guild)
