"""사용자가 확정한 명령어 이름만 공개하고 기존 경제 처리기를 재사용한다."""

from util.chart_process import chart_image

import asyncio
import time

import discord
from discord import app_commands
from discord.ext import commands

from util.db_setup import db
from util.economy import active_account, nex
from util.economy import settle_pending_allowances
from util.audit_logs import redact_content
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
    citizens = app_commands.Group(name="시민", description="시민 정보와 본인 대시보드를 확인합니다.", guild_only=True)
    regions = app_commands.Group(name="지역", description="행정구역 정보와 통계를 확인합니다.", guild_only=True)
    mailbox = app_commands.Group(name="우편함", description="시민 간 우편을 발송하고 조회합니다.", guild_only=True)
























    products = app_commands.Group(name='상품',description='개인 보유 상품을 확인하고 사용합니다.',guild_only=True)
    @products.command(name='보관함',description='지역별 개인 상품을 확인하고 사용합니다.')
    async def product_inventory(self,interaction:discord.Interaction):
        """기존 시민 상품 보관 원장에 연결한다."""
        await self.bot.get_cog('ArchivedGoods').inventory(interaction)

    @mailbox.command(name="확인", description="받은 우편과 보낸 우편의 배송 상태를 확인합니다.")
    async def mailbox_check(self, interaction: discord.Interaction):
        """본인의 수신 및 발신 우편을 비공개로 조회한다."""
        await self.bot.get_cog('ArchivedGoods').inbox(interaction)


    @mailbox.command(
        name="전송",
        description="다른 시민에게 편지와 Nex 및 아이템을 보냅니다."
    )
    async def mailbox_send(self, interaction: discord.Interaction):
        """수신자 선택과 일반 우편 작성 화면을 연결한다."""
        await self.bot.get_cog('ArchivedGoods').send_mail(interaction)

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
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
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
        await self.bot.get_cog('LegalAdjudication').begin(interaction,user,'warn',reason=reason,message=message)

    @sanctions.command(name="감옥", description="감옥 역할을 부여하고 형기를 저장하며 만료 시 석방합니다.")
    async def imprison(self, interaction: discord.Interaction, user: discord.Member, time: str, reason: str = ""):
        """복합 기간 또는 -1을 받아 영구 형기 처리기에 전달한다."""
        cog = self.bot.get_cog("Prison")
        from util.sentence_time import parse_sentence_time
        await self.bot.get_cog('LegalAdjudication').begin(interaction,user,'prison',parse_sentence_time(time).total_seconds(),
            redact_content(reason,getattr(self.bot.http,'token',None)))

    @sanctions.command(name="처형", description="역할 격리 후 다음 한국 시간 오후 10시에 예약 BAN을 집행합니다.")
    async def execution(self, interaction: discord.Interaction, user: discord.Member, reason: str = ""):
        """확인 화면을 거쳐 영구 보관되는 예약 제재로 연결한다."""
        cog = self.bot.get_cog("Punishments")
        await self.bot.get_cog('LegalAdjudication').begin(interaction,user,'ban',reason=redact_content(reason,getattr(self.bot.http,'token',None)))

    @sanctions.command(name="벌금", description="법률 판단서를 확인해 벌금을 부과하고 부족분은 미납으로 기록합니다.")
    async def fine(self, interaction: discord.Interaction, user: discord.Member,
                   nex: app_commands.Range[int, 1, 1000000000000], reason: str = ""):
        """명세의 필수 대상·Nex와 선택 사유를 벌금 처리기로 전달한다."""
        await self.bot.get_cog('LegalAdjudication').begin(interaction,user,'fine',nex,
            redact_content(reason,getattr(self.bot.http,'token',None)))

    @sanctions.command(name='감형',description='처벌 번호를 직접 입력하거나 자동완성에서 선택해 해당 처벌을 취소합니다.')
    async def reduce(self,interaction:discord.Interaction,처벌:str):
        """대상·종류·수량 인자 없이 선택한 처벌 번호 하나만 취소한다."""
        await self.bot.get_cog('Punishments').cancel_selected(interaction,처벌)

    @reduce.autocomplete('처벌')
    async def sanction_autocomplete(self,interaction:discord.Interaction,current:str):
        """취소 권한이 있는 기록만 자동완성 후보로 제공한다."""
        return self.bot.get_cog('Punishments').cancel_choices(interaction,current)

    @sanctions.command(name='재산몰수',description='확인 후 대상 계좌의 보유 Nex 전액을 몰수합니다.')
    async def confiscation(self,interaction:discord.Interaction,user:discord.Member,reason:str=''):
        """관리자 몰수 권한과 최종 확인을 기존 금융 제재 처리기에 연결한다."""
        await self.bot.get_cog('LegalAdjudication').begin(interaction,user,'confiscate',reason=
            redact_content(reason,getattr(self.bot.http,'token',None)))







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
    async def help(self, interaction: discord.Interaction, 명령어:str|None=None):
        """실제 명령마다 관리자 여부·사용법·인자 설명을 페이지로 제공한다."""
        self.economy().require_guild(interaction)
        from util.command_help import send_help
        await send_help(self.bot,interaction,명령어)

    @app_commands.command(name='봇정보',description='Nexus 봇의 기능 안내와 실행 환경을 확인합니다.')
    @app_commands.guild_only()
    async def information_bot(self,interaction:discord.Interaction):
        """공통 운영 Cog에서 현재 봇 정보를 조회한다."""
        await self.bot.get_cog('System').show_info(interaction)

    @app_commands.command(name='시스템상태',description='운영 상태를 확인합니다. 서버 소유자는 백업·유지보수도 관리할 수 있습니다.')
    @app_commands.guild_only()
    async def system_status(self,interaction:discord.Interaction):
        """일반 상태 조회와 소유자 전용 운영 화면을 구분한다."""
        await self.bot.get_cog('System').show_status(interaction)


