"""정수 Nex의 계좌·송금·국고·일일 지원금을 기존 국가 DB에 연결한다."""

import asyncio
import json
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.moderation import api_error, kst_time
from util.audit_logs import redact_content
from util.db_setup import db
from util.db_utils import select_data, select_one, update_data
from util.economy import (
    POLICY_KEY, account_balance, active_account, adjust_property,
    close_account_period, nex, next_midnight, open_account, policy,
    personal_summary, process_next_day, settle_pending_allowances, sync_citizen_accounts,
    transfer_tax, treasury_issuance, validate_amount,
)
from util.economy_views import AccountView, TransactionView, TransferConfirmation
from util.moderation import audit_change, transaction
from util.punishment import member_policies
from util.public_finance import retire_treasury

LOGGER = logging.getLogger(__name__)
TRANSACTION_NAMES = {
    'election_registration':'후보 등록비 소각','election_fee_refund':'후보 등록비 신규 발행 반환',
    'party_founding':'정당 창당비 소각','party_rename':'정당 이름 변경비 소각','party_donation':'정당 기부',
    "attendance_reward": "출석 보상", "attendance_repair": "출석 복구비",
    "transfer": "송금", "transfer_tax": "송금세", "daily_allowance": "일일 지원금",
    "initial_grant": "최초 계좌 지급", "admin_adjustment": "관리자 재산 조정",
    "mint": "국고 발행", "burn": "국고 소각",
    "allowance": "일일 지원금", "issuance": "화폐 발행", "tax": "세금",
    "salary": "급여", "reward": "보상", "purchase": "상품 구매", "sale": "상품 판매",
    "stock_buy": "주식 매수", "stock_sell": "주식 매도", "transport": "교통비",
    "fine": "범칙금", "penalty": "과태료", "confiscation": "재산몰수", "refund": "환불",
    "treasury_payment": "국고 지급",
}


