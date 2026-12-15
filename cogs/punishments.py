"""경고·타임아웃·영구 차단과 취소·감형을 제공하는 비재산 처벌 Cog."""

import logging
import time
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from cogs.moderation import STATUS_NAMES, api_error, kst_time
from util.db_setup import db
from util.db_utils import insert_data, select_data, select_one, update_data
from util.embed import create_embed
from util.moderation import audit_change, finish_action, format_matched_words, log_result, remaining_timeout, transaction
from util.punishment import (
    KINDS, MAX_TIMEOUT, claim_manual, claim_operation, clean_reason,
    finish_operation, member_level, member_policies, protect_target, require_authority,
)

LOGGER = logging.getLogger(__name__)
LEVELS = [app_commands.Choice(name="총관리자", value=1),
          app_commands.Choice(name="특수관리자", value=2),
          app_commands.Choice(name="일반관리자", value=3)]


class BanConfirmation(discord.ui.View):
    """명령 실행자만 처형을 확정할 수 있는 일회성 확인 버튼을 제공한다."""

    def __init__(self, cog, actor_id, target_id, reason, request_id):
        """처형 요청을 보관하되 확인 전에는 DB 처벌이나 Discord 차단을 실행하지 않는다."""
        super().__init__(timeout=120)
        self.cog = cog
        self.actor_id = actor_id
        self.target_id = target_id
        self.reason = reason
        self.request_id = request_id
        self.finished = False

    async def interaction_check(self, interaction):
        """원래 명령 실행자와 지정된 서버의 버튼 조작만 허용한다."""
        if interaction.user.id != self.actor_id or interaction.guild_id != self.cog.bot.target_guild.id:
            await interaction.response.send_message("이 처형 요청을 확인할 권한이 없습니다.", ephemeral=True)
            return False
        return True

    def disable_buttons(self):
        """이미 확정하거나 취소한 요청의 버튼을 비활성화한다."""
        for item in self.children:
            item.disabled = True

    @discord.ui.button(label="제재 예약 확정", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        """확정 시점의 권한을 다시 검사하고 원래 요청 ID로 한 번만 집행한다."""
        if self.finished:
            await interaction.response.send_message("이미 처리 중이거나 종료된 요청입니다.", ephemeral=True)
            return
        self.finished = True
        self.disable_buttons()
        await interaction.response.edit_message(content="처형 요청을 처리하고 있습니다.", view=self)
        await self.cog.bot.get_cog("Executions").schedule(interaction, self.target_id, self.reason, self.request_id)

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        """확인 대기 요청을 종료하고 실제 처형은 집행하지 않는다."""
        if self.finished:
            await interaction.response.send_message("이미 처리 중이거나 종료된 요청입니다.", ephemeral=True)
            return
        self.finished = True
        self.disable_buttons()
        await interaction.response.edit_message(content="처형 요청을 취소했습니다.", view=self)
        self.stop()

    async def on_error(self, interaction, error, item):
        """확인 버튼 처리 오류를 실행자에게 비공개로 안내한다."""
        await self.cog.cog_app_command_error(interaction, error)


class Punishments(commands.Cog):
    """기존 자동 제재 기록 및 처벌 로그 채널을 재사용해 수동 처벌을 처리한다."""

    def __init__(self, bot):
        """자동 채팅 관리와 같은 잠금을 사용하여 제재 변경의 동시 실행을 막는다."""
        self.bot = bot
        moderation = bot.get_cog("Moderation")
        if moderation is None:
            raise RuntimeError("처벌 Cog보다 채팅 관리 Cog를 먼저 불러와야 합니다.")
        self.lock = moderation.lock

    async def cog_load(self):
        """재시작 전 결과가 확정되지 않은 취소·감형은 자동 재집행하지 않는다."""
        with transaction(db) as cursor:
            for operation in select_data(cursor, "punishment_operations", conditions={"status": "pending"}):
                update_data(cursor, "punishment_operations", {"status": "interrupted"}, {"request_id": operation["request_id"]})
                log_result(cursor, "처벌 변경 중단", "interrupted", "재시작 전 변경 결과가 불명확하여 수동 확인 필요",
                           operation["action_id"], operation["actor_id"])

    def require_guild(self, interaction):
        """처벌 명령이 지정된 서버의 실제 멤버에게서 온 것인지 검사한다."""
        if interaction.guild_id != self.bot.target_guild.id or not isinstance(interaction.user, discord.Member):
            raise app_commands.CheckFailure("지정된 서버 안에서만 사용할 수 있습니다.")

    def cancel_choices(self,interaction,current):
        """동일 서버에서 현재 취소 권한이 있는 기록을 번호·대상·사유로 검색한다."""
        from util.sanction_cancel import require_cancel,NAMES
        try:
            self.require_guild(interaction)
            require_authority(db.cursor(),interaction,self.bot.target_guild.id,'revoke')
        except (ValueError,app_commands.CheckFailure):return []
        result=[];query=current.strip().casefold().lstrip('#')
        if query.isascii() and query.isdecimal():query=str(int(query))
        sql='SELECT * FROM moderation_actions WHERE guild_id=? AND is_revoked=0 AND is_false_positive=0'
        params=[interaction.guild_id]
        if query.isascii() and query.isdecimal():
            sql+=' AND (CAST(id AS TEXT) LIKE ? OR CAST(user_id AS TEXT) LIKE ? OR reason LIKE ?)'
            params.extend(['%'+query+'%']*3)
        rows=db.execute(sql+' ORDER BY id DESC LIMIT 1000',params).fetchall()
        for row in rows:
            action=dict(row)
            try:require_cancel(db.cursor(),interaction,self.bot.target_guild.id,action)
            except (ValueError,app_commands.CheckFailure):continue
            member=interaction.guild.get_member(action['user_id'])
            name=member.display_name if member else str(action['user_id'])
            kind=NAMES[action['punishment_type']]
            if action['punishment_type']=='timeout' and action['timeout_seconds']==-1:kind='감옥 · 무기징역'
            label=f'#{action["id"]:06d} · {name} · {kind} · {action["reason"] or "사유 미입력"}'
            if query and query not in (label+' '+str(action['user_id'])).casefold():continue
            result.append(app_commands.Choice(name=label[:100],value=str(action['id'])))
            if len(result)==25:break
        return result

    async def cancel_selected(self,interaction,selection):
        """선택한 제재 한 건만 취소하고 금융 환불·감옥·차단 복구를 각각 연결한다."""
        from util.sanction_cancel import require_cancel,cancel_financial,cancel_sentence
        self.require_guild(interaction)
        selection=selection.strip()
        if not selection.isascii() or not selection.isdecimal() or not 0<int(selection)<2**63:raise ValueError('처벌 번호를 숫자로 입력해주세요. 예: 000029. 자동완성에서 선택해도 됩니다.')
        ident=int(selection)
        action=select_one(db.cursor(),'moderation_actions',{'id':ident})
        if not action:raise ValueError('해당 처벌이 없습니다.')
        require_cancel(db.cursor(),interaction,self.bot.target_guild.id,action)
        await interaction.response.defer(ephemeral=True)
        try:target=await interaction.guild.fetch_member(action['user_id'])
        except discord.NotFound:target=None
        if target:protect_target(db.cursor(),interaction.user,target,'revoke')
        kind=action['punishment_type']
        if kind in ('fine','confiscate'):
            async with self.bot.get_cog('Economy').lock:
                async with self.lock:amount=cancel_financial(db,interaction,self.bot.target_guild.id,ident,int(time.time()))
            await interaction.followup.send(f'처벌 #{ident}를 취소했습니다. 환불: {amount:,} Nex',ephemeral=True)
        elif kind=='timeout':
            state=db.execute('SELECT 1 FROM prison_states WHERE user_id=?',(action['user_id'],)).fetchone()
            if not state:
                await self.revoke.callback(self,interaction,ident,'/제재 감형 · 선택한 처벌 취소')
                return
            prison=self.bot.get_cog('Prison')
            async with self.lock:
                cancel_sentence(db,interaction,self.bot.target_guild.id,ident,int(time.time()))
                try:await prison.apply_user(interaction.guild,action['user_id'])
                except Exception as error:
                    prison.remember_error(action['user_id'],error)
                    await interaction.followup.send(f'처벌 #{ident}를 취소했습니다. 역할 복구는 자동 재시도합니다.',ephemeral=True)
                else:await interaction.followup.send(f'처벌 #{ident}를 취소했습니다. 다른 유효한 형기는 유지됩니다.',ephemeral=True)
        elif kind=='ban' and db.execute("SELECT 1 FROM scheduled_executions WHERE action_id=? AND status IN ('preparing','scheduled')",(ident,)).fetchone():
            await self.bot.get_cog('Executions').cancel_selected(interaction,ident)
        else:
            await self.revoke.callback(self,interaction,ident,'/제재 감형 · 선택한 처벌 취소')
        await self.flush_logs()

    async def cog_app_command_error(self, interaction, error):
        """명령 오류를 기록하고 토큰이나 내부 응답 본문 없이 비공개로 안내한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        original = getattr(error, "original", error)
        if isinstance(original, (ValueError, app_commands.CheckFailure)):
            message = str(original)
        elif isinstance(original, discord.HTTPException):
            message = f"Discord 요청에 실패했습니다. 권한과 역할 순서를 확인하세요. ({api_error(original)})"
        else:
            message = "처벌 처리 중 오류가 발생했습니다. 기록과 실제 서버 상태를 확인하세요."
            LOGGER.exception("처벌 명령 오류", exc_info=(type(original), original, original.__traceback__))
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    async def flush_logs(self):
        """기존 전송 대기열로 처벌 결과를 보내며 로그 실패로 제재를 다시 실행하지 않는다."""
        try:
            await self.bot.get_cog("Moderation").flush_punishment_logs()
        except Exception:
            LOGGER.exception("처벌 로그 즉시 전송 실패: 기존 대기열에서 재시도합니다.")
        news = self.bot.get_cog("LocalNews")
        if news:
            try:
                await news.flush()
            except Exception:
                LOGGER.exception("지역뉴스 즉시 전송 실패: 기사 대기열에서 재시도합니다.")

    async def notify_target(self, interaction, target, action_id, kind, reason, seconds, warning_message=None):
        """실제 제재 결과를 대상에게 DM으로 알리고 실패하면 실행 채널에 안내한다."""
        label = KINDS[kind]
        if kind == "timeout":
            label += f" · {seconds}초"
        embed = create_embed("처벌 안내", f"대상: <@{target.id}>\n종류: {label}\n사유: {reason}\n"
                             f"집행자: <@{interaction.user.id}>\n처리 시각: {kst_time(int(time.time()))}\n"
                             f"처벌 번호: #{action_id}", discord.Color.orange())
        if warning_message is not None:
            embed = create_embed("⚠️ 경고 안내", warning_message, discord.Color.orange())
            embed.add_field(name="대상", value=f"<@{target.id}>")
            embed.add_field(name="제재 종류", value="경고")
            embed.add_field(name="집행자", value=f"<@{interaction.user.id}>")
            embed.add_field(name="사유", value=reason or "미입력", inline=False)
            embed.add_field(name="처벌 시각 (한국)", value=kst_time(int(time.time())), inline=False)
            embed.set_footer(text=f"Nexus · 처벌 #{action_id}")
        try:
            await target.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            return "success"
        except discord.HTTPException as error:
            with transaction(db) as cursor:
                log_result(cursor, "수동 처벌 DM 안내", "failed", api_error(error), action_id, interaction.user.id)
        if warning_message is not None:
            return "failed"
        try:
            await interaction.channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            return "success"
        except discord.HTTPException as error:
            with transaction(db) as cursor:
                log_result(cursor, "수동 처벌 채널 안내", "failed", api_error(error), action_id, interaction.user.id)
            return "failed"

    async def execute_punishment(self, interaction, target_id, kind, reason, seconds=0, request_id=None, warning_message=None):
        """권한 확인·중복 예약·실제 집행·DB 결과·로그를 순서대로 처리한다."""
        self.require_guild(interaction)
        reason = clean_reason(reason, allow_empty=warning_message is not None)
        if warning_message is not None:
            if kind != "warn" or not warning_message.strip() or len(warning_message) > 4000:
                raise ValueError("경고 메시지는 1~4,000자로 입력하세요.")
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        request_id = request_id or interaction.id
        async with self.lock:
            actor_level = require_authority(db.cursor(), interaction, self.bot.target_guild.id, kind, seconds)
            existing = select_one(db.cursor(), "moderation_actions", {"message_id": request_id})
            if existing:
                await interaction.followup.send(f"이미 접수된 처벌 #{existing['id']}입니다. 기록을 확인하세요.", ephemeral=True)
                return
            target = await interaction.guild.fetch_member(target_id)
            target_level = protect_target(db.cursor(), interaction.user, target, kind)
            if kind == "timeout":
                if not 1 <= seconds <= MAX_TIMEOUT:
                    raise ValueError("타임아웃은 1초~28일 범위로 입력하세요.")
                requested_until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
                if target.timed_out_until and target.timed_out_until >= requested_until:
                    raise ValueError("이미 더 길거나 같은 타임아웃이 적용되어 있습니다. 감형은 /감형을 사용하세요.")
            if kind == "ban":
                try:
                    await interaction.guild.fetch_ban(discord.Object(id=target.id))
                except discord.NotFound:
                    pass
                else:
                    raise ValueError("이미 차단된 사용자입니다. 기존 차단을 새 처벌로 기록하지 않습니다.")
            action_id, claimed = claim_manual(
                db, request_id, interaction, target, kind, reason, seconds, actor_level, target_level, warning_message,
            )
            if not claimed:
                await interaction.followup.send(f"이미 접수된 처벌 #{action_id}입니다.", ephemeral=True)
                return
            outcome = {"delete_status": "not_requested", "notice_status": "not_requested", "sanction_status": "pending"}
            try:
                if kind == "warn":
                    outcome["notice_status"] = await self.notify_target(interaction, target, action_id, kind, reason, seconds, warning_message)
                    outcome["sanction_status"] = outcome["notice_status"]
                else:
                    try:
                        if kind == "timeout":
                            until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
                            previous = target.timed_out_until
                            outcome["previous_timeout_until"] = int(previous.timestamp()) if previous else None
                            outcome["timeout_applied_until"] = int(until.timestamp())
                            with transaction(db) as cursor:
                                update_data(cursor, "moderation_actions", {
                                    "previous_timeout_until": outcome["previous_timeout_until"],
                                    "timeout_applied_until": outcome["timeout_applied_until"],
                                }, {"id": action_id})
                            await target.timeout(until, reason=f"[Nexus#{action_id}] {reason}"[:500])
                        else:
                            await interaction.guild.ban(target, reason=f"[Nexus#{action_id}] {reason}"[:500], delete_message_seconds=0)
                        outcome["sanction_status"] = "success"
                    except discord.HTTPException as error:
                        outcome["sanction_status"] = "failed"
                        with transaction(db) as cursor:
                            log_result(cursor, "수동 처벌 API", "failed", api_error(error), action_id, interaction.user.id)
                    if outcome["sanction_status"] == "success":
                        outcome["notice_status"] = await self.notify_target(interaction, target, action_id, kind, reason, seconds)
                outcome["status"] = (
                    "success" if outcome["sanction_status"] == "success" and outcome["notice_status"] == "success"
                    else "partial" if outcome["sanction_status"] == "success" else "failed"
                )
                outcome["finished_at"] = int(time.time())
                finish_action(db, action_id, outcome, self.bot.user.id)
            except Exception as error:
                with transaction(db) as cursor:
                    update_data(cursor, "moderation_actions", {"status": "interrupted"}, {"id": action_id})
                    log_result(cursor, "집행 예외", "interrupted", api_error(error), action_id, interaction.user.id)
                LOGGER.exception("수동 처벌 #%s 결과 저장 중단", action_id)
                interaction.extras["audit_result"] = "failed"
                await interaction.followup.send(f"처벌 #{action_id}의 결과가 불명확합니다. 재집행 전에 실제 상태를 확인하세요.", ephemeral=True)
            else:
                interaction.extras["audit_result"] = outcome["status"] if outcome["status"] in ("failed", "partial") else "completed"
                status = STATUS_NAMES.get(outcome["status"], outcome["status"])
                await interaction.followup.send(f"처벌 #{action_id} · {KINDS[kind]} · {status}", ephemeral=True)
        await self.flush_logs()

    @app_commands.command(name="경고", description="사유를 기록하고 대상에게 경고합니다.")
    @app_commands.guild_only()
    async def warn(self, interaction: discord.Interaction, target: discord.Member, reason: str):
        """권한을 가진 관리자가 경고를 발부하고 전달 성공 여부를 기록한다."""
        await self.execute_punishment(interaction, target.id, "warn", reason)

    @app_commands.command(name="타임아웃", description="최대 28일 범위에서 활동을 제한합니다.")
    @app_commands.guild_only()
    async def timeout(self, interaction: discord.Interaction, target: discord.Member,
                      seconds: app_commands.Range[int, 1, 2419200], reason: str):
        """관리자별 상한과 Discord 역할 계층 안에서 타임아웃을 집행한다."""
        await self.execute_punishment(interaction, target.id, "timeout", reason, seconds)

    @app_commands.command(name="처형", description="확인 버튼을 거쳐 해당 사용자를 서버에서 영구 차단합니다.")
    @app_commands.guild_only()
    async def ban(self, interaction: discord.Interaction, target: discord.Member, reason: str = ""):
        """영구 차단 대상과 사유를 제시하고 실행자의 명시적인 확인을 받는다."""
        self.require_guild(interaction)
        reason = clean_reason(reason, allow_empty=True)
        require_authority(db.cursor(), interaction, self.bot.target_guild.id, "ban")
        protect_target(db.cursor(), interaction.user, target, "ban")
        self.bot.get_cog("Prison").configured_role(interaction.guild)
        view = BanConfirmation(self, interaction.user.id, target.id, reason, interaction.id)
        interaction.extras["audit_result"] = "confirmation"
        embed = create_embed("처형(BAN) 확인", f"대상: <@{target.id}> (`{target.id}`)\n사유: {reason}\n\n"
                             "확정하면 제거 가능한 역할을 제거하고 감옥 역할을 부여합니다.\n다음 한국 시간 오후 10시에 서버에서 영구 차단합니다. 2분 안에 선택하세요.", discord.Color.red())
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @app_commands.command(name="처벌권한설정", description="서버 소유자가 역할별 비재산 처벌 권한을 설정합니다.")
    @app_commands.guild_only()
    @app_commands.choices(level=LEVELS)
    async def configure_permissions(self, interaction: discord.Interaction, role: discord.Role,
                                    level: app_commands.Choice[int], warn: bool = False,
                                    timeout_limit_seconds: app_commands.Range[int, 0, 2419200] = 0,
                                    ban: bool = False, revoke: bool = False):
        """국가 관리자 권한만 저장하고 실제 Discord 역할이나 재산 권한은 바꾸지 않는다."""
        self.require_guild(interaction)
        if interaction.user.id != interaction.guild.owner_id:
            raise app_commands.CheckFailure("서버 소유자만 처벌 권한을 설정할 수 있습니다.")
        if role.guild.id != interaction.guild_id or role.is_default() or role.managed:
            raise ValueError("이 서버의 일반 관리자 역할을 선택하세요. 기본 역할과 통합 관리 역할은 사용할 수 없습니다.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            with transaction(db) as cursor:
                values = {"name": role.name, "level": level.value, "can_warn": int(warn),
                          "can_timeout": int(timeout_limit_seconds > 0), "max_timeout": timeout_limit_seconds,
                          "can_ban": int(ban), "can_revoke": int(revoke)}
                if select_one(cursor, "admin_permissions", {"role_id": role.id}):
                    update_data(cursor, "admin_permissions", values, {"role_id": role.id})
                else:
                    insert_data(cursor, "admin_permissions", {"role_id": role.id, **values})
                audit_change(cursor, interaction.user.id, "비재산 처벌 권한 설정", f"역할 {role.id} / {values}")
        await interaction.followup.send("역할별 처벌 권한을 저장했습니다. 타임아웃 상한 0초는 타임아웃 권한 없음입니다.", ephemeral=True)

    @app_commands.command(name="처벌권한목록", description="서버 소유자가 역할별 처벌 권한을 확인합니다.")
    @app_commands.guild_only()
    async def permission_list(self, interaction: discord.Interaction, page: app_commands.Range[int, 1] = 1):
        """관리자 역할의 직급과 비재산 처벌 허용 목록을 비공개로 표시한다."""
        self.require_guild(interaction)
        if interaction.user.id != interaction.guild.owner_id:
            raise app_commands.CheckFailure("서버 소유자만 권한 목록을 확인할 수 있습니다.")
        rows = db.execute("SELECT * FROM admin_permissions ORDER BY level,role_id LIMIT 10 OFFSET ?", ((page - 1) * 10,)).fetchall()
        lines = [f"<@&{row['role_id']}> · {row['level']}급\n경고 {bool(row['can_warn'])} / "
                 f"타임아웃 상한 {row['max_timeout']}초 / BAN {bool(row['can_ban'])} / 취소·감형 {bool(row['can_revoke'])}" for row in rows]
        await interaction.response.send_message(embed=create_embed("처벌 권한", "\n\n".join(lines) or "등록된 권한이 없습니다."), ephemeral=True)

    @app_commands.command(name="처벌기록", description="본인 또는 권한 있는 관리자가 처벌 처리 기록을 확인합니다.")
    @app_commands.guild_only()
    async def history(self, interaction: discord.Interaction, target: discord.User | None = None,
                      page: app_commands.Range[int, 1] = 1):
        """자동·수동 처벌 내역과 자동 제재 당시 감지한 금지어를 비공개로 표시한다."""
        self.require_guild(interaction)
        target = target or interaction.user
        if target.id != interaction.user.id and interaction.user.id != interaction.guild.owner_id:
            policies = member_policies(db.cursor(), interaction.user)
            if not any(row["can_warn"] or row["can_timeout"] or row["can_ban"] or row["can_revoke"] for row in policies):
                raise app_commands.CheckFailure("다른 사용자의 처벌 기록을 조회할 권한이 없습니다.")
        rows = db.execute(
            "SELECT * FROM moderation_actions WHERE user_id=? AND punishment_type IN ('warn','timeout','ban') "
            "ORDER BY id DESC LIMIT 5 OFFSET ?", (target.id, (page - 1) * 5),
        ).fetchall()
        lines = []
        for row in rows:
            revoked = bool(row["is_revoked"] or row["is_false_positive"])
            lines.append(f"**#{row['id']} · {KINDS[row['punishment_type']]}** · {kst_time(row['created_at'])}\n"
                         f"집행자 {row['executor_id'] or self.bot.user.id} · "
                         f"{STATUS_NAMES.get(row['sanction_status'], row['sanction_status'])} · 취소 {revoked}\n"
                         f"사유: {discord.utils.escape_markdown(row['reason'])[:180]}\n"
                         f"감지 금지어: {format_matched_words(row, db.cursor(), limit=120)}"
                         + (f"\n취소 사유: {discord.utils.escape_markdown(row['revoke_reason'] or row['review_reason'] or '')[:180]}" if revoked else ""))
        await interaction.response.send_message(embed=create_embed(f"{target.display_name} 처벌 기록 · {page}페이지", "\n\n".join(lines)[:3900] or "기록이 없습니다."), ephemeral=True)

    def require_change(self, interaction, action, seconds=None):
        """취소·감형 권한과 원래 처벌 집행자의 직급 및 미완료 변경을 검사한다."""
        actor_level = require_authority(db.cursor(), interaction, self.bot.target_guild.id, "revoke")
        if action["guild_id"] != interaction.guild_id or action["user_id"] == interaction.guild.owner_id:
            raise app_commands.CheckFailure("이 처벌을 변경할 수 없습니다.")
        if action["punishment_type"] not in KINDS:
            raise ValueError("경고·타임아웃·처형만 변경할 수 있습니다.")
        require_authority(db.cursor(), interaction, self.bot.target_guild.id, action["punishment_type"], seconds or action["timeout_seconds"])
        if action["sanction_status"] != "success" or action["status"] in ("pending", "interrupted"):
            raise ValueError("실제 집행에 성공한 처벌만 변경할 수 있습니다. 불명확한 기록은 먼저 수동 확인하세요.")
        if action["is_revoked"] or action["is_false_positive"]:
            raise ValueError("이미 취소되거나 오탐 정정된 처벌입니다.")
        if interaction.user.id != interaction.guild.owner_id:
            if action["target_level"] is not None and action["target_level"] <= actor_level:
                raise app_commands.CheckFailure("동급·상급 관리자 대상의 처벌을 변경할 수 없습니다.")
            if action["source"] == "manual" and action["executor_id"] != interaction.user.id:
                if action["executor_level"] is None or action["executor_level"] <= actor_level:
                    raise app_commands.CheckFailure("동급·상급 집행자의 처벌을 취소하거나 감형할 수 없습니다.")
        unresolved = db.execute(
            "SELECT 1 FROM punishment_operations WHERE action_id=? AND status IN ('pending','interrupted') LIMIT 1",
            (action["id"],),
        ).fetchone()
        if unresolved:
            raise ValueError("이미 처리 중이거나 결과가 불명확한 변경 요청이 있습니다. 실제 상태를 수동 확인하세요.")

    async def reverse_effect(self, interaction, action):
        """해당 처벌의 효과만 제거하고 이후 제재나 수동 변경은 보호한다."""
        if action["punishment_type"] == "warn":
            target = interaction.guild.get_member(action["user_id"])
            if target:
                protect_target(db.cursor(), interaction.user, target, "warn")
            return "경고 기록을 취소합니다. 이미 전달된 경고 안내는 유지됩니다."
        if action["punishment_type"] == "ban":
            if not interaction.guild.me or not interaction.guild.me.guild_permissions.ban_members:
                raise ValueError("봇의 멤버 차단 해제 권한이 없습니다.")
            target = discord.Object(id=action["user_id"])
            try:
                entry = await interaction.guild.fetch_ban(target)
            except discord.NotFound:
                return "이미 차단이 해제되어 있습니다."
            if f"[Nexus#{action['id']}]" not in (entry.reason or ""):
                raise ValueError("차단 사유가 다른 처벌로 변경되어 자동 해제하지 않았습니다.")
            await interaction.guild.unban(target, reason=f"Nexus 처벌 #{action['id']} 취소")
            return "서버 차단을 해제했습니다. 재입장은 별도로 진행해야 합니다."
        try:
            member = await interaction.guild.fetch_member(action["user_id"])
        except discord.NotFound:
            return "서버에 없는 사용자이므로 타임아웃 API 변경 없이 기록을 취소합니다."
        protect_target(db.cursor(), interaction.user, member, "timeout")
        current = member.timed_out_until
        if not current or current.timestamp() <= time.time():
            return "타임아웃이 이미 만료되었거나 해제되어 있습니다."
        expected = action["timeout_applied_until"]
        if expected is None or abs(current.timestamp() - expected) > 1:
            return "이후 다른 제재 또는 수동 변경을 보호하여 현재 타임아웃은 유지합니다."
        until = remaining_timeout(db.cursor(), action, int(time.time()))
        await member.timeout(datetime.fromtimestamp(until, timezone.utc) if until else None,
                             reason=f"Nexus 처벌 #{action['id']} 취소")
        return "다른 유효 타임아웃을 유지했습니다." if until else "타임아웃을 해제했습니다."

    @app_commands.command(name="처벌취소", description="권한 범위 안에서 해당 처벌만 취소합니다.")
    @app_commands.guild_only()
    async def revoke(self, interaction: discord.Interaction, action_id: app_commands.Range[int, 1], reason: str):
        """중복 취소를 막고 실제 Discord 해제에 실패하면 취소 완료로 기록하지 않는다."""
        self.require_guild(interaction)
        reason = clean_reason(reason)
        if not interaction.response.is_done():await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            action = select_one(db.cursor(), "moderation_actions", {"id": action_id})
            if not action:
                raise ValueError("해당 처벌 번호가 없습니다.")
            self.require_change(interaction, action)
            if not claim_operation(db, interaction.id, action_id, "revoke", interaction.user.id, reason):
                raise ValueError("이미 접수된 취소 요청입니다.")
            try:
                detail = await self.reverse_effect(interaction, action)
            except (discord.HTTPException, ValueError, app_commands.CheckFailure) as error:
                detail = str(error) if isinstance(error, (ValueError, app_commands.CheckFailure)) else api_error(error)
                finish_operation(db, interaction.id, action_id, "처벌 취소", interaction.user.id, reason, error=detail)
                interaction.extras["audit_result"] = "failed"
                await interaction.followup.send(f"취소하지 못했습니다. {detail}", ephemeral=True)
            else:
                finish_operation(db, interaction.id, action_id, "처벌 취소", interaction.user.id, f"{reason} / {detail}", {
                    "is_revoked": 1, "revoked_by": interaction.user.id, "revoked_at": int(time.time()), "revoke_reason": reason,
                })
                await interaction.followup.send(f"처벌 #{action_id} 취소 처리: {detail}", ephemeral=True)
        await self.flush_logs()

    @app_commands.command(name="감형", description="다른 제재를 보호하며 타임아웃 잔여 시간을 줄입니다.")
    @app_commands.guild_only()
    async def reduce(self, interaction: discord.Interaction, action_id: app_commands.Range[int, 1],
                     remaining_seconds: app_commands.Range[int, 1, 2419200], reason: str):
        """타임아웃만 감형하며 재산 처벌이나 BAN의 자동 전환은 수행하지 않는다."""
        self.require_guild(interaction)
        reason = clean_reason(reason)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            action = select_one(db.cursor(), "moderation_actions", {"id": action_id})
            if not action or action["punishment_type"] != "timeout":
                raise ValueError("타임아웃 처벌만 감형할 수 있습니다.")
            self.require_change(interaction, action, remaining_seconds)
            new_until = int(time.time()) + remaining_seconds
            if not action["timeout_applied_until"] or new_until >= action["timeout_applied_until"]:
                raise ValueError("기존 잔여 시간보다 짧게 지정하세요. 완전 해제는 /처벌취소를 사용하세요.")
            member = await interaction.guild.fetch_member(action["user_id"])
            protect_target(db.cursor(), interaction.user, member, "timeout")
            if not member.timed_out_until or abs(member.timed_out_until.timestamp() - action["timeout_applied_until"]) > 1:
                raise ValueError("현재 타임아웃이 변경되었거나 만료되어 자동 감형하지 않았습니다.")
            retained = remaining_timeout(db.cursor(), action, int(time.time())) or 0
            actual_until = max(new_until, retained)
            if not claim_operation(db, interaction.id, action_id, "reduce", interaction.user.id, reason):
                raise ValueError("이미 접수된 감형 요청입니다.")
            try:
                await member.timeout(datetime.fromtimestamp(actual_until, timezone.utc), reason=f"Nexus 처벌 #{action_id} 감형")
            except discord.HTTPException as error:
                finish_operation(db, interaction.id, action_id, "처벌 감형", interaction.user.id, reason, error=api_error(error))
                interaction.extras["audit_result"] = "failed"
                await interaction.followup.send("타임아웃 변경에 실패하여 감형 완료로 기록하지 않았습니다.", ephemeral=True)
            else:
                detail = f"{reason} / 해당 처벌 잔여 {remaining_seconds}초 / 실제 만료 {kst_time(actual_until)}"
                finish_operation(db, interaction.id, action_id, "처벌 감형", interaction.user.id, detail, {
                    "timeout_seconds": remaining_seconds, "timeout_applied_until": new_until,
                })
                await interaction.followup.send(f"처벌 #{action_id}를 잔여 {remaining_seconds}초로 감형했습니다. 다른 유효 제재는 유지됩니다.", ephemeral=True)
        await self.flush_logs()


async def setup(bot):
    """기존 자동 제재 Cog 다음 순서로 비재산 처벌 Cog를 등록한다."""
    await bot.add_cog(Punishments(bot))
