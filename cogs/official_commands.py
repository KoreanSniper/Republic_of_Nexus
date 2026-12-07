"""사용자가 확정한 명령어 이름만 공개하고 기존 경제 처리기를 재사용한다."""

from util.chart_process import chart_image

import asyncio
import time

import discord
from discord import app_commands
from discord.ext import commands

from util.db_setup import db
from util.economy import active_account, nex
from util.economy import settle_pending_allowances, treasury_issuance
from util.audit_logs import redact_content
from util.treasury import pay_from_treasury, treasury_series
from util.tickets import ticket_staff


class OfficialCommands(commands.Cog):
    """공식 명세 중 기존 동작으로 연결할 수 있는 명령어만 등록한다."""

    @app_commands.command(name='출석체크', description='오늘 출석하고 연속 출석 보상을 받습니다.')
    @app_commands.guild_only()
    async def attendance_check(self, interaction: discord.Interaction):
        """정식 출석 명령어를 공통 처리기로 전달한다."""
        await self.bot.get_cog('Attendance').attend(interaction)

    @app_commands.command(name='출첵', description='출석체크와 동일하게 오늘 출석을 처리합니다.')
    @app_commands.guild_only()
    async def attendance_alias(self, interaction: discord.Interaction):
        """축약 출석 명령어도 같은 날짜 기록과 보상 처리기를 사용한다."""
        await self.bot.get_cog('Attendance').attend(interaction)

    @app_commands.command(name='출석복구', description='최근 미출석을 최대 3일 선택해 비용 확인 후 복구합니다.')
    @app_commands.guild_only()
    async def attendance_repair(self, interaction: discord.Interaction):
        """복구 날짜와 비용을 확인하는 비공개 화면을 연다."""
        await self.bot.get_cog('Attendance').repair(interaction)

    accounts = app_commands.Group(name="계좌", description="개인 Nex 계좌를 이용합니다.", guild_only=True)
    sanctions = app_commands.Group(name="제재", description="권한에 따라 시민을 제재합니다.", guild_only=True)
    treasury = app_commands.Group(name="국고", description="국고의 화폐를 관리합니다.", guild_only=True)
    citizens = app_commands.Group(name="시민", description="시민 정보와 본인 대시보드를 확인합니다.", guild_only=True)
    regions = app_commands.Group(name="지역", description="행정구역 정보와 통계를 확인합니다.", guild_only=True)
    mailbox = app_commands.Group(name="우편함", description="본인의 보관된 우편을 확인합니다.", guild_only=True)

    products = app_commands.Group(name='상품',description='개인 보유 상품을 확인하고 사용합니다.',guild_only=True)
    @products.command(name='보관함',description='지역별 개인 상품을 확인하고 사용합니다.')
    async def product_inventory(self,interaction:discord.Interaction):
        """기존 시민 상품 보관 원장에 연결한다."""
        await self.bot.get_cog('ArchivedGoods').inventory(interaction)

    @mailbox.command(name="확인", description="본인의 보관된 우편 기록을 확인합니다.")
    async def mailbox_check(self, interaction: discord.Interaction):
        """별도 인자 없이 보관 우편을 비공개로 조회한다."""
        await self.bot.get_cog('ArchivedGoods').inbox(interaction)

    @regions.command(name="정보", description="본인의 등록 거주지 정보를 확인합니다.")
    async def region_info(self, interaction: discord.Interaction):
        """본인 거주지 조회를 기존 지역 처리기로 전달한다."""
        await self.bot.get_cog('Regions').info(interaction)

    @regions.command(name="목록", description="모든 지역의 번호와 재적 시민 수를 확인합니다.")
    async def region_list(self, interaction: discord.Interaction):
        """전체 지역 목록을 페이지로 표시한다."""
        await self.bot.get_cog('Regions').listing(interaction)

    @regions.command(name="인구", description="선택한 지역의 재적 시민 수를 확인합니다. 생략하면 본인 거주지입니다.")
    async def region_population(self, interaction: discord.Interaction, name: str = None):
        """선택 지역 인구를 조회하며 명세의 선택 인자를 유지한다."""
        await self.bot.get_cog('Regions').population(interaction, name)

    @region_population.autocomplete('name')
    async def region_autocomplete(self, interaction: discord.Interaction, current: str):
        """DB 지역 이름과 번호를 자동완성으로 제공한다."""
        return await self.bot.get_cog('Regions').autocomplete(interaction, current)

    @regions.command(name="지도", description="본인의 등록 거주지 지도를 확인합니다.")
    async def region_map(self, interaction: discord.Interaction):
        """기존 지도 파일을 첨부하여 표시한다."""
        await self.bot.get_cog('Regions').map(interaction)

    @regions.command(name="순위", description="지역별 재적 시민 수와 총재산 순위를 함께 확인합니다.")
    async def region_ranking(self, interaction: discord.Interaction):
        """사용자가 확정한 두 순위를 하나의 명령에서 표시한다."""
        await self.bot.get_cog('Regions').ranking(interaction)

    @citizens.command(name="정보", description="시민의 공개 등록 정보를 확인합니다.")
    async def citizen_info(self, interaction: discord.Interaction, user: discord.Member = None):
        """선택한 시민의 공개 정보만 기존 시민 처리기로 조회한다."""
        await self.bot.get_cog("Citizens").show(interaction, user or interaction.user)

    @citizens.command(name="주민등록증", description="본인의 가상 주민등록증을 확인합니다.")
    async def citizen_card(self, interaction: discord.Interaction):
        """본인의 시민 등록 정보를 주민등록증 임베드로 표시한다."""
        await self.bot.get_cog("Citizens").show(interaction, interaction.user, card=True)

    @citizens.command(name="대시보드", description="주민등록·계좌·주식·처벌 내역을 비공개로 확인합니다.")
    async def citizen_dashboard(self, interaction: discord.Interaction):
        """본인의 분야별 정보 선택 화면을 연다."""
        await self.bot.get_cog("Citizens").dashboard(interaction)

    def __init__(self, bot):
        """공개 명령어와 실제 경제 처리 Cog를 분리한다."""
        self.bot = bot

    def economy(self):
        """DB나 재산을 새로 만들지 않고 기존 경제 처리기를 가져온다."""
        cog = self.bot.get_cog("Economy")
        if cog is None:
            raise ValueError("경제 처리기를 사용할 수 없습니다.")
        return cog

    @app_commands.command(name="청소", description="지정 관리자와 국왕이 현재 채널의 최근 메시지 1~100개를 삭제합니다.")
    @app_commands.guild_only()
    @app_commands.rename(count="개수")
    async def cleanup(self, interaction: discord.Interaction, count: app_commands.Range[int, 1, 100]):
        """현재 채널만 정리하며 대상 수와 실제 삭제 결과를 관리자 감사에 남긴다."""
        roles = [int(value) for value in self.bot.public_config.get("TICKET_ADMIN_ROLE_IDS", [])]
        if interaction.guild_id != self.bot.target_guild.id or not isinstance(interaction.user, discord.Member) or not ticket_staff(interaction.user, roles):
            raise ValueError("지정 관리자와 국왕만 청소할 수 있습니다.")
        if not 1 <= count <= 100 or not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
            raise ValueError("텍스트 채널에서 1~100개를 지정해주세요.")
        permissions = interaction.channel.permissions_for(interaction.guild.me)
        if not permissions.manage_messages or not permissions.read_message_history or not permissions.view_channel:
            raise ValueError("봇에 메시지 관리·채널 보기·기록 읽기 권한이 필요합니다.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        from util.moderation import audit_change, log_result, transaction
        with transaction(db) as cursor:
            previous = cursor.execute("SELECT * FROM message_cleanup_requests WHERE request_id=?", (interaction.id,)).fetchone()
            if previous is None:
                cursor.execute("INSERT INTO message_cleanup_requests VALUES (?,?,?,?,?,'pending',NULL,?)",
                               (interaction.id,interaction.guild_id,interaction.channel_id,interaction.user.id,count,int(time.time())))
        if previous is not None:
            await interaction.followup.send("이미 처리했거나 결과 확인이 필요한 청소 요청입니다. 추가 삭제하지 않았습니다.", ephemeral=True)
            return
        try:
            deleted = await interaction.channel.purge(limit=count, reason=f"Nexus 청소 · 실행자 {interaction.user.id}")
        except discord.HTTPException as error:
            with transaction(db) as cursor:
                cursor.execute("UPDATE message_cleanup_requests SET status='failed' WHERE request_id=?", (interaction.id,))
                log_result(cursor, "메시지 청소", "failed", f"채널 {interaction.channel_id} · 요청 {count}개 · 일부 삭제 가능 · {type(error).__name__}", actor_id=interaction.user.id)
            raise ValueError("청소 도중 실패했습니다. 일부 메시지는 이미 삭제되었을 수 있습니다. 봇 권한과 로그를 확인해주세요.") from error
        with transaction(db) as cursor:
            cursor.execute("UPDATE message_cleanup_requests SET status='success',deleted=? WHERE request_id=?", (len(deleted),interaction.id))
            audit_change(cursor, interaction.user.id, "메시지 청소", f"채널 {interaction.channel_id} · 요청 {count}개 · 삭제 {len(deleted)}개")
        await interaction.followup.send(f"이 채널의 최근 메시지 {len(deleted)}개를 삭제했습니다.", ephemeral=True)

    async def cog_app_command_error(self, interaction, error):
        """기존 경제 오류 처리기를 재사용하여 실패를 비공개로 안내한다."""
        await self.economy().cog_app_command_error(interaction, error)

    @sanctions.command(name="경고", description="집행자가 작성한 경고 메시지를 대상에게 임베드 DM으로 보냅니다.")
    async def warn(self, interaction: discord.Interaction, user: discord.Member, message: str, reason: str = ""):
        """필수 경고문과 선택 사유를 구분해 기존 처벌 기록·권한·중복 방지에 연결한다."""
        cog = self.bot.get_cog("Punishments")
        if cog is None:
            raise ValueError("제재 처리기를 사용할 수 없습니다.")
        token = getattr(self.bot.http, "token", None)
        message = redact_content(message, token)
        reason = redact_content(reason, token)
        await cog.execute_punishment(interaction, user.id, "warn", reason, warning_message=message)

    @sanctions.command(name="감옥", description="감옥 역할을 부여하고 형기를 저장하며 만료 시 석방합니다.")
    async def imprison(self, interaction: discord.Interaction, user: discord.Member, time: str, reason: str = ""):
        """복합 기간 또는 -1을 받아 영구 형기 처리기에 전달한다."""
        cog = self.bot.get_cog("Prison")
        await cog.imprison(interaction, user, time, redact_content(reason, getattr(self.bot.http, "token", None)))

    @sanctions.command(name="처형", description="역할 격리 후 다음 한국 시간 오후 10시에 예약 BAN을 집행합니다.")
    async def execution(self, interaction: discord.Interaction, user: discord.Member, reason: str = ""):
        """확인 화면을 거쳐 영구 보관되는 예약 제재로 연결한다."""
        cog = self.bot.get_cog("Punishments")
        await cog.ban.callback(cog, interaction, user, redact_content(reason, getattr(self.bot.http, "token", None)))

    @sanctions.command(name="벌금", description="시민에게 벌금을 부과하고 가능한 금액을 징수하여 국고에 귀속합니다.")
    async def fine(self, interaction: discord.Interaction, user: discord.Member,
                   nex: app_commands.Range[int, 1, 1000000000000], reason: str = ""):
        """명세의 필수 대상·Nex와 선택 사유를 벌금 처리기로 전달한다."""
        await self.bot.get_cog("Fines").levy(interaction, user, nex,
                                             redact_content(reason, getattr(self.bot.http, "token", None)))

    @sanctions.command(name="감형", description="오래된 제재부터 감형하고 Count 생략 시 해당 종류 전체를 해제합니다.")
    @app_commands.rename(kind="type")
    @app_commands.choices(kind=[app_commands.Choice(name="경고", value="warn"), app_commands.Choice(name="벌금", value="fine"), app_commands.Choice(name="감옥", value="timeout")])
    async def reduce(self, interaction: discord.Interaction, user: discord.Member, kind: app_commands.Choice[str], count: str | None = None):
        """필수 User·Type과 종류별로 해석하는 선택 Count를 기존 제재에 적용한다."""
        await self.bot.get_cog("Prison").reduce(interaction, user, kind.value, count)

    @treasury.command(name="조정", description="서버 소유자가 양수 Nex를 신규 발행하거나 음수 Nex를 소각합니다.")
    async def adjust_treasury(self, interaction: discord.Interaction,
                              nex: app_commands.Range[int, -1000000000000, 1000000000000]):
        """명세의 부호 있는 금액만 받고 기존 왕실 권한·발행 소각·감사 거래를 재사용한다."""
        cog = self.economy()
        cog.require_admin(interaction, owner_only=True)
        if nex == 0:
            raise ValueError("발행은 양수, 소각은 음수 Nex로 입력하세요. 0은 처리하지 않습니다.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        direction = "mint" if nex > 0 else "burn"
        async with cog.lock:
            await cog.catch_up()
            result = treasury_issuance(db, interaction.user.id, abs(nex), direction,
                                       f"/국고 조정 {nex:+d}", f"issuance:{interaction.id}", int(time.time()))
            settle_pending_allowances(db, int(time.time()))
            current = db.execute("SELECT balance FROM treasury WHERE id=1").fetchone()[0]
        await interaction.followup.send(
            f"{result['amount']:,} Nex {'신규 발행' if nex > 0 else '소각'}을 기록했습니다.\n현재 국고: {current:,} Nex",
            ephemeral=True,
        )

    def require_treasury_reader(self, interaction, detailed=False):
        """기존 정책대로 시민은 국고 총계, 경제 관리자는 상세 장부를 조회하게 한다."""
        cog = self.economy()
        cog.require_guild(interaction)
        if detailed:
            cog.require_admin(interaction)
        elif not cog.is_economy_admin(interaction.user):
            active_account(db.cursor(), interaction.user.id)
        return cog

    @treasury.command(name="지급", description="서버 소유자가 국고에서 시민에게 Nex를 지급합니다. 신규 발행하지 않습니다.")
    async def pay_treasury(self, interaction: discord.Interaction, user: discord.Member,
                           nex: app_commands.Range[int, 1, 1000000000000], reason: str):
        """국고 재원 안에서만 시민에게 지급하고 사유·실행자·지출 거래를 기록한다."""
        cog = self.economy()
        cog.require_admin(interaction, owner_only=True)
        reason = cog.safe_note(reason)
        if not reason:
            raise ValueError("국고 지급 사유를 입력하세요.")
        if user.bot:
            raise ValueError("봇에게 국고를 지급할 수 없습니다.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with cog.lock:
            await cog.catch_up()
            await interaction.guild.fetch_member(user.id)
            result = pay_from_treasury(db, interaction.user.id, user.id, nex, reason,
                                       f"treasury-payment:{interaction.id}", int(time.time()))
            treasury_balance = db.execute("SELECT balance FROM treasury WHERE id=1").fetchone()[0]
        embed = discord.Embed(title="🏦 국고 지급 완료", color=0x2ECC71,
                              description=f"지급 대상: <@{user.id}>\n지급액: {result['amount']:,} Nex\n"
                              f"국고 잔액: {treasury_balance:,} Nex\n총 화폐량은 변하지 않습니다.")
        embed.add_field(name="사유", value=discord.utils.escape_markdown(discord.utils.escape_mentions(reason)), inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @treasury.command(name="잔액", description="국고 잔액과 누적 입출금 총계를 확인합니다.")
    async def treasury_balance(self, interaction: discord.Interaction):
        """시민과 경제 관리자가 기존 국고 계좌 총계를 비공개로 조회한다."""
        cog = self.require_treasury_reader(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with cog.lock:
            await cog.catch_up()
            row = db.execute("SELECT * FROM treasury WHERE id=1").fetchone()
        embed = discord.Embed(title="🏦 Nexus 국고 잔액", color=0xD4AF37,
                              description=f"현재 잔액: **{row['balance']:,} Nex**\n누적 입금: {row['total_income']:,} Nex\n누적 지출: {row['total_expense']:,} Nex")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @treasury.command(name="내역", description="경제 관리자가 국고 입출금과 지출 사유를 확인합니다.")
    async def treasury_history(self, interaction: discord.Interaction):
        """기존 상세 장부 권한을 유지하여 국고 지급·징수·발행·소각을 구분한다."""
        cog = self.require_treasury_reader(interaction, detailed=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with cog.lock:
            await cog.catch_up()
            rows = db.execute("SELECT * FROM transactions WHERE source_account='treasury' OR destination_account='treasury' ORDER BY id DESC LIMIT 300").fetchall()
        await cog.send_pages(interaction, "국고 입출금 내역 · 최근 300건", cog.transaction_lines(rows))

    @treasury.command(name="그래프", description="최근 30일의 국고 잔액 추이를 확인합니다.")
    async def treasury_graph(self, interaction: discord.Interaction):
        """실제 입출금 기록으로 복원한 국고 잔액을 한국 날짜 기준 PNG로 보여 준다."""
        cog = self.require_treasury_reader(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with cog.lock:
            await cog.catch_up()
            points = treasury_series(db.cursor(), int(time.time()))
        output = await chart_image('treasury', points)
        file = discord.File(output, filename="treasury-30d.png")
        try:
            embed = discord.Embed(title="국고 그래프 · 최근 30일", color=0xD4AF37,
                                  description="한국 날짜별 마감 잔액을 기록된 국고 입출금에서 복원했습니다. 오늘은 현재 잔액입니다.")
            embed.set_image(url="attachment://treasury-30d.png")
            embed.set_footer(text="출처 계좌가 없는 과거 거래는 제외 · 기록 기준 복원")
            await interaction.followup.send(embed=embed, file=file, ephemeral=True)
        finally:
            file.close()
            output.close()

    @accounts.command(name="잔액", description="본인의 Nex 잔액을 확인합니다.")
    async def balance(self, interaction: discord.Interaction):
        """기존 계좌 조회 화면을 사용하여 개인 잔액을 표시한다."""
        await self.economy().show_account(interaction)

    @accounts.command(name="송금", description="다른 시민에게 Nex를 송금합니다.")
    async def transfer(self, interaction: discord.Interaction, user: discord.Member,
                       nex: app_commands.Range[int, 1, 1000000000000]):
        """명세의 필수 대상과 금액만 받아 기존 송금 확인 처리기로 전달한다."""
        await self.economy().prepare_transfer(interaction, user.id, nex, "")

    @accounts.command(name="내역", description="본인의 Nex 거래 내역을 확인합니다.")
    async def history(self, interaction: discord.Interaction):
        """기존 비공개 거래 조회와 종류 필터를 재사용한다."""
        await self.economy().show_history(interaction)

    @accounts.command(name="정보", description="본인의 계좌 정보와 가상 자산을 확인합니다.")
    async def information(self, interaction: discord.Interaction):
        """기존 개인 계좌 정보 화면으로 연결한다."""
        await self.economy().show_account(interaction)

    @accounts.command(name="순위", description="지역 또는 공화국의 공개 동의자 재산 순위를 확인합니다.")
    @app_commands.choices(scope=[app_commands.Choice(name="지역", value="지역"), app_commands.Choice(name="공화국", value="공화국")])
    async def ranking(self, interaction: discord.Interaction, scope: app_commands.Choice[str] | None = None):
        """기존 공개 동의·현금 정렬을 유지하고 지역 선택 시 본인 거주지로 제한한다."""
        cog = self.economy()
        cog.require_guild(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with cog.lock:
            await cog.catch_up()
            account = active_account(db.cursor(), interaction.user.id)
            region = scope is not None and scope.value == "지역"
            query = "SELECT user_id,citizen_id,balance FROM citizens WHERE is_active=1 AND wealth_public=1"
            parameters = ()
            if region:
                query += " AND department=?"
                parameters = (account["department"],)
            rows = db.execute(query + " ORDER BY balance DESC,citizen_id", parameters).fetchall()
        lines = [f"**{index}위** · <@{row['user_id']}> · 시민 {row['citizen_id']:06d}\n{nex(row['balance'])}"
                 for index, row in enumerate(rows, 1)]
        await cog.send_pages(interaction, f"{'지역' if region else '공화국'} 계좌 순위 · 기존 공개 동의자", lines)

    @app_commands.command(name="도움말", description="현재 사용할 수 있는 공식 명령어를 확인합니다.")
    @app_commands.guild_only()
    async def help(self, interaction: discord.Interaction):
        """미구현 명령을 사용 가능하다고 안내하지 않고 등록된 공식 명령만 나열한다."""
        self.economy().require_guild(interaction)
        lines = []
        for command in self.bot.tree.get_commands(guild=self.bot.target_guild):
            if isinstance(command, app_commands.Group):
                for child in command.walk_commands():
                    if isinstance(child, app_commands.Command):
                        lines.append(f"`/{child.qualified_name}` · {child.description}")
            else:
                lines.append(f"`/{command.name}` · {command.description}")
        await interaction.response.send_message(
            embed=discord.Embed(title="공식 명령어 도움말", description="\n".join(lines), color=0xD4AF37), ephemeral=True,
        )


async def setup(bot):
    """공식 명령어를 지정된 단일 서버에만 등록한다."""
    await bot.add_cog(OfficialCommands(bot), guild=bot.target_guild)
