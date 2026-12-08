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
from util.election_schedule import KINDS, load_elections, upcoming_schedule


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
    elections = app_commands.Group(name='선거',description='정기 선거 일정을 확인합니다.',guild_only=True)
    parties = app_commands.Group(name='정당',description='정당 창당·소속·대표 권한을 관리합니다.',guild_only=True)
    government = app_commands.Group(name='정부',description='선출직 재직과 사임을 확인합니다.',guild_only=True)

    @elections.command(name='결과',description='마감 이후 공개된 개표·결선·당선 결과를 확인합니다.')
    @app_commands.rename(kind='type')
    @app_commands.choices(kind=[app_commands.Choice(name=label,value=key) for key,label in KINDS.items()])
    async def election_result(self,interaction:discord.Interaction,kind:app_commands.Choice[str]):
        """필수 세 선거 유형을 마감 결과 조회에 전달한다."""
        await self.bot.get_cog('ElectionResults').results(interaction,kind.value)

    @elections.command(name='기록',description='마감된 선거의 공개 집계와 추첨 확정 기록을 확인합니다.')
    async def election_records(self,interaction:discord.Interaction):
        """선택 내용을 제외한 공개 선거 이력만 표시한다."""
        await self.bot.get_cog('ElectionResults').records(interaction)

    @government.command(name='정보',description='선출직 재직자·임기·공석 직무대행을 확인합니다.')
    async def government_info(self,interaction:discord.Interaction):
        """공식 명세의 정부 정보를 기존 선출직 임기에 연결한다."""
        await self.bot.get_cog('ElectionResults').government(interaction)

    @government.command(name='사임',description='현재 본인의 선출직 사임을 확인합니다.')
    async def government_resign(self,interaction:discord.Interaction):
        """본인 확인 버튼을 거쳐 현재 임기만 사임하도록 한다."""
        await self.bot.get_cog('ElectionResults').resign(interaction)

    @parties.command(name='창당',description='이름·색상·소개와 공동 창당자의 동의로 정당을 설립합니다.')
    @app_commands.rename(name='name',color='color')
    async def party_found(self,interaction:discord.Interaction,name:str,color:str):
        """창당비 결제 전에 소개와 공동 창당자 동의 절차를 연다."""
        from cogs.parties import FoundingModal
        from util.parties import party_name,party_color
        cog=self.bot.get_cog('Parties')
        cog.require(interaction)
        name,color=party_name(name),party_color(color)
        await interaction.response.send_modal(FoundingModal(cog,interaction.user.id,name,color))

    @parties.command(name='해산',description='대표가 전체 당원 대상의 24시간 해산 투표를 시작합니다.')
    async def party_dissolve(self,interaction:discord.Interaction):
        """해산을 즉시 집행하지 않고 정당원의 찬반 동의를 받는다."""
        await self.bot.get_cog('Parties').propose(interaction,'dissolve')

    @parties.command(name='가입',description='시민권을 가진 무소속 시민이 정당에 가입합니다.')
    async def party_join(self,interaction:discord.Interaction,name:str):
        """현재 시민권과 중복 소속을 확인하여 정당에 가입한다."""
        await self.bot.get_cog('Parties').member_action(interaction,'join',name)

    @parties.command(name='탈퇴',description='대표가 아닌 정당원이 소속 정당에서 탈퇴합니다.')
    async def party_leave(self,interaction:discord.Interaction):
        """대표는 양도 후 탈퇴하도록 하여 대표 공백을 방지한다."""
        await self.bot.get_cog('Parties').member_action(interaction,'leave')

    @parties.command(name='대시보드',description='내 정당 정보·당원·재산과 대표 관리 화면을 엽니다.')
    async def party_dashboard(self,interaction:discord.Interaction):
        """실제 소속 정당의 대시보드만 연결한다."""
        await self.bot.get_cog('Parties').dashboard(interaction)

    @parties.command(name='순위',description='운영 중인 정당의 당원 수 순위를 확인합니다.')
    async def party_ranking(self,interaction:discord.Interaction):
        """당원 수가 같은 정당은 고유 ID 순서로 일관되게 표시한다."""
        self.economy().require_guild(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        rows=db.execute('SELECT p.id,p.name,count(m.user_id) AS members FROM parties p LEFT JOIN party_members m ON m.party_id=p.id WHERE p.is_active=1 GROUP BY p.id ORDER BY members DESC,p.id').fetchall()
        from cogs.parties import safe
        await self.economy().send_pages(interaction,'🏛️ 정당 당원 수 순위',[f'**{index}위** · {safe(row["name"])} · {row["members"]}명' for index,row in enumerate(rows,1)])

    @parties.command(name='추방',description='대표가 같은 정당의 당원을 추방합니다.')
    @app_commands.rename(user='user')
    async def party_kick(self,interaction:discord.Interaction,user:discord.Member):
        """대표 본인과 다른 정당원은 추방하지 않는다."""
        await self.bot.get_cog('Parties').member_action(interaction,'kick',target=user.id)

    @parties.command(name='초대',description='대표가 시민에게 동의가 필요한 정당 초대 우편을 보냅니다.')
    @app_commands.rename(user='user',message='message')
    async def party_invite(self,interaction:discord.Interaction,user:discord.Member,message:str):
        """초대 메시지와 수락·거절 버튼을 기존 우편함에 보관한다."""
        await self.bot.get_cog('Parties').propose(interaction,'invite',user.id,message)

    @parties.command(name='수정',description='대표가 정당 이름·색상을 수정합니다. 이름 변경은 유료입니다.')
    async def party_edit(self,interaction:discord.Interaction,name:str=None,color:str=None):
        """선택 인자를 유지하며 이름 변경 비용과 재변경 간격을 검사한다."""
        from util.parties import edit_party
        cog=self.bot.get_cog('Parties')
        cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await cog.citizen(interaction.user.id)
        if name is None and color is None:
            raise ValueError('변경할 이름 또는 색상을 입력하세요. 소개는 대시보드에서 변경합니다.')
        async with cog.lock:
            edit_party(db,interaction.user.id,name,color,None,f'party-edit:{interaction.id}',int(time.time()),cog.rules())
        await interaction.followup.send('정당 정보를 수정했습니다. 실제 이름이 변경된 경우에만 변경비가 소각됩니다.' if name is not None else '정당 색상을 수정했습니다.',ephemeral=True)

    @parties.command(name='기부',description='내 개인 Nex를 소속 정당 계좌로 이전합니다.')
    @app_commands.rename(amount='nex')
    async def party_donate(self,interaction:discord.Interaction,amount:int):
        """기부금을 신규 발행하지 않고 개인·정당 잔액을 함께 갱신한다."""
        from util.parties import donate_party
        cog=self.bot.get_cog('Parties')
        cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await cog.citizen(interaction.user.id)
        async with cog.lock:
            result=donate_party(db,interaction.user.id,amount,f'party-donate:{interaction.id}',int(time.time()))
        await interaction.followup.send(f'정당에 {result["amount"]:,} Nex를 기부했습니다.',ephemeral=True)

    @elections.command(name='일정',description='직책별 정기 선거의 한국 시간 일정을 확인합니다.')
    @app_commands.rename(kind='type')
    @app_commands.choices(kind=[app_commands.Choice(name=label,value=value) for value,label in KINDS.items()])
    async def election_schedule(self,interaction:discord.Interaction,kind:app_commands.Choice[str]):
        """저장된 정기·보궐·재선거 및 실제 결선 일정을 조회한다."""
        self.economy().require_guild(interaction)
        config = load_elections()
        schedule = upcoming_schedule(int(time.time()),config)
        current_election=None
        if self.bot.get_cog('ElectionCandidates'):
            from util.election_candidates import ensure_elections,select_contest
            import json
            cycle=ensure_elections(db,int(time.time()),config)
            row=db.execute('SELECT schedule_json FROM elections WHERE cycle_key=? AND election_type=? ORDER BY id LIMIT 1',(cycle,kind.value)).fetchone()
            citizen=db.execute('SELECT is_active FROM citizens WHERE user_id=?',(interaction.user.id,)).fetchone()
            if citizen and citizen[0]:
                row=select_contest(db,kind.value,interaction.user.id,int(time.time()),config,purpose='active')
            if row:
                schedule=json.loads(row['schedule_json'])
                current_election=row
        labels = [('선거 공고','notice'),('후보 등록 시작','registration_start'),('후보 마감·선거운동 시작','registration_end'),
                  ('공약 발표·토론회 날짜','debate'),('선거운동 종료','campaign_end'),('투표 시작','vote_start'),('투표 종료','vote_end'),
                  ('개표 발표','result'),('정규 임기 시작','term_start'),('정규 임기 종료','term_end')]
        embed = discord.Embed(title=f'🗳️ {KINDS[kind.value]} 정기 선거 일정',
                              description='모든 시각은 KST 기준입니다. 토론회 날짜의 세부 시작 시각은 별도 공지합니다.',color=0x3498DB)
        for label,key in labels:
            style = 'D' if key == 'debate' else 'F'
            embed.add_field(name=label,value=f"<t:{schedule[key]}:{style}>",inline=False)
        if current_election is not None and 'name' in current_election.keys():
            embed.title=f'🗳️ {current_election["name"]} 일정'
        if current_election is not None and 'runoff_end' in current_election.keys() and current_election['status']=='runoff':
            embed.add_field(name='실제 진행 중 결선',value=f'<t:{current_election["runoff_start"]}:F> ~ <t:{current_election["runoff_end"]}:F>\n추가 선거운동 없음',inline=False)
        embed.set_footer(text='Nexus | 저장된 현재 선거 일정 · 세부 진행은 /선거 정보')
        await interaction.response.send_message(embed=embed,ephemeral=True)

    @elections.command(name='출마',description='후보 자격과 등록비 분담·러닝메이트 동의를 확인하고 등록합니다.')
    @app_commands.rename(kind='type')
    @app_commands.choices(kind=[app_commands.Choice(name=label,value=value) for value,label in KINDS.items()])
    async def election_register(self,interaction:discord.Interaction,kind:app_commands.Choice[str]):
        """공식 유형 인자만 받고 세부 입력은 모달·선택 화면으로 연결한다."""
        await self.bot.get_cog('ElectionCandidates').begin(interaction,kind.value)

    @elections.command(name='정보',description='현재 선거 단계·저장 일정·중단 검토·공지 전달 상태를 확인합니다.')
    @app_commands.rename(kind='type')
    @app_commands.choices(kind=[app_commands.Choice(name=label,value=value) for value,label in KINDS.items()])
    async def election_info(self,interaction:discord.Interaction,kind:app_commands.Choice[str]):
        """공개 일정 정보만 보여주고 소유자에게 기존 명세의 일정 검토 화면을 제공한다."""
        await self.bot.get_cog('ElectionRuntime').info(interaction,kind.value)

    @elections.command(name='사퇴',description='등록비 미반환을 확인한 뒤 후보 조 전체를 사퇴합니다.')
    @app_commands.rename(kind='type')
    @app_commands.choices(kind=[app_commands.Choice(name=label,value=value) for value,label in KINDS.items()])
    async def election_withdraw(self,interaction:discord.Interaction,kind:app_commands.Choice[str]):
        """주후보와 러닝메이트 모두 자신의 조 사퇴 확인 화면을 열 수 있다."""
        await self.bot.get_cog('ElectionCandidates').withdraw(interaction,kind.value)

    @elections.command(name='후보자',description='선거별 후보 기호·정당·러닝메이트와 공동 공약을 조회합니다.')
    @app_commands.rename(kind='type')
    @app_commands.choices(kind=[app_commands.Choice(name=label,value=value) for value,label in KINDS.items()])
    async def election_candidates(self,interaction:discord.Interaction,kind:app_commands.Choice[str]):
        """투표 집계나 비공개 선택을 포함하지 않는 후보 소개만 표시한다."""
        await self.bot.get_cog('ElectionCandidates').candidates(interaction,kind.value)

    @elections.command(name='공약',description='후보 조의 공약을 한국 날짜 기준 하루 한 번 제출·수정합니다.')
    @app_commands.rename(kind='type',message='message')
    @app_commands.choices(kind=[app_commands.Choice(name=label,value=value) for value,label in KINDS.items()])
    async def election_pledges(self,interaction:discord.Interaction,kind:app_commands.Choice[str],message:str):
        """명세의 필수 공약 메시지를 기존 후보 공약·수정 이력에 저장한다."""
        await self.bot.get_cog('ElectionCandidates').pledge(interaction,kind.value,message)

    @elections.command(name='투표',description='후보 고유 ID를 확인한 뒤 비공개 최종 확인으로 투표합니다.')
    @app_commands.rename(kind='type',candidate='id')
    @app_commands.choices(kind=[app_commands.Choice(name=label,value=value) for value,label in KINDS.items()])
    async def election_vote(self,interaction:discord.Interaction,kind:app_commands.Choice[str],candidate:int):
        """필수 인자를 유지하되 즉시 접수하지 않고 선택 정보를 비공개 처리기로만 전달한다."""
        cog=self.bot.get_cog('ElectionVoting')
        try:
            await cog.command_vote(interaction,kind.value,candidate)
        except Exception as error:
            await cog.private_error(interaction,error)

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
    bot.tree.remove_command('국고',guild=bot.target_guild)
