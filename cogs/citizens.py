"""기존 시민 계좌와 실제 역할을 연결하고 비공개 분야별 조회를 제공한다."""

import asyncio
import logging
import math
import time

import discord
from discord.ext import commands, tasks

from util.db_setup import db
from util.civic_runtime import execution_pending, has_active_prison_sentence
from util.economy import nex, personal_summary
from util.fines import unpaid_fines

LOGGER = logging.getLogger(__name__)
CATEGORIES = {"identity": "주민등록", "account": "계좌", "stocks": "보유 주식", "punishments": "처벌 내역", "goods":"보유 상품", "consumption":"소비 이력"}


def safe(value, limit=300):
    """사용자 입력을 멘션과 서식이 실행되지 않는 짧은 표시 문자열로 바꾼다."""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value or "없음")))[:limit]


def citizen_embed(connection, user_id, name, category="identity", page=0, guild_id=None):
    """기존 테이블만 읽어 시민의 한 분야를 페이지 단위 임베드로 만든다."""
    row = connection.execute("SELECT c.*,d.name department_name,r.name registered_department_name FROM citizens c LEFT JOIN departments d ON d.id=c.department LEFT JOIN departments r ON r.id=c.registered_department WHERE user_id=?", (user_id,)).fetchone()
    if row is None:
        raise ValueError("등록된 시민 정보가 없습니다. 시민권 신청을 먼저 진행해주세요.")
    embed = discord.Embed(title=f"🪪 시민 {CATEGORIES[category]}", description=safe(name, 80), color=0xD4AF37)
    pages = 1
    if category == "identity":
        from util.xp import read_growth,progress_text
        embed.add_field(name='🌟 시민 성장',value=progress_text(read_growth(connection.cursor(),user_id)),inline=False)
        for label, value in (("시민등록번호", f"NR-{row['citizen_id']:06d}"), ("등록 거주지", row["registered_department_name"]), ("현재 방문 지역", row["department_name"]),
                             ("최초 입국일", f"<t:{int(row['joined_at'])}:D>"), ("재적 상태", "재적" if row["is_active"] else "비재적")):
            embed.add_field(name=label, value=value or "미등록")
    elif category == "account":
        summary = personal_summary(connection.cursor(), user_id, int(time.time()))
        for label, key in (("계좌 잔액", "balance"), ("주식 평가액", "stock_value"), ("총자산", "assets"), ("이번 주 소득", "weekly_taxable_income"), ("과거 납부 세금", "total_tax")):
            embed.add_field(name=label, value=nex(summary[key]))
        due = sum(item['assessed'] - item['reduced'] - item['paid'] + item['refunded'] for item in unpaid_fines(connection.cursor(), user_id, guild_id))
        embed.add_field(name="미납 벌금", value=nex(due))
    elif category == 'stocks' and connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_holdings'").fetchone():
        from util.stock_market import money
        from cogs.stock_market import percent
        count=connection.execute("SELECT COUNT(*) FROM market_holdings WHERE user_id=?",(user_id,)).fetchone()[0]
        pages=max(1,math.ceil(count/5))
        page=max(0,min(page,pages-1))
        for item in connection.execute("SELECT h.*,s.price FROM market_holdings h JOIN market_symbols s ON s.symbol=h.symbol WHERE user_id=? ORDER BY s.ordinal LIMIT 5 OFFSET ?",(user_id,page*5)):
            value=item['quantity']*item['price']
            average=item['cost']//item['quantity'] if item['quantity'] else 0
            embed.add_field(name=item['symbol'],value=f"보유 {item['quantity']}주 · 평균 원가 {money(average)} Nex\n평가액 {money(value)} · 평가손익 {money(value-item['cost'])} Nex\n실현손익 {money(item['realized'])} Nex · 수익률 {percent(value,item['cost'])}",inline=False)
        if count==0:
            embed.add_field(name='보유 주식',value='현재 보유한 주식이 없습니다.')
    elif category in ('goods','consumption'):
        from util.citizen_goods_views import goods_fields
        page,pages = goods_fields(connection,embed,user_id,category,page)
    else:
        if category == "stocks":
            count = connection.execute("SELECT COUNT(*) FROM holdings WHERE user_id=? AND quantity>0", (user_id,)).fetchone()[0]
            pages = max(1, math.ceil(count / 5))
            page = max(0, min(page, pages - 1))
            rows = connection.execute("SELECT h.*,s.symbol,s.price,s.is_active FROM holdings h JOIN stocks s ON s.id=h.stock_id WHERE h.user_id=? AND h.quantity>0 ORDER BY s.id LIMIT 5 OFFSET ?", (user_id, page * 5)).fetchall()
            for item in rows:
                value = item['quantity'] * item['price']
                rate = (value - item['total_cost']) / item['total_cost'] * 100 if item['total_cost'] else None
                profit = f"{rate:+.2f}%" if rate is not None else "원가 기록 없음"
                embed.add_field(name=safe(item['symbol'], 80), value=f"보유 {item['quantity']:,}주 · {'상장' if item['is_active'] else '거래 중지'}\n평균 매수가 {item['total_cost'] / item['quantity']:,.2f} Nex\n평가액 {nex(value)} · 수익률 {profit}", inline=False)
        else:
            args = (user_id, guild_id)
            count = connection.execute("SELECT COUNT(*) FROM moderation_actions WHERE user_id=? AND guild_id=?", args).fetchone()[0]
            pages = max(1, math.ceil(count / 5))
            page = max(0, min(page, pages - 1))
            rows = connection.execute("SELECT * FROM moderation_actions WHERE user_id=? AND guild_id=? ORDER BY id DESC LIMIT 5 OFFSET ?", (*args, page * 5)).fetchall()
            names = {"warn": "경고", "fine": "벌금", "timeout": "감옥", "ban": "처형", "confiscate": "재산몰수"}
            for item in rows:
                statuses = {"success": "집행 완료", "pending": "집행 대기", "failed": "집행 실패", "not_requested": "미요청", "skipped": "미집행"}
                status = "오탐" if item['is_false_positive'] else ("취소" if item['is_revoked'] else statuses.get(item['sanction_status'], item['sanction_status']))
                extra = f"\n징수 {nex(item['fine_paid'])} · 미납 {nex(item['fine_due'])}" if item['punishment_type'] == 'fine' else ""
                if item['punishment_type']=='confiscate':extra=f"\n몰수액 {nex(item['confiscated_amount'])}"
                embed.add_field(name=f"#{item['id']} · {names.get(item['punishment_type'], item['punishment_type'])}", value=f"<t:{item['created_at']}:f> · {safe(status)}\n{safe(item['reason'], 500)}{extra}", inline=False)
        if not rows:
            embed.add_field(name="조회 결과", value="기록이 없습니다.", inline=False)
    embed.set_footer(text=f"본인 전용 조회 · {page + 1}/{pages} · 가상 시민번호이며 실제 주민등록번호가 아닙니다.")
    return embed, page, pages