class EconomyPages(discord.ui.View):
    """조회자만 사용할 수 있는 경제 내역 페이지 이동 버튼을 제공한다."""

    def __init__(self, title, lines, user_id, guild_id):
        """조회 시점의 내용을 임베드 길이에 맞춰 페이지로 나눈다."""
        super().__init__(timeout=180)
        self.title = title
        self.user_id = user_id
        self.guild_id = guild_id
        self.index = 0
        self.stamp = int(time.time())
        self.pages = []
        page = ""
        for line in lines:
            if len(page) + len(line) > 3400 and page:
                self.pages.append(page)
                page = ""
            page += line[:3300] + "\n\n"
        self.pages.append(page or "내역이 없습니다.")

    def current_embed(self):
        """선택한 페이지와 조회 기준 시각을 임베드로 만든다."""
        embed = discord.Embed(title=self.title, description=self.pages[self.index], color=0xD4AF37)
        embed.set_footer(text=f"{self.index + 1}/{len(self.pages)} · 조회 기준 {kst_time(self.stamp)}")
        return embed

    async def interaction_check(self, interaction):
        """원래 조회자와 지정 서버의 버튼 조작만 허용한다."""
        if interaction.user.id != self.user_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message("본인이 조회한 경제 내역에서만 사용할 수 있습니다.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="이전", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        """이전 경제 내역 페이지로 이동한다."""
        self.index = (self.index - 1) % len(self.pages)
        await interaction.response.edit_message(embed=self.current_embed(), view=self)

    @discord.ui.button(label="다음", style=discord.ButtonStyle.primary)
    async def following(self, interaction: discord.Interaction, button: discord.ui.Button):
        """다음 경제 내역 페이지로 이동한다."""
        self.index = (self.index + 1) % len(self.pages)
        await interaction.response.edit_message(embed=self.current_embed(), view=self)


class Economy(commands.Cog):
    """가상 화폐 명령과 오프라인 지급 정산을 직렬화한다."""

    settings_group = app_commands.Group(name="경제설정", description="Nex 정책을 조회하거나 변경합니다.")
    nex_group = app_commands.Group(name="nex", description="Nexus 개인 경제 서비스를 이용합니다.", guild_only=True)

    def __init__(self, bot):
        """경제 전용 잠금을 만들고 기존 재산 테이블을 사용한다."""
        self.bot = bot
        self.lock = asyncio.Lock()

    async def cog_load(self):
        """Nex 데이터를 최초 지정 서버에 연결하고 다른 서버 설정으로 재사용하면 중단한다."""
        with transaction(db) as cursor:
            row = select_one(cursor, "settings", {"key": "economy.guild_id"})
            if row and row["value"] != str(self.bot.target_guild.id):
                raise ValueError("이 Nex 데이터는 다른 서버에 연결되어 있습니다. 기존 서버 ID를 확인하세요.")
            if not row:
                cursor.execute("INSERT INTO settings(key,value,description) VALUES ('economy.guild_id',?,'Nex 데이터 전용 서버 ID')", (str(self.bot.target_guild.id),))
        retire_treasury(db,int(time.time()))

    def cog_unload(self):
        """Cog 제거 시 지원금 정산 작업을 종료한다."""
        self.allowance_worker.cancel()

    def require_guild(self, interaction):
        """지정 서버의 실제 멤버만 경제 명령을 사용하도록 제한한다."""
        if interaction.guild_id != self.bot.target_guild.id or not isinstance(interaction.user, discord.Member):
            raise app_commands.CheckFailure("지정된 서버 안에서만 사용할 수 있습니다.")
        if interaction.user.bot:
            raise app_commands.CheckFailure("봇은 시민 경제 계좌를 사용할 수 없습니다.")

    def is_economy_admin(self, member):
        """서버 소유자 또는 기존 경제 관리 권한을 가진 역할인지 판별한다."""
        return member.id == member.guild.owner_id or any(row["can_manage_economy"] for row in member_policies(db.cursor(), member))

    def require_admin(self, interaction, owner_only=False):
        """경제 관리 권한이나 서버 소유자 전용 작업 권한을 검사한다."""
        self.require_guild(interaction)
        if owner_only and interaction.user.id != interaction.guild.owner_id:
            raise app_commands.CheckFailure("서버 소유자만 사용할 수 있습니다.")
        if not self.is_economy_admin(interaction.user):
            raise app_commands.CheckFailure("경제 관리 권한이 없습니다.")

    def safe_note(self, note):
        """거래 메모와 관리 사유에서 토큰 표현을 가리고 길이를 제한한다."""
        return redact_content(note.strip(), getattr(self.bot.http, "token", None))[:300]

    def save_worker_error(self, message):
        """자동 정산 상태를 설정 테이블에 남겨 운영자가 조회할 수 있게 한다."""
        with transaction(db) as cursor:
            cursor.execute(
                "INSERT INTO settings(key,value,description) VALUES ('economy.worker_error',?,'경제 정산 마지막 오류') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (message[:800],),
            )

    async def cog_app_command_error(self, interaction, error):
        """거래 실패는 비공개로 안내하고 임의의 부분 지급을 수행하지 않는다."""
        original = getattr(error, "original", error)
        if isinstance(original, (ValueError, app_commands.CheckFailure)):
            message = str(original)
        elif isinstance(original, discord.HTTPException):
            message = f"서버 멤버 확인에 실패했습니다. ({api_error(original)})"
        else:
            message = "경제 처리 중 오류가 발생했습니다. 정산 상태와 기록을 확인하세요."
            LOGGER.exception("경제 명령 오류", exc_info=(type(original), original, original.__traceback__))
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    async def scan_membership(self, stamp):
        """시작 시와 하루 한 번 재적을 확인하고 확인된 퇴장 시점에 계좌 활동 기간을 닫는다."""
        row = select_one(db.cursor(), "settings", {"key": "economy.presence_next_at"})
        if row and int(row["value"]) > stamp:
            return
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            raise ValueError("경제 정산을 위한 지정 서버를 찾을 수 없습니다.")
        for row in db.execute("SELECT user_id FROM citizens WHERE is_active=1").fetchall():
            try:
                member = await guild.fetch_member(row["user_id"])
            except discord.NotFound:
                close_account_period(db, row["user_id"], int(time.time()))
            except discord.HTTPException:
                LOGGER.warning("경제 계좌의 서버 재적 확인 실패: 계좌 상태를 임의로 변경하지 않습니다.")
            else:
                if member.bot:
                    close_account_period(db, row["user_id"], int(time.time()))
        with transaction(db) as cursor:
            update_data(cursor, "settings", {"value": str(next_midnight(stamp))}, {"key": "economy.presence_next_at"})

    async def catch_up(self):
        """DB의 다음 예정 자정부터 누락 날짜를 차례로 처리하며 날짜 사이에 실행권을 양보한다."""
        stamp = int(time.time())
        sync_citizen_accounts(db, stamp)
        await self.scan_membership(stamp)
        processed = 0
        while process_next_day(db, stamp):
            processed += 1
            await asyncio.sleep(0)
        settle_pending_allowances(db, stamp)
        return processed

    @commands.Cog.listener()
    async def on_ready(self):
        """재접속 시 정산 작업을 중복 등록하지 않고 다음 미처리 지급일부터 복구한다."""
        if not self.allowance_worker.is_running():
            self.allowance_worker.start()

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        """수신 가능한 퇴장 이벤트는 계좌 재산을 보존하며 활동 종료 시각만 반영한다."""
        if member.guild.id != self.bot.target_guild.id:
            return
        async with self.lock:
            close_account_period(db, member.id, int(time.time()))
            await self.catch_up()

    @tasks.loop(seconds=30)
    async def allowance_worker(self):
        """자정 지급과 미지급 지원금을 자동 정산하고 오류가 나도 다음 주기에 재시도한다."""
        try:
            async with self.lock:
                await self.catch_up()
                self.save_worker_error("")
        except Exception as error:
            self.save_worker_error(str(error) if isinstance(error, ValueError) else type(error).__name__)
            LOGGER.exception("Nex 지원금 정산 오류")

    async def send_pages(self, interaction, title, lines):
        """이미 비공개 지연 응답한 조회 결과에 경제 페이지 이동 버튼을 연결한다."""
        view = EconomyPages(title, lines, interaction.user.id, self.bot.target_guild.id)
        await interaction.followup.send(embed=view.current_embed(), view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    def transaction_name(kind):
        """기존 거래 종류와 새로운 명세의 거래 종류를 한국어로 표시한다."""
        return TRANSACTION_NAMES.get(kind, kind)

    def transaction_lines(self, rows, user_id=None):
        """기존 거래 기록을 금액·출처·기준일이 구분되는 표시용 문장으로 만든다."""
        lines = []
        for row in rows:
            source = row["source_account"] or (f"user:{row['sender_id']}" if row["sender_id"] else "기존 출처 기록 없음")
            destination = row["destination_account"] or (f"user:{row['receiver_id']}" if row["receiver_id"] else "기존 귀속 기록 없음")
            name = TRANSACTION_NAMES.get(row["transaction_type"], row["transaction_type"])
            note = discord.utils.escape_markdown(discord.utils.escape_mentions(row["description"] or ""))[:180]
            sign = ""
            if user_id is not None:
                sign = "−" if row["sender_id"] == user_id else "+"
            line = f"**#{row['id']} · {name} · {sign}{nex(row['amount'])}**\n{source} → {destination}\n처리: {kst_time(row['created_at'])}"
            if row["effective_at"] and row["effective_at"] != row["created_at"]:
                line += f"\n지급 기준: {kst_time(row['effective_at'])}"
            if row["tax"] and (user_id is None or row["sender_id"] == user_id):
                line += f"\n송신자 부담 세금: {nex(row['tax'])} · 세금 이동은 별도 행으로 기록"
            if note:
                line += f"\n{note}"
            lines.append(line)
        return lines

    async def show_account(self, interaction):
        """본인의 개인 계좌를 자산·소득·지출 정보와 이용 버튼으로 표시한다."""
        self.require_guild(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            row = personal_summary(db.cursor(), interaction.user.id, int(time.time()))
        embed = discord.Embed(title="💳 Nexus 개인 계좌", color=0xD4AF37,
                              description=f"계좌 소유자: {discord.utils.escape_markdown(interaction.user.display_name)}\n"
                              f"시민등록번호: {row['citizen_id']:06d}\n거주지: {row['department']:02d} {row['department_name']}")
        for name, value in (
            ("보유 Nex", row["balance"]), ("주식 평가액", row["stock_value"]), ("총자산", row["assets"]),
            ("이번 주 과세소득 · 기록 기준", row["weekly_taxable_income"]), ("이번 주 지출", row["weekly_expense"]),
            ("누적 입금 · 거래 기록 기준", row["total_received"]), ("누적 과세소득", row["total_income"]),
            ("누적 지출 · 거래 기록 기준", row["total_expense"]),
            ("누적 납부 세금", row["total_tax"]),
        ):
            embed.add_field(name=name, value=nex(value))
        last = kst_time(row["last_allowance"]) if row["last_allowance"] else "지급 기록 없음"
        embed.add_field(name="마지막 지원금 기준일", value=last, inline=False)
        fines = self.bot.get_cog("Fines")
        if fines:
            embed.add_field(name="미납 벌금", value=nex(fines.unpaid_total(interaction.user.id)), inline=False)
        embed.set_footer(text="Nex와 주식은 실제 화폐로 환전할 수 없습니다. · 주간 기준: 월요일 00:00 KST")
        await interaction.followup.send(embed=embed, view=AccountView(self, interaction.user.id), ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none())

    async def prepare_transfer(self, interaction, target_id, amount, note):
        """송금 조건과 예상 세금을 조회하되 출금 없이 실행자 전용 확인 화면을 만든다."""
        self.require_guild(interaction)
        validate_amount(amount)
        if target_id == interaction.user.id:
            raise ValueError("자신에게 송금할 수 없습니다.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        note = self.safe_note(note)
        async with self.lock:
            await self.catch_up()
            target = await interaction.guild.fetch_member(target_id)
            if target.bot:
                raise ValueError("봇에게 송금할 수 없습니다.")
            sender = active_account(db.cursor(), interaction.user.id)
            active_account(db.cursor(), target_id)
            rules = policy(db.cursor())
            tax = transfer_tax(amount, rules["transfer_tax_bps"], rules["rounding"])
            if sender["balance"] < amount + tax:
                raise ValueError(f"송금액과 세금 합계 {nex(amount + tax)}가 필요합니다.")
        embed = discord.Embed(title="💸 Nex 송금 확인", color=0xD4AF37,
                              description=f"수신자: <@{target_id}>\n송금액: **{nex(amount)}**\n"
                              f"송신자 추가 부담 송금세: {nex(tax)}\n총 출금 예정: **{nex(amount + tax)}**\n"
                              f"예상 잔액: {nex(sender['balance'] - amount - tax)}")
        if note:
            embed.add_field(name="사유", value=discord.utils.escape_markdown(discord.utils.escape_mentions(note)), inline=False)
        embed.set_footer(text="3분 안에 확인하세요. 확정 시점에 수신자·세금·잔액을 다시 확인합니다.")
        view = TransferConfirmation(self, interaction.user.id, target_id, amount, tax, note, f"transfer:{interaction.id}")
        interaction.extras["audit_result"] = "송금 확인 대기 · 아직 출금하지 않음"
        await interaction.followup.send(embed=embed, view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def show_history(self, interaction):
        """본인 거래 1,000건을 조회하고 종류 필터와 네 방향 페이지 버튼을 연결한다."""
        self.require_guild(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            active_account(db.cursor(), interaction.user.id)
            rows = db.execute("SELECT * FROM transactions WHERE sender_id=? OR receiver_id=? ORDER BY id DESC LIMIT 1000",
                              (interaction.user.id, interaction.user.id)).fetchall()
        view = TransactionView(self, interaction.user.id, rows)
        await interaction.followup.send(embed=view.embed(), view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def show_holdings(self, interaction):
        """현재 보유 수량과 평균 매수가·평가액·수익률을 기존 주식 테이블에서 조회한다."""
        self.require_guild(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            active_account(db.cursor(), interaction.user.id)
            rows = db.execute(
                "SELECT h.quantity,h.total_cost,s.price,s.symbol,c.name FROM holdings h "
                "JOIN stocks s ON s.id=h.stock_id JOIN companies c ON c.id=s.company_id "
                "WHERE h.user_id=? AND h.quantity>0 ORDER BY s.symbol", (interaction.user.id,),
            ).fetchall()
        lines = []
        for row in rows:
            value = row["quantity"] * row["price"]
            rate = f"{(value - row['total_cost']) * 100 / row['total_cost']:+.2f}%" if row["total_cost"] else "원가 없음"
            name = discord.utils.escape_markdown(discord.utils.escape_mentions(row["name"]))
            lines.append(f"**{name} ({row['symbol']})** · {row['quantity']:,}주\n"
                         f"평균 매수가: {row['total_cost'] / row['quantity']:,.2f} Nex\n평가액: {nex(value)} · 수익률: {rate}")
        await self.send_pages(interaction, "📈 Nex 보유 주식 · 실제 화폐 환전 불가", lines)

    @nex_group.command(name="계좌", description="개인 계좌 정보와 송금·거래내역 버튼을 표시합니다.")
    async def account(self, interaction: discord.Interaction):
        """개인 계좌 화면으로 연결한다."""
        await self.show_account(interaction)

    @nex_group.command(name="자산", description="보유 현금·주식 평가액·총자산을 확인합니다.")
    async def assets(self, interaction: discord.Interaction):
        """개인 계좌에 포함된 전체 가상 자산을 조회한다."""
        await self.show_account(interaction)

    @nex_group.command(name="지원금", description="자동 지급된 지원금 기록과 미지급분을 확인합니다.")
    async def allowance_history(self, interaction: discord.Interaction):
        """지원금을 별도 수령하지 않고 실제 지급 이력과 기준일을 조회한다."""
        self.require_guild(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            active_account(db.cursor(), interaction.user.id)
            rows = db.execute("SELECT * FROM allowance_history WHERE user_id=? ORDER BY payment_date DESC LIMIT 365",
                              (interaction.user.id,)).fetchall()
            unpaid = db.execute("SELECT COUNT(*),COALESCE(SUM(amount),0) FROM economy_allowance_dues WHERE user_id=? AND paid=0",
                                (interaction.user.id,)).fetchone()
        lines = [f"미지급 지원금: {unpaid[0]}건 · {nex(unpaid[1])}\n한국 시간 자정 자동 지급 · 지원금은 소득세 면제"]
        lines += [f"**{row['payment_date']}** · +{nex(row['amount'])}\n실제 지급: {kst_time(row['paid_at'])}" for row in rows]
        await self.send_pages(interaction, "🎁 Nex 지원금 지급 기록 · 최근 365건", lines)

    @nex_group.command(name="공개설정", description="개인 재산 순위표에 표시할지 선택합니다.")
    async def public_wealth(self, interaction: discord.Interaction, enabled: bool):
        """조회자 자신의 재산 순위 공개 동의만 변경한다."""
        self.require_guild(interaction)
        with transaction(db) as cursor:
            active_account(cursor, interaction.user.id)
            update_data(cursor, "citizens", {"wealth_public": int(enabled)}, {"user_id": interaction.user.id})
        await interaction.response.send_message("재산 순위 공개에 동의했습니다." if enabled else "재산 순위를 비공개로 변경했습니다.", ephemeral=True)

    @nex_group.command(name="도움말", description="개인 경제와 자동 지원금·송금세 이용 방법을 확인합니다.")
    async def help(self, interaction: discord.Interaction):
        """실제로 구현된 개인 경제 명령과 현재 정책을 안내한다."""
        self.require_guild(interaction)
        rules = policy(db.cursor())
        embed = discord.Embed(title="📖 Nex 경제 가이드", color=0xD4AF37, description=(
            "`/nex 계좌` · 잔액과 전체 자산, 송금·내역·보유 주식 버튼\n"
            "`/nex 송금` · 금액과 세금을 확인한 뒤 송금 확인\n"
            "`/nex 거래내역` · 본인 거래 종류 선택 및 페이지 이동\n"
            "`/nex 지원금` · 자동 지급 기록과 미지급 지원금\n"
            "`/nex 순위` · 공개에 동의한 시민의 현금 순위\n"
            "`/nex 공개설정` · 본인의 재산 공개 여부 설정\n\n"
            f"일일 지원금: {nex(rules['daily_amount'])} · KST 00:00\n"
            f"송금세: {rules['transfer_tax_bps'] / 100:.2f}% · 송신자 추가 부담\n"
            "지원금은 수령 명령 없이 오프라인 누락 날짜까지 자동 정산됩니다.\n"
            "시민권 등록 시 기존 시민 정보가 계좌로 연결됩니다. 시민권 자동화 전에는 `/계좌개설`을 이용하세요."
        ))
        embed.set_footer(text="Nex와 가상 주식은 실제 화폐로 환전할 수 없습니다.")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="계좌개설", description="지역 역할을 기준으로 Nex 계좌를 개설하거나 다시 활성화합니다.")
    @app_commands.guild_only()
    async def register_account(self, interaction: discord.Interaction):
        """시민 자동 등록 전의 최소 계좌 개설 경로를 제공하고 기존 잔액을 유지한다."""
        self.require_guild(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            existing = select_one(db.cursor(), "citizens", {"user_id": interaction.user.id})
            if existing and existing["is_active"]:
                department = existing["department"]
            else:
                member = await interaction.guild.fetch_member(interaction.user.id)
                roles = {role.id for role in member.roles}
                matches = [row["id"] for row in select_data(db.cursor(), "departments") if row["role_id"] in roles]
                if len(matches) != 1:
                    raise ValueError("DB에 연결된 지역 역할이 정확히 하나 있어야 합니다. DEPARTMENT_ROLE 설정과 본인의 역할을 확인하세요.")
                department = matches[0]
            result = open_account(db, interaction.user.id, department, f"open:{interaction.id}", int(time.time()))
        await interaction.followup.send(f"Nex 계좌가 준비되었습니다.\n시민 번호: {result['citizen_id']:06d}\n잔액: {nex(result['balance'])}\n신규 계좌의 일일 지원금은 다음 한국 시간 자정부터 지급됩니다.", ephemeral=True)

    @nex_group.command(name="잔액", description="자신의 Nex 개인 계좌와 자산을 확인합니다.")
    @app_commands.guild_only()
    async def balance(self, interaction: discord.Interaction):
        """누락된 지급부터 정산한 뒤 본인 잔액을 비공개로 보여 준다."""
        await self.show_account(interaction)

    @nex_group.command(name="송금", description="송금액과 추가 송금세를 확인한 뒤 다른 시민에게 송금합니다.")
    @app_commands.guild_only()
    async def remit(self, interaction: discord.Interaction, target: discord.Member,
                    amount: app_commands.Range[int, 1, 1000000000000], note: str = ""):
        """본인·봇 수신을 거부하고 수신자 계좌와 세금 포함 잔액을 원자적으로 확인한다."""
        await self.prepare_transfer(interaction, target.id, amount, note)

    @nex_group.command(name="거래내역", description="본인의 Nex 거래를 종류별 필터와 페이지로 확인합니다.")
    @app_commands.guild_only()
    async def history(self, interaction: discord.Interaction):
        """최근 300개 본인 거래를 조회자 전용 페이지로 제공한다."""
        await self.show_history(interaction)

    @nex_group.command(name="순위", description="재산 공개에 동의한 시민의 현금 순위를 확인합니다.")
    @app_commands.guild_only()
    async def rankings(self, interaction: discord.Interaction):
        """활성 시민의 현금 잔액 순위를 조회 시점 기준으로 표시한다."""
        self.require_guild(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            active_account(db.cursor(), interaction.user.id)
            rows = db.execute("SELECT user_id,citizen_id,balance FROM citizens WHERE is_active=1 AND wealth_public=1 ORDER BY balance DESC,citizen_id").fetchall()
        await self.send_pages(interaction, "시민 Nex 재산 순위 · 공개 동의자", ["`/nex 공개설정`으로 순위 공개 여부를 변경할 수 있습니다."] + [f"**{index}위** · <@{row['user_id']}> · 시민 {row['citizen_id']:06d}\n{nex(row['balance'])}" for index, row in enumerate(rows, 1)])

    @app_commands.command(name="국고", description="국고 잔액과 입출금 총계를 확인합니다.")
    @app_commands.guild_only()
    async def treasury(self, interaction: discord.Interaction):
        """시민은 국고 총계를 보고 경제 관리자는 상세 장부도 볼 수 있게 한다."""
        self.require_guild(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            admin = self.is_economy_admin(interaction.user)
            if not admin:
                active_account(db.cursor(), interaction.user.id)
            row = db.execute("SELECT * FROM treasury WHERE id=1").fetchone()
            lines = [f"잔액: **{nex(row['balance'])}**\n누적 입금: {nex(row['total_income'])}\n누적 출금: {nex(row['total_expense'])}"]
            if admin:
                rows = db.execute("SELECT * FROM transactions WHERE source_account='treasury' OR destination_account='treasury' ORDER BY id DESC LIMIT 300").fetchall()
                lines += self.transaction_lines(rows)
        await self.send_pages(interaction, "Nexus 국고", lines)

    @app_commands.command(name="재산조회", description="경제 관리자가 시민의 잔액과 거래를 조회합니다.")
    @app_commands.guild_only()
    async def inspect_property(self, interaction: discord.Interaction, target: discord.User):
        """다른 시민의 경제 정보 조회 권한을 검사하고 감사 기록을 남긴다."""
        self.require_admin(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            row = select_one(db.cursor(), "citizens", {"user_id": target.id})
            if not row:
                raise ValueError("해당 사용자의 시민 계좌가 없습니다.")
            rows = db.execute("SELECT * FROM transactions WHERE sender_id=? OR receiver_id=? ORDER BY id DESC LIMIT 100", (target.id, target.id)).fetchall()
            with transaction(db) as cursor:
                audit_change(cursor, interaction.user.id, "Nex 재산 조회", "잔액 및 최근 거래 100건 조회", target.id)
        await self.send_pages(interaction, f"시민 {row['citizen_id']:06d} 재산", [f"잔액 {nex(row['balance'])} · 활성 {bool(row['is_active'])}"] + self.transaction_lines(rows))

    @app_commands.command(name="재산조정", description="국고와 시민 간 Nex를 지급하거나 회수합니다.")
    @app_commands.guild_only()
    @app_commands.choices(direction=[app_commands.Choice(name="국고에서 지급", value="grant"), app_commands.Choice(name="국고로 회수", value="collect")])
    async def adjust(self, interaction: discord.Interaction, target: discord.Member,
                     direction: app_commands.Choice[str], amount: app_commands.Range[int, 1, 1000000000000], reason: str):
        """돈을 임의 복제하지 않고 국고와 시민의 실잔액 범위 안에서 조정한다."""
        self.require_admin(interaction)
        reason = self.safe_note(reason)
        if not reason:
            raise ValueError("조정 사유를 입력하세요.")
        if target.bot:
            raise ValueError("봇의 재산은 조정할 수 없습니다.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            result = adjust_property(db, interaction.user.id, target.id, amount, direction.value, reason, f"adjust:{interaction.id}", int(time.time()))
            settle_pending_allowances(db, int(time.time()))
        await interaction.followup.send(f"{nex(result['amount'])} 조정을 기록했습니다. 조정 직후 대상 잔액: {nex(result['balance'])}", ephemeral=True)

    @app_commands.command(name="국고조정", description="서버 소유자가 국고 Nex를 발행하거나 소각합니다.")
    @app_commands.guild_only()
    @app_commands.choices(direction=[app_commands.Choice(name="발행", value="mint"), app_commands.Choice(name="소각", value="burn")])
    async def issuance(self, interaction: discord.Interaction, direction: app_commands.Choice[str],
                       amount: app_commands.Range[int, 1, 1000000000000], reason: str):
        """왕실의 명시적인 화폐 발행·소각을 감사 장부에 남긴다."""
        self.require_admin(interaction, owner_only=True)
        reason = self.safe_note(reason)
        if not reason:
            raise ValueError("발행·소각 사유를 입력하세요.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            result = treasury_issuance(db, interaction.user.id, amount, direction.value, reason, f"issuance:{interaction.id}", int(time.time()))
            settle_pending_allowances(db, int(time.time()))
            current = account_balance(db.cursor(), "treasury")
        await interaction.followup.send(f"{nex(result['amount'])} {direction.name} 기록 완료. 현재 국고: {nex(current)}", ephemeral=True)

    @app_commands.command(name="경제관리권한", description="서버 소유자가 기존 관리자 역할의 경제 관리 권한을 변경합니다.")
    @app_commands.guild_only()
    async def grant_authority(self, interaction: discord.Interaction, role: discord.Role, enabled: bool):
        """기존 관리자 직급과 처벌 권한을 유지하면서 경제 관리 권한만 변경한다."""
        self.require_admin(interaction, owner_only=True)
        if role.guild.id != interaction.guild_id or role.is_default() or role.managed:
            raise ValueError("이 서버의 일반 관리자 역할을 선택하세요.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            with transaction(db) as cursor:
                if not select_one(cursor, "admin_permissions", {"role_id": role.id}):
                    raise ValueError("먼저 /처벌권한설정으로 관리자 직급과 역할을 등록하세요.")
                update_data(cursor, "admin_permissions", {"can_manage_economy": int(enabled)}, {"role_id": role.id})
                audit_change(cursor, interaction.user.id, "경제 관리 권한 변경", f"역할 {role.id} / {enabled}")
        await interaction.followup.send("경제 관리 권한을 변경했습니다.", ephemeral=True)

    @settings_group.command(name="조회", description="일일 지원금·송금세·반올림·지원금 재원을 확인합니다.")
    async def show_settings(self, interaction: discord.Interaction):
        """경제 정책을 누구나 확인할 수 있도록 비공개 응답으로 제공한다."""
        self.require_guild(interaction)
        rules = policy(db.cursor())
        rounding = {"ceil": "올림", "floor": "내림", "half_up": "반올림"}[rules["rounding"]]
        funding = "신규 발행" if rules["funding"] == "mint" else "국고 지급"
        await interaction.response.send_message(
            f"일일 지원금: {nex(rules['daily_amount'])}\n최초 개설 지급: {nex(rules['initial_balance'])}\n"
            f"송금세: {rules['transfer_tax_bps'] / 100:.2f}% · 송신자 추가 부담\n세금 계산: {rounding}\n"
            f"지원금 재원: {funding}\n금액은 정수 Nex이며 실제 화폐로 환전할 수 없습니다.", ephemeral=True,
        )

    @settings_group.command(name="변경", description="서버 소유자가 누락 지급 정산 후 경제 정책을 변경합니다.")
    @app_commands.choices(key=[
        app_commands.Choice(name="일일 지원금", value="daily_amount"),
        app_commands.Choice(name="최초 계좌 지급", value="initial_balance"),
        app_commands.Choice(name="송금세 기준점 (200=2%)", value="transfer_tax_bps"),
        app_commands.Choice(name="세금 반올림 (올림/내림/반올림)", value="rounding"),
        app_commands.Choice(name="지원금 재원 (발행/국고)", value="funding"),
    ])
    async def change_settings(self, interaction: discord.Interaction, key: app_commands.Choice[str], value: str, reason: str):
        """기존 누락분에는 기존 정책을 적용한 뒤 미래 지급에 쓸 정책만 변경한다."""
        self.require_admin(interaction, owner_only=True)
        reason = self.safe_note(reason)
        if not reason:
            raise ValueError("정책 변경 사유를 입력하세요.")
        value = value.strip()
        if key.value in ("daily_amount", "initial_balance", "transfer_tax_bps"):
            if not value.isascii() or not value.isdecimal():
                raise ValueError("0 이상의 정수를 입력하세요.")
            parsed = int(value)
        elif key.value == "rounding":
            parsed = {"올림": "ceil", "내림": "floor", "반올림": "half_up"}.get(value, value)
        else:
            parsed = {"발행": "mint", "국고": "treasury"}.get(value, value)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            await self.catch_up()
            with transaction(db) as cursor:
                rules = policy(cursor)
                rules[key.value] = parsed
                update_data(cursor, "settings", {"value": json.dumps(rules)}, {"key": POLICY_KEY})
                policy(cursor)
                audit_change(cursor, interaction.user.id, "Nex 정책 변경", f"{key.value}={parsed} / {reason}")
        await interaction.followup.send("정책을 변경했습니다. 이미 발생한 지원금의 금액과 재원은 그대로 유지됩니다.", ephemeral=True)

    @app_commands.command(name="경제상태", description="마지막 정산·다음 지급 예정·미지급 지원금·오류를 확인합니다.")
    @app_commands.guild_only()
    async def status(self, interaction: discord.Interaction):
        """서버 운영자가 날짜별 정산 진행 상태를 비공개로 확인한다."""
        self.require_admin(interaction)
        row = select_one(db.cursor(), "scheduler", {"task_name": "economy.daily"})
        unpaid = db.execute("SELECT COUNT(*),COALESCE(SUM(amount),0) FROM economy_allowance_dues WHERE paid=0").fetchone()
        error = select_one(db.cursor(), "settings", {"key": "economy.worker_error"})
        last = kst_time(row["last_run"]) if row["last_run"] else "아직 처리한 지급일 없음"
        await interaction.response.send_message(
            f"마지막 처리 지급일: {last}\n다음 예정: {kst_time(row['next_run'])}\n"
            f"미지급: {unpaid[0]}건 · {nex(unpaid[1])}\n마지막 정산 오류: {error['value'] if error and error['value'] else '없음'}", ephemeral=True,
        )


async def setup(bot):
    """기존 기능 뒤에 Nex 기초 경제 Cog를 추가한다."""
    await bot.add_cog(Economy(bot))
