"""민원·신고 접수 메뉴와 비공개 대화 채널·삭제 예약을 관리한다."""

import asyncio
import json
import logging
import sqlite3
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from util.civic_runtime import ensure_panel
from util.tickets import (intake_embed, migrate_tickets, ticket_config, ticket_embed,
                          ticket_overwrites, ticket_staff,require_ticket_creation_permissions)

LOGGER = logging.getLogger(__name__)


class TicketOperationError(RuntimeError):
    """접수 실패 단계와 원래 예외를 기록하되 신고 내용을 공개하지 않는다."""

    def __init__(self,stage,original):
        """원래 오류를 변경하지 않고 진단에 필요한 단계만 보관한다."""
        self.stage,self.original=stage,original
        super().__init__(stage)


def ticket_error_summary(error):
    """DB와 운영 로그에 저장할 비식별 진단 요약을 만든다."""
    original=getattr(error,'original',error)
    stage=getattr(error,'stage','민원·신고 접수')
    return f'{stage} · {type(original).__name__} · HTTP {getattr(original,"status","-")} · 코드 {getattr(original,"code","-")}'


class ReportModal(discord.ui.Modal):
    """우클릭으로 선택한 대상을 고정하고 신고 사유를 입력받는다."""

    def __init__(self,cog,interaction,target):
        """신고자·대상·요청 번호를 입력값과 별도로 보관한다."""
        super().__init__(title='메시지 신고' if target['source']=='message' else '사용자 신고',timeout=600)
        self.cog,self.user,self.guild,self.request=cog,interaction.user.id,interaction.guild_id,str(interaction.id)
        self.target=dict(target)
        self.kind=discord.ui.TextInput(label='신고 유형',placeholder='예: 채팅 규칙 위반, 욕설 및 비방, 사기 및 부정 거래',max_length=90)
        self.description=discord.ui.TextInput(label='신고 설명',placeholder='발생한 일과 신고 이유를 자세히 적어주세요.',style=discord.TextStyle.paragraph,max_length=1500)
        self.evidence=discord.ui.TextInput(label='추가 증거·참고 자료 (선택)',placeholder='관련 메시지 링크 등. 스크린샷은 접수 후 전용 채널에 올릴 수 있습니다.',style=discord.TextStyle.paragraph,max_length=800,required=False)
        self.add_item(self.kind);self.add_item(self.description);self.add_item(self.evidence)

    async def on_submit(self,interaction):
        """대상 위조나 다른 사용자의 제출을 막고 기존 접수 흐름에 연결한다."""
        if interaction.user.id!=self.user or interaction.guild_id!=self.guild:
            raise ValueError('신고 창을 연 사용자만 접수할 수 있습니다.')
        await self.cog.submit_report(interaction,self.request,self.target,str(self.kind),str(self.description),str(self.evidence))

    async def on_error(self,interaction,error):
        """처리 실패를 신고자에게만 안내하고 내부 예외는 운영 로그에 남긴다."""
        if not isinstance(error,ValueError):LOGGER.error('우클릭 신고 접수 실패',exc_info=(type(error),error,error.__traceback__))
        await explain(interaction,error)


class TicketKinds(discord.ui.Select):
    """사용자가 지정한 종류만 표시하는 재시작 가능한 접수 선택 메뉴다."""

    def __init__(self, cog):
        """공개 설정의 종류와 안정된 value를 메뉴에 연결한다."""
        self.cog = cog
        super().__init__(placeholder="민원·신고 종류를 선택하세요", custom_id="nexus:tickets:intake",
            options=[discord.SelectOption(label=f"{item['kind']} · {item['name']}", value=item["value"])
                     for item in cog.config["types"]])

    async def callback(self, interaction):
        """선택한 종류의 비공개 대화 채널을 생성한다."""
        await self.cog.create_ticket(interaction, self.values[0])


class IntakeView(discord.ui.View):
    """고정된 선택 메뉴 ID를 로그인 전에 등록한다."""

    def __init__(self, cog):
        """목록이 있을 때만 접수 메뉴를 구성한다."""
        super().__init__(timeout=None)
        if cog.config["types"]:
            self.add_item(TicketKinds(cog))

    async def on_error(self, interaction, error, item):
        """접수 실패를 공개 정보 노출 없이 안내한다."""
        await explain(interaction, error)