class CitizenDashboard(discord.ui.View):
    """요청자만 자신의 비공개 정보 분야와 페이지를 전환하게 한다."""

    def __init__(self, cog, user):
        """사용자별 독립 선택 상태를 초기화한다."""
        super().__init__(timeout=300)
        self.cog, self.user = cog, user
        self.category, self.page = "identity", 0

    async def interaction_check(self, interaction):
        """다른 사용자와 다른 서버의 조회 요청을 차단한다."""
        if interaction.user.id != self.user.id or interaction.guild_id != self.cog.bot.target_guild.id:
            await interaction.response.send_message("본인의 시민 대시보드에서 이용해주세요.", ephemeral=True)
            return False
        return True

    async def refresh(self, interaction):
        """경제 정산과 동일한 잠금으로 일관된 조회 결과를 갱신한다."""
        async with self.cog.bot.get_cog("Economy").lock:
            embed, self.page, pages = citizen_embed(db, self.user.id, self.user.display_name, self.category, self.page, self.cog.bot.target_guild.id)
        self.previous.disabled = self.page == 0
        self.next.disabled = self.page >= pages - 1
        self.consume.disabled = self.category != 'goods'
        for option in self.choose.options:
            option.default = option.value == self.category
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.select(placeholder="확인할 분야를 선택하세요", options=[discord.SelectOption(label=label, value=key) for key, label in CATEGORIES.items()])
    async def choose(self, interaction, select):
        """선택한 정보 분야의 첫 페이지로 이동한다."""
        self.category, self.page = select.values[0], 0
        await self.refresh(interaction)

    @discord.ui.button(label="이전", disabled=True, row=1)
    async def previous(self, interaction, button):
        """이전 기록 페이지를 표시한다."""
        self.page = max(0, self.page - 1)
        await self.refresh(interaction)

    @discord.ui.button(label="다음", disabled=True, row=1)
    async def next(self, interaction, button):
        """다음 기록 페이지를 표시한다."""
        self.page += 1
        await self.refresh(interaction)

    @discord.ui.button(label='상품 보관함', disabled=True, row=1)
    async def consume(self, interaction, button):
        """본인의 현재 지역 감자·빵 소비 양식을 연다."""
        await self.cog.bot.get_cog('ArchivedGoods').inventory(interaction)

    async def on_error(self, interaction, error, item):
        """조회 오류를 기존 비공개 오류 안내로 전달한다."""
        await self.cog.bot.get_cog("Economy").cog_app_command_error(interaction, error)