async def setup(bot):
    """공식 명령어를 지정된 단일 서버에만 등록한다."""
    await bot.add_cog(OfficialCommands(bot), guild=bot.target_guild)
    audit=bot.get_cog('AuditLogs')
    if audit is not None:
        bot.tree.add_command(audit.logs,guild=bot.target_guild,override=True)
    bot.tree.remove_command('국고',guild=bot.target_guild)
    stock_cog = bot.get_cog('StockMarketCog')
    if stock_cog is not None:
        bot.tree.add_command(stock_cog.stocks,guild=bot.target_guild,override=True)
    work = bot.get_cog('Work')
    if work is not None:
        bot.tree.add_command(work.work,guild=bot.target_guild,override=True)
    quotes=bot.get_cog('Quotes')
    if quotes is not None:
        bot.tree.add_command(quotes.quote,guild=bot.target_guild,override=True)
    content = bot.get_cog('Content')
    if content is not None:
        bot.tree.add_command(content.quests,guild=bot.target_guild,override=True)
    profiles = bot.get_cog('Profiles')
    tickets = bot.get_cog('Tickets')
    builder = bot.get_cog('MessageBuilder')
    if builder is not None:
        bot.tree.add_command(builder.messages,guild=bot.target_guild,override=True)
    events = bot.get_cog('Events')
    if events is not None:
        bot.tree.add_command(events.events,guild=bot.target_guild,override=True)
    if tickets is not None:
        bot.tree.add_command(tickets.report_message_menu,guild=bot.target_guild,override=True)
        bot.tree.add_command(tickets.report_user_menu,guild=bot.target_guild,override=True)
    if profiles is not None:
        bot.tree.add_command(profiles.profiles,guild=bot.target_guild,override=True)
        bot.tree.add_command(profiles.context_menu,guild=bot.target_guild,override=True)
    politics = bot.get_cog('Politics')
    if politics is not None:
        bot.tree.add_command(politics.elections,guild=bot.target_guild,override=True)
        bot.tree.add_command(politics.revolutions,guild=bot.target_guild,override=True)