class DeleteTicketView(discord.ui.View):
    """채널 기록과 실행자 권한을 매번 검사하는 영구 삭제 버튼이다."""

    def __init__(self, cog, disabled=False):
        """고정 버튼 ID를 연결하고 예약 화면에서는 버튼을 비활성화한다."""
        super().__init__(timeout=None)
        self.cog = cog
        self.delete.disabled = disabled

    @discord.ui.button(label="채널 삭제", style=discord.ButtonStyle.danger, custom_id="nexus:tickets:delete")
    async def delete(self, interaction, button):
        """관리자·국왕의 요청만 10초 삭제 예약으로 저장한다."""
        await self.cog.schedule_delete(interaction)

    async def on_error(self, interaction, error, item):
        """삭제 실패를 비공개로 안내한다."""
        await explain(interaction, error)


async def explain(interaction, error):
    """예상 가능한 사용자 오류와 Discord 권한 오류를 구분하여 전달한다."""
    from util.audit_logs import mark_command_failure
    mark_command_failure(interaction,error)
    original=getattr(error,'original',error)
    stage=getattr(error,'stage','민원·신고 접수')
    if isinstance(original,ValueError):
        detail=str(original)
    elif isinstance(original,discord.Forbidden):
        detail=f'{stage} 단계에서 Discord가 접근을 거부했습니다. (코드 {original.code})\n민원 카테고리의 봇 채널 관리·권한 설정 권한과 접근 제한을 확인해주세요.'
    elif isinstance(original,discord.NotFound) and original.code in (10062,10015):
        LOGGER.warning('민원 접수 응답 만료: %s',ticket_error_summary(error))
        return
    elif isinstance(original,discord.NotFound):
        detail=f'{stage} 대상이 삭제되었거나 찾을 수 없습니다. (코드 {original.code})'
    elif isinstance(original,discord.HTTPException):
        detail=f'{stage} 단계에서 Discord 요청이 실패했습니다. (HTTP {original.status} · 코드 {original.code})'
        if original.code==50035:detail+='\n카테고리의 채널 수 제한 또는 요청 항목을 확인해야 합니다.'
    elif isinstance(original,sqlite3.Error):
        detail='접수 기록을 저장하지 못했습니다. 관리자에게 DB 잠금·저장 공간과 운영 로그 확인을 요청해주세요.'
    else:
        detail=f'{stage} 중 내부 오류가 발생했습니다. 관리자에게 오류 종류 `{type(original).__name__}`와 접수 시각을 전달해주세요.'
    if not isinstance(error,TicketOperationError) and not isinstance(original,ValueError):
        LOGGER.error('민원·신고 처리 실패: %s',ticket_error_summary(error),exc_info=(type(error),error,error.__traceback__))
    try:
        if interaction.response.is_done():
            await interaction.followup.send(detail, ephemeral=True)
        else:
            await interaction.response.send_message(detail, ephemeral=True)
    except discord.NotFound as expired:
        if expired.code not in (10062,10015):raise
        LOGGER.warning('민원 오류 안내 응답도 만료됨: %s',expired.code)