class Citizens(commands.Cog):
    """재입장 및 역할 변경을 기존 시민권 처리기에 연결한다."""

    def __init__(self, bot):
        """중복 이벤트를 합칠 사용자 작업 목록을 준비한다."""
        self.bot, self.pending = bot, set()
        self.scan_needed = True

    def cog_unload(self):
        """확장 해제 시 복구 작업을 정리한다."""
        self.worker.cancel()

    async def synchronize(self, member):
        """제재와 이동을 우선하고 등록 거주지 및 기존 계좌를 보존해 역할을 복구한다."""
        if member.bot or member.guild.id != self.bot.target_guild.id:
            return
        economy, civic = self.bot.get_cog("Economy"), self.bot.get_cog("CivicServices")
        async with economy.lock:
            async with civic.lock:
                member = await member.guild.fetch_member(member.id)
                registered = db.execute("SELECT 1 FROM citizens WHERE user_id=?", (member.id,)).fetchone()
                if not registered:
                    if self.bot.citizen_role_id not in {role.id for role in member.roles}:
                        return
                    if db.execute('SELECT 1 FROM residence_registrations WHERE user_id=?',(member.id,)).fetchone() is None:
                        # 수동으로 받은 시민 역할만으로 거주지를 추정하거나 계좌를 만들지 않는다.
                        return
                if execution_pending(db.cursor(), member.id) or has_active_prison_sentence(db, member.id, int(time.time())) or db.execute("SELECT 1 FROM travel WHERE user_id=?", (member.id,)).fetchone():
                    return
                await civic.grant(member)

    @commands.Cog.listener()
    async def on_ready(self):
        """재시작 시 서버 전체 시민을 한 번 수집하고 누락 역할 복구를 예약한다."""
        self.scan_needed = True
        if not self.worker.is_running():
            self.worker.start()

    @commands.Cog.listener()
    async def on_member_join(self, member):
        """재입장한 기존 시민의 번호와 재산을 유지한 복구를 예약한다."""
        if member.guild.id == self.bot.target_guild.id and not member.bot:
            self.pending.add(member.id)

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        """역할이 변경된 사용자만 중복 없이 복구 목록에 넣는다."""
        if before.roles != after.roles:
            await self.on_member_join(after)

    @tasks.loop(seconds=30)
    async def worker(self):
        """역할 복구 실패는 다음 주기에 재시도하며 한 주기 요청 수를 제한한다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        if self.scan_needed:
            try:
                async for member in guild.fetch_members(limit=None):
                    if not member.bot:
                        self.pending.add(member.id)
                self.scan_needed = False
            except discord.HTTPException:
                LOGGER.exception("시민 재적 목록 조회 실패 · 다음 주기 재시도")
        for user_id in list(self.pending)[:50]:
            self.pending.discard(user_id)
            try:
                member = await guild.fetch_member(user_id)
                await self.synchronize(member)
            except discord.NotFound:
                continue
            except (ValueError, discord.HTTPException):
                self.pending.add(user_id)
                LOGGER.exception("시민 역할 복구 실패 · 사용자 %s", user_id)
            except Exception:
                self.pending.add(user_id)
                LOGGER.exception("시민 역할 복구 중 예기치 않은 오류 · 사용자 %s", user_id)
            await asyncio.sleep(0)

    def require(self, interaction):
        """지정 서버의 사람 사용자만 시민 정보를 조회하게 한다."""
        if interaction.guild_id != self.bot.target_guild.id or not isinstance(interaction.user, discord.Member) or interaction.user.bot:
            raise ValueError("지정 서버의 시민만 이용할 수 있습니다.")

    async def show(self, interaction, user, card=False):
        """시민의 일반 등록 정보만 표시하고 타인의 재산과 처벌은 공개하지 않는다."""
        self.require(interaction)
        embed, _, _ = citizen_embed(db, user.id, user.display_name)
        embed.title = "🪪 Nexus 주민등록증" if card else "🪪 시민 정보"
        embed.set_footer(text="Nexus 가상 시민 등록 정보")
        await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def dashboard(self, interaction):
        """본인의 분야 선택 대시보드를 비공개로 생성한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        economy = self.bot.get_cog("Economy")
        async with economy.lock:
            await economy.catch_up()
            embed, _, _ = citizen_embed(db, interaction.user.id, interaction.user.display_name)
        await interaction.followup.send(embed=embed, view=CitizenDashboard(self, interaction.user), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    """시민 역할 복구 및 조회 처리기를 등록한다."""
    await bot.add_cog(Citizens(bot))