class Tickets(commands.Cog):
    """전용 DB 기록으로 접수 채널과 재시작 가능한 삭제 예약을 연결한다."""

    def __init__(self, bot, db, config):
        """접수 직렬화 잠금과 영구 View를 준비한다."""
        self.bot, self.db, self.config = bot, db, config
        self.lock = asyncio.Lock()
        self.intake_view = IntakeView(self)
        self.delete_view = DeleteTicketView(self)
        self.panel_ready = False
        self.report_message_menu=app_commands.ContextMenu(name='메시지 신고',callback=self.report_message)
        self.report_user_menu=app_commands.ContextMenu(name='사용자 신고',callback=self.report_user)

    async def cog_load(self):
        """과거에 보낸 메뉴·삭제 버튼을 로그인 전에 복원한다."""
        if self.config["types"]:
            self.bot.add_view(self.intake_view)
        self.bot.add_view(self.delete_view)

    def cog_unload(self):
        """작업과 View를 종료하되 채널·예약 기록은 보존한다."""
        self.restore_worker.cancel()
        self.delete_worker.cancel()
        self.intake_view.stop()
        self.delete_view.stop()

    @commands.Cog.listener()
    async def on_ready(self):
        """서버 접속 후 공개 패널과 미완료 접수·삭제를 복구한다."""
        self.panel_ready = False
        if not self.restore_worker.is_running():
            self.restore_worker.start()
        if not self.delete_worker.is_running():
            self.delete_worker.start()

    def require_member(self, interaction):
        """다른 서버·DM·봇 계정의 서비스 조작을 거부한다."""
        if interaction.guild_id != self.bot.target_guild.id or not isinstance(interaction.user, discord.Member) or interaction.user.bot:
            raise ValueError("지정 서버의 사용자만 이용할 수 있습니다.")

    def staff_roles(self, guild):
        """없는 역할이나 전체 공개 역할을 관리자 대신 사용하지 않는다."""
        roles = [guild.get_role(role_id) for role_id in self.config["roles"]]
        if any(role is None or role.is_default() for role in roles):
            raise ValueError("TICKET_ADMIN_ROLE_IDS의 관리자 역할을 확인하세요.")
        return roles

    def require_report_ready(self,interaction):
        """신고 창을 열기 전 단일 서버·접수 카테고리·관리자 설정을 확인한다."""
        self.require_member(interaction)
        if not isinstance(interaction.guild.get_channel(self.config['category']),discord.CategoryChannel):
            raise ValueError('신고 접수처가 아직 준비되지 않았습니다. 관리자에게 문의해주세요.')
        try:self.staff_roles(interaction.guild)
        except ValueError:raise ValueError('신고 담당자 설정을 확인할 수 없습니다. 관리자에게 문의해주세요.') from None

    @app_commands.guild_only()
    async def report_message(self,interaction:discord.Interaction,message:discord.Message):
        """메시지 우클릭 앱 메뉴에서 대상 메시지와 작성자를 함께 보존한다."""
        try:
            self.require_report_ready(interaction)
            if message.guild is None or message.guild.id!=interaction.guild_id:
                raise ValueError('현재 서버의 메시지만 신고할 수 있습니다.')
            permissions=message.channel.permissions_for(interaction.user)
            if not permissions.view_channel or not permissions.read_message_history:
                raise ValueError('열람할 수 있는 메시지만 신고할 수 있습니다.')
            target=dict(source='message',target_id=message.author.id,target_name=str(message.author),
                message_id=message.id,channel_id=message.channel.id,message_url=message.jump_url,
                content=message.content[:4000],attachments=[f'{item.filename}: {item.url}' for item in message.attachments[:10]])
            await interaction.response.send_modal(ReportModal(self,interaction,target))
        except Exception as error:await explain(interaction,error)

    @app_commands.guild_only()
    async def report_user(self,interaction:discord.Interaction,member:discord.Member):
        """사용자 우클릭 앱 메뉴에서 선택한 사용자를 신고 대상으로 고정한다."""
        try:
            self.require_report_ready(interaction)
            if member.guild.id!=interaction.guild_id:raise ValueError('현재 서버의 사용자만 신고할 수 있습니다.')
            await interaction.response.send_modal(ReportModal(self,interaction,dict(source='user',target_id=member.id,target_name=str(member))))
        except Exception as error:await explain(interaction,error)

    async def submit_report(self,interaction,request,target,kind,description,evidence):
        """신고 내용을 먼저 저장해 재시작 복구와 동일 제출 중복 방지를 유지한다."""
        self.require_report_ready(interaction)
        kind,description,evidence=kind.strip(),description.strip(),evidence.strip()
        if not 1<=len(kind)<=90 or not 1<=len(description)<=1500 or len(evidence)>800:
            raise ValueError('신고 유형과 설명을 입력하고 글자 수 제한을 확인해주세요.')
        if target['source']=='message':
            channel=interaction.guild.get_channel_or_thread(target['channel_id'])
            if channel is not None:
                permissions=channel.permissions_for(interaction.user)
                if not permissions.view_channel or not permissions.read_message_history:
                    raise ValueError('현재 해당 메시지를 열람할 수 없어 신고를 접수하지 못했습니다.')
        await interaction.response.defer(ephemeral=True,thinking=True)
        report=dict(target,description=description,evidence=evidence,submitted_at=int(time.time()))
        configured=next((item for item in self.config['types'] if item['kind']=='신고' and item['name']==kind),None)
        value=configured['value'] if configured else 'context-report'
        async with self.lock:
            with self.db:
                self.db.execute('''INSERT OR IGNORE INTO service_tickets
                    (guild_id,request_id,opener_id,kind,type_value,type_name,created_at,report_json)
                    VALUES (?,?,?,?,?,?,?,?)''',(interaction.guild_id,request,interaction.user.id,'신고',value,kind,
                        report['submitted_at'],json.dumps(report,ensure_ascii=False)))
            row=self.db.execute('SELECT * FROM service_tickets WHERE request_id=?',(request,)).fetchone()
            if row['opener_id']!=interaction.user.id or row['guild_id']!=interaction.guild_id:
                raise ValueError('신고 접수 정보를 다시 확인해주세요.')
            if row['status'] in ('closing','closed'):raise ValueError('이미 종료된 신고입니다.')
            channel=await self.provision(interaction.guild,row)
        await interaction.followup.send(f"신고 #{row['id']:06d}가 접수되었습니다. {channel.mention}에서 추가 자료를 남길 수 있습니다.",
            ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def create_ticket(self, interaction, value):
        """같은 상호작용의 재요청을 보존된 접수번호에 연결한다."""
        self.require_member(interaction)
        item = next((item for item in self.config["types"] if item["value"] == value), None)
        if item is None or interaction.channel_id != self.config["channel"]:
            raise ValueError("공식 민원·신고 접수 패널에서 종류를 선택해주세요.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            pending=self.db.execute("SELECT * FROM service_tickets WHERE guild_id=? AND opener_id=? AND type_value=? AND status='creating' ORDER BY id LIMIT 1",(interaction.guild_id,interaction.user.id,item['value'])).fetchone()
            with self.db:
                if pending is None:self.db.execute("""INSERT OR IGNORE INTO service_tickets
                    (guild_id,request_id,opener_id,kind,type_value,type_name,created_at)
                    VALUES (?,?,?,?,?,?,?)""", (interaction.guild_id, str(interaction.id), interaction.user.id,
                    item["kind"], item["value"], item["name"], int(time.time())))
            row = pending or self.db.execute("SELECT * FROM service_tickets WHERE request_id=?", (str(interaction.id),)).fetchone()
            if row["status"] in ("closing", "closed"):
                raise ValueError("이미 종료된 접수입니다.")
            channel = await self.provision(interaction.guild, row)
        await interaction.followup.send(f"{row['kind']} #{row['id']:06d}가 접수되었습니다. {channel.mention}에서 내용을 남겨주세요.", ephemeral=True)

    async def perform(self,row,stage,operation):
        """실패한 Discord 처리 단계를 저장하고 재시작 후 같은 접수로 재시도하게 한다."""
        try:
            return await operation
        except Exception as error:
            wrapped=TicketOperationError(stage,error)
            detail=ticket_error_summary(wrapped)
            try:
                previous=self.db.execute('SELECT error FROM service_tickets WHERE id=?',(row['id'],)).fetchone()
                with self.db:
                    self.db.execute('UPDATE service_tickets SET error=?,retry_at=? WHERE id=?',(detail,int(time.time())+60,row['id']))
                if not previous or previous[0]!=detail:
                    LOGGER.error('민원 접수 #%s 처리 실패: %s',row['id'],detail,exc_info=(type(error),error,error.__traceback__))
            except sqlite3.Error:
                LOGGER.exception('민원 오류 단계 저장 실패 · 접수 #%s',row['id'])
            raise wrapped from error

    async def find_existing_channel(self,guild,category,marker):
        """미지원 채널 종류가 있어도 원본 목록에서 기존 텍스트 접수와 수량을 확인한다."""
        try:
            channels=await guild.fetch_channels()
        except discord.InvalidData:
            # discord.py의 일괄 변환은 미지원 종류 하나만 있어도 전체 목록을 버린다.
            # 같은 읽기 API의 원본에서 필요한 항목만 고르고, 기존 접수는 단건 API로 복구한다.
            payloads=await guild._state.http.get_all_guild_channels(guild.id)
            if not isinstance(payloads,list) or any(not isinstance(item,dict) for item in payloads):
                raise ValueError('서버 채널 목록 응답 형식을 확인할 수 없습니다. 새 채널을 생성하지 않았습니다.')
            if not getattr(self,'unknown_channel_notice',False):
                LOGGER.warning('미지원 채널 종류로 인한 목록 변환 실패 · 민원 텍스트 채널 원본 조회로 전환합니다.')
                self.unknown_channel_notice=True
            children=[item for item in payloads if str(item.get('parent_id'))==str(category.id)]
            match=next((item for item in children if item.get('type')==0 and item.get('topic')==marker),None)
            if match is None:
                return None,len(children)
            try:
                channel=await guild.fetch_channel(int(match['id']))
            except discord.NotFound as error:
                if error.code==10003:
                    return None,len(children)
                raise
            if not isinstance(channel,discord.TextChannel) or channel.guild.id!=guild.id or channel.category_id!=category.id or channel.topic!=marker:
                raise ValueError('기존 접수 채널의 종류·카테고리·접수 표식이 변경되었습니다. 관리자 확인이 필요합니다.')
            return channel,len(children)
        found=next((item for item in channels if isinstance(item,discord.TextChannel)
                    and item.topic==marker and item.category_id==category.id),None)
        return found,sum(getattr(item,'category_id',None)==category.id for item in channels)

    async def provision(self, guild, row):
        """접수번호 주제 표식으로 생성 중 중단된 채널을 재사용하고 비공개 권한을 준다."""
        category = guild.get_channel(self.config["category"])
        if not isinstance(category, discord.CategoryChannel):
            raise ValueError("TICKET_CATEGORY_ID에 지정 서버의 카테고리 ID를 설정하세요.")
        roles = self.staff_roles(guild)
        opener = guild.get_member(row["opener_id"]) or await self.perform(row,'접수자 조회',guild.fetch_member(row["opener_id"]))
        bot_member=guild.me or await self.perform(row,'봇 서버 멤버 조회',guild.fetch_member(self.bot.user.id))
        overwrites = ticket_overwrites(guild, opener, roles,bot_member)
        marker = f"nexus-ticket:{guild.id}:{row['id']}"
        channel = guild.get_channel(row["channel_id"]) if row["channel_id"] else None
        if channel is None:
            # 생성 성공 직후 저장 전에 종료된 경우도 REST 목록에서 복구한다.
            channel,category_count=await self.perform(row,'서버 채널 목록 조회',self.find_existing_channel(guild,category,marker))
            if channel is not None:
                await self.perform(row,'비공개 권한 복구',channel.edit(overwrites=overwrites, reason="미완료 민원 채널의 비공개 권한 복구"))
        if channel is None:
            require_ticket_creation_permissions(category,bot_member)
            if category_count>=50:
                raise ValueError('민원 카테고리의 채널이 50개로 가득 찼습니다. 종료된 접수 채널을 정리하거나 접수 카테고리를 변경해주세요.')
            channel = await self.perform(row,'민원 채널 생성',guild.create_text_channel(f"{row['kind']}-{row['id']:06d}", category=category,
                topic=marker, overwrites=overwrites, reason=f"{row['kind']} #{row['id']:06d} 접수"))
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
            raise ValueError("저장된 접수 채널이 지정 서버의 텍스트 채널이 아닙니다.")
        with self.db:
            self.db.execute("UPDATE service_tickets SET channel_id=? WHERE id=?", (channel.id, row["id"]))
        if not row["message_id"]:
            existing = None
            async for candidate in channel.history(limit=50):
                if candidate.author.id == self.bot.user.id and "nexus:tickets:delete" in str([part.to_dict() for part in candidate.components]):
                    existing = candidate
                    break
            if existing is None:
                # 임베드 속 멘션은 알림을 울리지 않아 본문에도 최소 담당자 멘션만 넣는다.
                mentions = f"<@{guild.owner_id}> " + " ".join(role.mention for role in roles)
                existing = await self.perform(row,'접수 안내 전송',channel.send(content=mentions, embed=ticket_embed(row, guild.owner_id, roles),
                    view=self.delete_view, allowed_mentions=discord.AllowedMentions(everyone=False,
                        users=[discord.Object(guild.owner_id)], roles=roles, replied_user=False)))
            with self.db:
                self.db.execute("UPDATE service_tickets SET message_id=? WHERE id=?", (existing.id, row["id"]))
        with self.db:
            self.db.execute("UPDATE service_tickets SET status='open',error='' WHERE id=?", (row["id"],))
        return channel

    async def schedule_delete(self, interaction):
        """버튼 실행 시 최신 관리자 역할과 접수 채널을 확인하고 삭제 시각을 저장한다."""
        self.require_member(interaction)
        if not ticket_staff(interaction.user, self.config["roles"]):
            raise ValueError("지정 관리자와 국왕만 삭제할 수 있습니다.")
        await interaction.response.defer(ephemeral=True)
        async with self.lock:
            row = self.db.execute("SELECT * FROM service_tickets WHERE guild_id=? AND channel_id=?",
                                  (interaction.guild_id, interaction.channel_id)).fetchone()
            if row is None or row["status"] != "open":
                raise ValueError("삭제할 수 있는 접수 채널이 아니거나 이미 삭제 예약되었습니다.")
            if interaction.message.id != row["message_id"]:
                raise ValueError("공식 접수 안내의 삭제 버튼을 사용해주세요.")
            with self.db:
                self.db.execute("UPDATE service_tickets SET status='closing',delete_at=?,delete_by=? WHERE id=?",
                                (int(time.time())+10, interaction.user.id, row["id"]))
        await interaction.followup.send("10초 후 이 채널과 대화 내용이 삭제됩니다.", ephemeral=True)
        try:
            await interaction.message.edit(embed=ticket_embed(row, interaction.guild.owner_id,
                self.staff_roles(interaction.guild), deleting=True), view=DeleteTicketView(self, disabled=True))
        except discord.HTTPException:
            pass

    async def delete_due(self):
        """예약 시각이 지난 기록의 정확한 채널만 삭제하고 실패 시 재시도한다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        now = int(time.time())
        rows = self.db.execute("SELECT * FROM service_tickets WHERE guild_id=? AND status='closing' AND delete_at<=? AND retry_at<=?",
                               (guild.id, now, now)).fetchall()
        for row in rows:
            try:
                channel = guild.get_channel(row["channel_id"]) or await guild.fetch_channel(row["channel_id"])
                if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
                    raise ValueError("삭제 대상이 지정 서버의 접수 채널과 다릅니다.")
                await channel.delete(reason=f"접수 #{row['id']:06d} 종료 · 요청자 {row['delete_by']}")
            except discord.NotFound:
                pass
            except (discord.HTTPException, ValueError) as error:
                with self.db:
                    self.db.execute("UPDATE service_tickets SET error=?,retry_at=? WHERE id=?",
                                    (type(error).__name__, now+30, row["id"]))
                continue
            with self.db:
                self.db.execute("UPDATE service_tickets SET status='closed',error='' WHERE id=?", (row["id"],))

    @tasks.loop(seconds=1)
    async def delete_worker(self):
        """재시작 후에도 저장된 10초 삭제 예약을 집행한다."""
        try:
            await self.delete_due()
        except Exception:
            LOGGER.exception("민원 삭제 예약 처리 오류")

    @tasks.loop(seconds=30)
    async def restore_worker(self):
        """공개 메뉴와 생성 중 중단된 접수를 복구한다."""
        try:
            guild = self.bot.get_guild(self.bot.target_guild.id)
            if guild is None:
                return
            async with self.lock:
                if not self.panel_ready and self.config["channel"] and self.config["types"]:
                    channel = guild.get_channel(self.config["channel"])
                    if not isinstance(channel, discord.TextChannel):
                        raise ValueError("TICKET_CHANNEL_ID를 확인하세요.")
                    await ensure_panel(self.bot, self.db, channel, "tickets.intake_message", intake_embed(), self.intake_view)
                    self.panel_ready = True
                rows = self.db.execute("SELECT * FROM service_tickets WHERE guild_id=? AND status='creating' AND retry_at<=? LIMIT 5",
                                       (guild.id, int(time.time()))).fetchall()
                for row in rows:
                    try:
                        await self.provision(guild, row)
                    except Exception as error:
                        with self.db:
                            self.db.execute("UPDATE service_tickets SET error=?,retry_at=? WHERE id=?",
                                            (ticket_error_summary(error), int(time.time())+60, row["id"]))
        except Exception:
            LOGGER.exception("민원 접수 패널 복구 오류")


async def setup(bot):
    """기존 접수 View와 공식 명령 등록에서 연결할 우클릭 신고 메뉴를 준비한다."""
    from util.db_setup import db
    migrate_tickets(db)
    await bot.add_cog(Tickets(bot, db, ticket_config(bot.public_config)))
