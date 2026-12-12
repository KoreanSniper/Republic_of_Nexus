"""단일 서버의 금지어 검사, 자동 경고·타임아웃과 관리자 검토를 제공한다."""

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from util.db_setup import db
from util.db_utils import insert_data, select_data, select_one, update_data
from util.embed import create_embed
from util.message_edits import edited_message, ignore_automated_edit, remember_message_author
from util.spam import EXEMPT_CHANNEL_ID, claim_spam, detect_spam, observe_message
from util.moderation import (
    audit_change, claim_message, find_violations, finish_action, format_matched_words, log_result,
    load_default_words, make_plan, normalize, remaining_timeout, transaction,
)

LOGGER = logging.getLogger(__name__)
MATCH_CHOICES = [app_commands.Choice(name="부분 일치", value="contains"),
                 app_commands.Choice(name="전체 단어 일치", value="exact")]
SANCTION_CHOICES = [app_commands.Choice(name="경고", value="warn"),
                    app_commands.Choice(name="타임아웃", value="timeout")]
STATUS_NAMES = {
    "pending": "처리 중", "success": "성공", "failed": "실패", "partial": "일부 처리",
    "not_requested": "요청 없음", "already_deleted": "이미 삭제됨",
    "skipped_protected": "보호 대상", "skipped_existing": "기존 타임아웃 유지",
    "deferred": "경제 기능 연동 대기", "invalid": "정책 오류", "interrupted": "실행 중단·검토 필요",
    "review": "관리자 검토 대기", "reviewed": "관리자 검토 완료",
    "scheduled": "예약됨",
}


def api_error(error):
    """Discord 응답 본문 대신 오류 종류와 코드만 안전하게 표시한다."""
    if isinstance(error, discord.HTTPException):
        return f"{type(error).__name__} · HTTP {error.status} · 코드 {error.code}"
    return type(error).__name__


def kst_time(timestamp):
    """저장된 UTC 타임스탬프를 한국 시간 문자열로 표시한다."""
    return datetime.fromtimestamp(timestamp, ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M:%S KST")


class Moderation(commands.Cog):
    """채팅 감지와 집행을 직렬화하고 관리 명령을 제공한다."""

    words = app_commands.Group(name="금지어", description="금지어와 예외 표현을 관리합니다.")
    reviews = app_commands.Group(name="채팅검토", description="자동 제재 내역과 오탐을 검토합니다.")
    management = app_commands.Group(name="채팅관리", description="채팅 자동 관리 설정을 변경합니다.")

    def __init__(self, bot):
        """봇과 집행 잠금을 저장한다."""
        self.bot = bot
        self.lock = asyncio.Lock()
        self.notification_lock = asyncio.Lock()
        self.exempt_channel_id = int(getattr(bot, "public_config", {}).get("SPAM_EXEMPT_CHANNEL_ID") or EXEMPT_CHANNEL_ID)

    async def cog_load(self):
        """누락된 기본 단어만 추가하고 중간 종료된 집행은 검토 대상으로 남긴다."""
        counts = load_default_words(db)
        LOGGER.info("기본 금지어 %s개, 예외 표현 %s개 추가", counts["words_added"], counts["exceptions_added"])
        with transaction(db) as cursor:
            rows = select_data(cursor, "moderation_actions", conditions={"status": "pending"})
            for row in rows:
                update_data(cursor, "moderation_actions", {"status": "interrupted"}, {"id": row["id"]})
                log_result(cursor, "재시작 복구", "interrupted", "외부 제재 성공 여부가 불명확하여 자동 재집행하지 않음", row["id"])

    def cog_unload(self):
        """Cog를 제거할 때 처벌 로그 재전송 작업을 종료한다."""
        self.punishment_log_worker.cancel()

    def build_punishment_log(self, log_id, payload):
        """사용자 지정 양식으로 실제 집행과 변경 결과를 간결하게 표시한다."""
        from util.log_embeds import cached_author, punishment_embed
        author = cached_author(self.bot, payload['action']['user_id'])
        author['bot_id'] = self.bot.user.id
        return punishment_embed(payload['action'], payload, author)

    def save_notification_error(self, rows, detail):
        """로그 전송 실패를 대기열에 남겨 제재 자체와 별도로 재시도한다."""
        with transaction(db) as cursor:
            for row in rows:
                cursor.execute(
                    "UPDATE moderation_notifications SET attempts=attempts+1,error=? WHERE log_id=? AND delivered_at IS NULL",
                    (detail[:1000], row["log_id"]),
                )
        LOGGER.warning("처벌 로그 전송 대기: %s", detail)

    async def flush_punishment_logs(self):
        """설정된 단일 서버의 처벌 채널에 미전송 임베드를 보내고 성공 여부를 저장한다."""
        async with self.notification_lock:
            rows = db.execute(
                "SELECT * FROM moderation_notifications WHERE delivered_at IS NULL ORDER BY log_id LIMIT 25"
            ).fetchall()
            if not rows:
                return
            channel_id = self.bot.punishment_channel_id
            if channel_id is None:
                self.save_notification_error(rows, "PUNISHMENT_CHANNEL_ID가 없거나 올바른 숫자가 아닙니다.")
                return
            try:
                channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
                if not isinstance(channel, (discord.TextChannel, discord.Thread)) or not self.is_target_guild(channel.guild):
                    raise ValueError("처벌 로그 채널은 지정된 서버의 텍스트 채널 또는 스레드여야 합니다.")
            except (discord.HTTPException, ValueError) as error:
                self.save_notification_error(rows, str(error) if isinstance(error, ValueError) else api_error(error))
                return
            for row in rows:
                try:
                    payload = json.loads(row["payload"])
                    if payload["action"]["guild_id"] != self.bot.target_guild.id:
                        raise ValueError("다른 서버의 제재 기록은 전송할 수 없습니다.")
                    message = await channel.send(
                        embed=self.build_punishment_log(row["log_id"], payload),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except (discord.HTTPException, ValueError) as error:
                    self.save_notification_error([row], str(error) if isinstance(error, ValueError) else api_error(error))
                    continue
                with transaction(db) as cursor:
                    update_data(cursor, "moderation_notifications", {
                        "delivered_at": int(time.time()), "message_id": message.id, "error": None,
                    }, {"log_id": row["log_id"]})

    @tasks.loop(seconds=30)
    async def punishment_log_worker(self):
        """채널 권한 오류나 일시적인 전송 실패로 누락된 처벌 로그를 다시 전송한다."""
        try:
            await self.flush_punishment_logs()
        except Exception:
            LOGGER.exception("처벌 로그 대기열 처리 오류: 다음 주기에 다시 시도합니다.")

    def is_target_guild(self, guild):
        """설정된 단일 서버에서 발생한 요청인지 판별한다."""
        return guild is not None and guild.id == self.bot.target_guild.id

    def require_access(self, interaction, review=False):
        """서버 소유자와 실제 관리 권한 또는 DB 관리 권한을 검사한다."""
        if not self.is_target_guild(interaction.guild) or not isinstance(interaction.user, discord.Member):
            raise app_commands.CheckFailure("지정된 서버 안에서만 사용할 수 있습니다.")
        member = interaction.user
        if member.id == interaction.guild.owner_id:
            return
        permissions = member.guild_permissions
        if permissions.administrator or permissions.manage_guild or (review and permissions.manage_messages):
            return
        flag = "can_revoke" if review else "can_manage_settings"
        cursor = db.cursor()
        for role in member.roles:
            allowed = select_one(cursor, "admin_permissions", {"role_id": role.id})
            if allowed and allowed[flag]:
                return
        raise app_commands.CheckFailure("이 채팅 관리 작업을 수행할 권한이 없습니다.")

    async def cog_app_command_error(self, interaction, error):
        """관리 명령 오류를 비공개로 안내하고 원문 없는 실패 기록을 남긴다."""
        original = getattr(error, "original", error)
        try:
            with transaction(db) as cursor:
                command_name = interaction.command.qualified_name if interaction.command else "알 수 없는 명령"
                log_result(cursor, "관리 명령 오류", "failed", f"{command_name}: {type(original).__name__}", actor_id=interaction.user.id)
        except Exception:
            LOGGER.error("채팅 관리 명령의 오류 기록을 DB에 저장하지 못했습니다.")
        if isinstance(original, (ValueError, app_commands.CheckFailure)):
            message = str(original)
        else:
            message = "처리 중 오류가 발생했습니다. 운영 로그와 채팅검토 내역을 확인하세요."
            LOGGER.exception("채팅 관리 명령 오류", exc_info=(type(original), original, original.__traceback__))
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    @commands.Cog.listener()
    async def on_ready(self):
        """실행 시 필요한 인텐트와 서버 권한의 누락을 운영 기록에 남긴다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        missing = []
        if not self.bot.intents.message_content:
            missing.append("Message Content Intent")
        if guild is None or guild.me is None:
            missing.append("지정 서버 또는 봇 멤버 정보")
        else:
            if not guild.me.guild_permissions.manage_messages:
                missing.append("메시지 관리 권한")
            if not guild.me.guild_permissions.moderate_members:
                missing.append("멤버 타임아웃 권한")
        with transaction(db) as cursor:
            log_result(cursor, "실행 권한 확인", "failed" if missing else "success",
                       ", ".join(missing) if missing else "코드 인텐트 및 서버 권한 확인; 채널별 권한은 집행 시 확인")
        if missing:
            LOGGER.warning("채팅 관리 설정 누락: %s", ", ".join(missing))
        if self.bot.punishment_channel_id is None:
            LOGGER.warning("PUNISHMENT_CHANNEL_ID를 설정하면 제재·경고 로그를 채널로 전송합니다.")
        if not self.punishment_log_worker.is_running():
            self.punishment_log_worker.start()

    @commands.Cog.listener()
    async def on_message(self, message):
        """새 메시지를 검사하며 기본 봇 명령 처리 이벤트는 덮어쓰지 않는다."""
        if self.is_target_guild(message.guild):
            remember_message_author(self.bot,message)
        await self.inspect_message(message)

    @commands.Cog.listener()
    async def on_message_edit(self, before, after):
        """캐시에 있는 메시지의 본문이 바뀌었을 때 다시 검사한다."""
        if before.content != after.content or [item.id for item in before.attachments] != [item.id for item in after.attachments]:
            await self.inspect_message(after,new=False)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        """캐시에 없는 수정 메시지만 가져와 검사하여 수정 우회를 방지한다."""
        if payload.guild_id != self.bot.target_guild.id or payload.cached_message is not None:
            return
        if "content" not in payload.data and "attachments" not in payload.data:
            return
        if ignore_automated_edit(self.bot,payload):
            return
        try:
            message = await edited_message(self.bot,payload)
            if message is not None and self.is_target_guild(message.guild):
                await self.inspect_message(message,new=False)
        except discord.NotFound:
            return
        except discord.HTTPException as error:
            with transaction(db) as cursor:
                log_result(cursor, "수정 메시지 조회", "failed", f"메시지 {payload.message_id}: {api_error(error)}")

    async def inspect_message(self, message, new=True):
        """봇·웹훅·DM·외부 서버를 제외하고 메시지당 집행을 한 번만 예약한다."""
        if not self.is_target_guild(message.guild) or message.author.bot or message.webhook_id:
            return
        async with self.lock:
            cursor = db.cursor()
            enabled = select_one(cursor, "settings", {"key": "moderation_enabled"})
            boxes=self.bot.get_cog('RandomBoxes')
            moderation_enabled=bool(enabled and enabled['value']=='1')
            if not moderation_enabled and boxes is None:
                return
            already=select_one(cursor, "moderation_actions", {"message_id": message.id})
            if already and boxes is None:
                return
            stamp = time.time()
            delete_only = message.channel.id == self.exempt_channel_id
            recent = observe_message(db, message, stamp, self.exempt_channel_id)
            detection = await asyncio.to_thread(detect_spam, recent, message.id, message.content or "", stamp) if recent is not None else None
            if boxes is not None:
                try:boxes.record_message(message,detection,new=new)
                except Exception:LOGGER.exception('랜덤박스 메시지 집계 실패')
            if not moderation_enabled or already:return
            if detection:
                claimed = claim_spam(db, message, detection, stamp, delete_only=delete_only)
                if claimed is None:
                    return
                action_id, plan = claimed
            else:
                if delete_only:
                    return
                rules = find_violations(cursor, message.content or "")
                if not rules:
                    return
                plan = make_plan(rules)
                action_id = claim_message(db, message, rules, plan)
            if action_id is None:
                return
            try:
                await self.enforce(message, action_id, plan)
            except Exception as error:
                # API 성공 후 DB 저장 전에 중단됐을 수도 있으므로 재집행하지 않는다.
                with transaction(db) as write_cursor:
                    update_data(write_cursor, "moderation_actions", {"status": "interrupted"}, {"id": action_id})
                    log_result(write_cursor, "삭제 전용 처리 오류" if delete_only else "집행 예외", "interrupted", api_error(error), action_id)
                LOGGER.exception("채팅 집행 #%s 처리 중단", action_id)
            if delete_only:
                return
            try:
                await self.flush_punishment_logs()
            except Exception:
                LOGGER.exception("처벌 로그 즉시 전송 실패: 대기열에서 다시 시도합니다.")
        news = self.bot.get_cog("LocalNews")
        if news:
            try:
                await news.flush()
            except Exception:
                LOGGER.exception("지역뉴스 즉시 전송 실패: 기사 대기열에서 다시 시도합니다.")

    async def delete_spam_messages(self, message, action_id, plan, outcome):
        """도배 묶음의 관련 메시지만 추가 GET 없이 삭제하고 개별 실패를 기록한다."""
        failed, deleted = False, 0
        for item in plan["delete_targets"]:
            if (item["channel_id"] == self.exempt_channel_id) != bool(plan.get("delete_only")):
                continue
            try:
                if item["message_id"] == message.id:
                    await message.delete()
                else:
                    channel = self.bot.get_channel(item["channel_id"]) or await self.bot.fetch_channel(item["channel_id"])
                    if not self.is_target_guild(channel.guild):
                        raise ValueError("다른 서버의 메시지는 삭제할 수 없습니다.")
                    await channel.get_partial_message(item["message_id"]).delete()
                deleted += 1
            except discord.NotFound:
                deleted += 1
            except (discord.HTTPException, ValueError) as error:
                failed = True
                self.record_failure(action_id, "도배 메시지 삭제", error)
        outcome["delete_status"] = "failed" if failed else "success"
        with transaction(db) as cursor:
            log_result(cursor, "도배 메시지 정리", "partial" if failed else "success", f"관련 메시지 {deleted}개 삭제·이미 삭제됨", action_id)

    async def enforce(self, message, action_id, plan):
        """삭제·제재·안내를 각각 집행하고 실제 결과를 독립적으로 기록한다."""
        if 'spam_count' not in plan and not plan.get('delete_only'):
            # 단어 일치만으로 구성요건·예외·고의를 확정하지 않는다.
            plan = {**plan, 'kind':'review', 'seconds':0, 'delete':False,
                    'fine_eligible':False, 'review_rule_ids':plan.get('fine_rule_ids',[])}
            with transaction(db) as cursor:
                update_data(cursor,'moderation_actions',{'punishment_type':'review','timeout_seconds':0},{'id':action_id})
        from util.config_values import automatic_fine
        fine_amount=automatic_fine(plan)
        if plan.get("delete_only"):
            outcome = {"sanction_status":"not_requested", "notice_status":"not_requested"}
            await self.delete_spam_messages(message, action_id, plan, outcome)
            outcome.update(status="success" if outcome["delete_status"] == "success" else "failed", finished_at=int(time.time()))
            with transaction(db) as cursor:
                update_data(cursor, "moderation_actions", outcome, {"id":action_id})
            return
        if plan.get("review_required"):
            with transaction(db) as cursor:
                log_result(cursor, "검토 대상 감지", "review", "24시간 도배 5회 이상 · 타임아웃 집행 후 관리자 검토 필요", action_id)
        if plan["review_rule_ids"]:
            with transaction(db) as cursor:
                log_result(cursor, "검토 대상 감지", "review",
                           "검토 전용 규칙: " + ", ".join(map(str, plan["review_rule_ids"])), action_id)
        if plan["kind"] == "review":
            finish_action(db, action_id, {
                "delete_status": "not_requested", "sanction_status": "review",
                "notice_status": "not_requested", "status": "review", "finished_at": int(time.time()),
            }, self.bot.user.id)
            return
        outcome = {"delete_status": "not_requested", "sanction_status": "pending", "notice_status": "pending"}
        if plan.get("delete_targets"):
            await self.delete_spam_messages(message, action_id, plan, outcome)
        elif plan["delete"]:
            try:
                await message.delete()
                outcome["delete_status"] = "success"
            except discord.NotFound:
                outcome["delete_status"] = "already_deleted"
            except discord.HTTPException as error:
                outcome["delete_status"] = "failed"
                self.record_failure(action_id, "메시지 삭제", error)
        if plan["kind"] == "timeout":
            await self.apply_timeout(message, action_id, plan["seconds"], outcome)
        elif plan["kind"] in ("deferred", "invalid"):
            outcome["sanction_status"] = plan["kind"]

        if plan["errors"] or plan["deferred_fine"]:
            detail = "; ".join(plan["errors"])
            if plan["deferred_fine"]:
                detail += " 경제 단계 미완료로 범칙금은 부과하지 않음."
            with transaction(db) as cursor:
                log_result(cursor, "제재 정책", "deferred" if plan["deferred_fine"] else "failed", detail, action_id)

        await self.send_notice(message, action_id, plan, outcome)
        if plan["kind"] == "warn":
            outcome["sanction_status"] = outcome["notice_status"]
        statuses = [outcome["sanction_status"], outcome["notice_status"]]
        if plan["delete"]:
            statuses.append(outcome["delete_status"])
        completed = {"success", "already_deleted"}
        if all(status in completed for status in statuses) and not plan["errors"] and not plan["deferred_fine"]:
            outcome["status"] = "success"
        elif any(status in completed for status in statuses):
            outcome["status"] = "partial"
        else:
            outcome["status"] = "failed"
        outcome["finished_at"] = int(time.time())
        finish_action(db, action_id, outcome, self.bot.user.id)
        if fine_amount:
            try:
                await self.apply_automatic_fine(message,action_id,fine_amount)
            except Exception as error:
                self.record_failure(action_id,'자동 벌금',error)

    async def apply_automatic_fine(self,message,action_id,amount):
        """기존 벌금 원장·미납 납부 버튼을 재사용하고 DM 실패로 다시 징수하지 않는다."""
        from util.fines import levy_automatic_fine
        from util.economy import nex
        fines=self.bot.get_cog('Fines')
        if fines is None:raise ValueError('벌금 처리기가 준비되지 않았습니다.')
        member=message.author
        if not isinstance(member,discord.Member):member=await message.guild.fetch_member(member.id)
        if member.bot or member.id==message.guild.owner_id or member.guild_permissions.administrator:
            with transaction(db) as cursor:log_result(cursor,'자동 벌금','skipped_protected','서버 소유자·관리자·봇 보호',action_id,self.bot.user.id)
            return
        async with fines.economy.lock:
            result,created=levy_automatic_fine(db,action_id,amount,self.bot.user.id,int(time.time()))
        if not created:return
        embed=create_embed('⚖️ 자동제재 벌금 안내',f'벌금: **{nex(result["amount"])}**\n납부액: {nex(result["paid"])}\n미납액: {nex(result["due"])}\n처벌 번호: #{result["action_id"]}\n사유: 자동제재 #{action_id}와 연결된 규칙 위반')
        status='success'
        try:
            kwargs=dict(embed=embed,allowed_mentions=discord.AllowedMentions.none())
            if result['due']:kwargs['view']=fines.payment_view(message.author.id)
            await member.send(**kwargs)
        except discord.HTTPException:status='failed'
        with transaction(db) as cursor:
            update_data(cursor,'moderation_actions',{'notice_status':status},{'id':result['action_id']})
            log_result(cursor,'벌금 안내',status,'자동 벌금 DM 결과',result['action_id'],self.bot.user.id)

    def record_failure(self, action_id, event, error):
        """특정 외부 집행의 실패를 성공 처리하지 않고 별도 기록한다."""
        with transaction(db) as cursor:
            log_result(cursor, event, "failed", api_error(error), action_id)

    async def apply_timeout(self, message, action_id, seconds, outcome):
        """역할 계층과 기존 제재를 보호하면서 허용된 타임아웃을 적용한다."""
        guild = message.guild
        member = message.author
        if not isinstance(member, discord.Member):
            try:
                member = await guild.fetch_member(member.id)
            except discord.HTTPException as error:
                outcome["sanction_status"] = "failed"
                self.record_failure(action_id, "대상 멤버 조회", error)
                return
        me = guild.me
        if member.id == guild.owner_id or member.guild_permissions.administrator:
            outcome["sanction_status"] = "skipped_protected"
            return
        if not me or not me.guild_permissions.moderate_members or me.top_role <= member.top_role:
            outcome["sanction_status"] = "failed"
            with transaction(db) as cursor:
                log_result(cursor, "타임아웃", "failed", "멤버 타임아웃 권한 또는 역할 순서 부족", action_id)
            return
        until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        previous = member.timed_out_until
        if previous and previous >= until:
            outcome["sanction_status"] = "skipped_existing"
            return
        outcome["previous_timeout_until"] = int(previous.timestamp()) if previous else None
        # 외부 요청 전에 예상 만료일을 남겨 중간 종료의 수동 검토를 돕는다.
        with transaction(db) as cursor:
            update_data(cursor, "moderation_actions", {
                "previous_timeout_until": outcome["previous_timeout_until"],
                "timeout_applied_until": int(until.timestamp()),
            }, {"id": action_id})
        try:
            action = select_one(db.cursor(), "moderation_actions", {"id": action_id})
            await member.timeout(until, reason=f"Nexus 채팅 자동 제재 #{action_id}: {action['reason']}"[:500])
            outcome["sanction_status"] = "success"
            outcome["timeout_applied_until"] = int(until.timestamp())
        except discord.HTTPException as error:
            outcome["sanction_status"] = "failed"
            self.record_failure(action_id, "타임아웃", error)

    async def send_notice(self, message, action_id, plan, outcome):
        """위반 사유와 실제 집행 결과를 안내하며 채널 전송 실패 시 DM을 시도한다."""
        sanction = "경고" if plan["kind"] == "warn" else STATUS_NAMES.get(outcome["sanction_status"], outcome["sanction_status"])
        if plan["kind"] == "timeout" and outcome["sanction_status"] == "success":
            sanction = f"타임아웃 {plan['seconds']}초"
        embed = create_embed(
            title="채팅 규정 안내",
            description=(f"대상: <@{message.author.id}>\n사유: {plan.get('reason', '금지 단어 규정 위반')}\n"
                         f"삭제: {STATUS_NAMES.get(outcome['delete_status'], outcome['delete_status'])}\n"
                         f"제재: {sanction}\n처리 번호: #{action_id}\n오탐이 의심되면 처리 번호와 함께 관리자에게 검토를 요청하세요."),
            color=discord.Color.orange(),
        )
        try:
            await message.channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            outcome["notice_status"] = "success"
            return
        except discord.HTTPException as error:
            self.record_failure(action_id, "채널 안내", error)
        try:
            await message.author.send(embed=embed)
            outcome["notice_status"] = "success"
        except discord.HTTPException as error:
            outcome["notice_status"] = "failed"
            self.record_failure(action_id, "개인 안내", error)

    @words.command(name="추가", description="부분 또는 전체 단어 일치 정책을 등록합니다.")
    @app_commands.choices(match_type=MATCH_CHOICES, punishment_type=SANCTION_CHOICES)
    async def add_word(self, interaction: discord.Interaction, word: str,
                       match_type: app_commands.Choice[str], punishment_type: app_commands.Choice[str],
                       delete_message: bool, timeout_seconds: app_commands.Range[int, 0, 2419200] = 0):
        """관리자가 명시한 삭제 여부와 제재 정책으로 금지어를 등록하거나 재활성화한다."""
        self.require_access(interaction)
        word = word.strip()
        if not normalize(word) or len(word) > 100:
            raise ValueError("금지어는 비어 있지 않은 100자 이하 표현이어야 합니다.")
        if punishment_type.value == "timeout" and timeout_seconds == 0:
            raise ValueError("타임아웃은 1초~28일의 시간을 직접 지정하세요.")
        async with self.lock:
            with transaction(db) as cursor:
                existing = None
                for row in select_data(cursor, "banned_words"):
                    if normalize(row["word"]) == normalize(word):
                        existing = row
                        break
                values = {"word": word, "match_type": match_type.value,
                          "punishment_type": punishment_type.value, "fine": 0,
                          "timeout_seconds": timeout_seconds if punishment_type.value == "timeout" else 0,
                          "delete_message": int(delete_message), "is_active": 1}
                if existing:
                    update_data(cursor, "banned_words", values, {"id": existing["id"]})
                    rule_id = existing["id"]
                else:
                    values["created_at"] = int(time.time())
                    rule_id = insert_data(cursor, "banned_words", values)
                audit_change(cursor, interaction.user.id, "금지어 정책 저장", f"규칙 #{rule_id}")
        await interaction.response.send_message(f"금지어 정책 #{rule_id}를 저장했습니다.", ephemeral=True)

    @words.command(name="삭제", description="기록을 보존한 채 금지어 정책을 비활성화합니다.")
    async def remove_word(self, interaction: discord.Interaction, rule_id: app_commands.Range[int, 1]):
        """기존 집행 기록을 유지하면서 해당 금지어 정책만 비활성화한다."""
        self.require_access(interaction)
        async with self.lock:
            with transaction(db) as cursor:
                if not update_data(cursor, "banned_words", {"is_active": 0}, {"id": rule_id}):
                    raise ValueError("해당 금지어 정책이 없습니다.")
                audit_change(cursor, interaction.user.id, "금지어 정책 비활성화", f"규칙 #{rule_id}")
        await interaction.response.send_message(f"정책 #{rule_id}를 비활성화했습니다.", ephemeral=True)

    @words.command(name="목록", description="등록된 금지어 정책을 비공개로 확인합니다.")
    async def list_words(self, interaction: discord.Interaction, page: app_commands.Range[int, 1] = 1):
        """금지어와 예외 정책을 관리자에게 페이지별로 보여 준다."""
        self.require_access(interaction)
        rows = db.execute("SELECT * FROM banned_words ORDER BY id LIMIT 10 OFFSET ?", ((page - 1) * 10,)).fetchall()
        lines = []
        for row in rows:
            exceptions = select_data(db.cursor(), "banned_word_exceptions", conditions={"rule_id": row["id"]})
            lines.append(f"#{row['id']} {discord.utils.escape_markdown(row['word'])}\n"
                         f"{row['match_type']} · {row['punishment_type']} · {row['timeout_seconds']}초 · "
                         f"삭제 {bool(row['delete_message'])} · 활성 {bool(row['is_active'])}\n"
                         f"개별 예외 ID: {', '.join(str(e['id']) for e in exceptions) or '없음'}")
        global_exceptions = select_data(db.cursor(), "banned_word_exceptions", conditions={"rule_id": None})
        lines.append("공통 예외 ID: " + (", ".join(str(e["id"]) for e in global_exceptions) or "없음"))
        await interaction.response.send_message(embed=create_embed(f"금지어 정책 · {page}페이지", "\n\n".join(lines)[:3900]), ephemeral=True)

    @words.command(name="예외추가", description="예외 표현의 해당 부분만 금지어 감지에서 제외합니다.")
    @app_commands.choices(match_type=MATCH_CHOICES)
    async def add_exception(self, interaction: discord.Interaction, word: str,
                            match_type: app_commands.Choice[str], rule_id: app_commands.Range[int, 1] | None = None):
        """전체 정책 또는 지정 정책에 정상 표현 예외를 등록한다."""
        self.require_access(interaction)
        word = word.strip()
        if not normalize(word) or len(word) > 100:
            raise ValueError("예외 표현은 비어 있지 않은 100자 이하 문자열이어야 합니다.")
        async with self.lock:
            with transaction(db) as cursor:
                if rule_id is not None and not select_one(cursor, "banned_words", {"id": rule_id}):
                    raise ValueError("해당 금지어 정책이 없습니다.")
                conditions = {"rule_id": rule_id, "word": word, "match_type": match_type.value}
                if select_one(cursor, "banned_word_exceptions", conditions):
                    raise ValueError("이미 등록된 예외 표현입니다.")
                exception_id = insert_data(cursor, "banned_word_exceptions", {**conditions, "created_at": int(time.time())})
                audit_change(cursor, interaction.user.id, "금지어 예외 추가", f"예외 #{exception_id} / 규칙 {rule_id}")
        await interaction.response.send_message(f"예외 #{exception_id}를 등록했습니다.", ephemeral=True)

    @words.command(name="예외삭제", description="등록된 예외 표현을 삭제합니다.")
    async def remove_exception(self, interaction: discord.Interaction, exception_id: app_commands.Range[int, 1]):
        """예외 표현을 삭제하고 관리자 변경 기록을 남긴다."""
        self.require_access(interaction)
        async with self.lock:
            with transaction(db) as cursor:
                changed = cursor.execute("DELETE FROM banned_word_exceptions WHERE id=?", (exception_id,)).rowcount
                if not changed:
                    raise ValueError("해당 예외가 없습니다.")
                audit_change(cursor, interaction.user.id, "금지어 예외 삭제", f"예외 #{exception_id}")
        await interaction.response.send_message("예외 표현을 삭제했습니다.", ephemeral=True)

    @words.command(name="예외목록", description="공통 및 개별 정책의 예외 표현을 확인합니다.")
    async def list_exceptions(self, interaction: discord.Interaction, page: app_commands.Range[int, 1] = 1):
        """예외 표현의 내용과 적용 범위를 관리자에게 비공개로 표시한다."""
        self.require_access(interaction)
        rows = db.execute("SELECT * FROM banned_word_exceptions ORDER BY id LIMIT 10 OFFSET ?", ((page - 1) * 10,)).fetchall()
        lines = []
        for row in rows:
            scope = f"규칙 #{row['rule_id']}" if row["rule_id"] is not None else "모든 규칙"
            word = discord.utils.escape_markdown(row["word"])
            lines.append(f"#{row['id']} {word}\n범위: {scope} · 일치 방식: {row['match_type']}")
        await interaction.response.send_message(embed=create_embed(f"금지어 예외 · {page}페이지", "\n\n".join(lines) or "예외 표현이 없습니다."), ephemeral=True)

    @management.command(name="활성화", description="자동 채팅 관리를 켜거나 끕니다.")
    async def toggle(self, interaction: discord.Interaction, enabled: bool):
        """정책을 지우지 않고 자동 채팅 관리의 활성 상태를 변경한다."""
        self.require_access(interaction)
        async with self.lock:
            with transaction(db) as cursor:
                update_data(cursor, "settings", {"value": "1" if enabled else "0"}, {"key": "moderation_enabled"})
                audit_change(cursor, interaction.user.id, "채팅 관리 활성화 변경", str(enabled))
        await interaction.response.send_message(f"자동 채팅 관리: {'켜짐' if enabled else '꺼짐'}", ephemeral=True)

    @reviews.command(name="목록", description="자동 제재의 실제 집행 결과를 확인합니다.")
    async def list_actions(self, interaction: discord.Interaction, page: app_commands.Range[int, 1] = 1):
        """성공·실패·중단된 집행을 관리자에게 최신순으로 보여 준다."""
        self.require_access(interaction, review=True)
        rows = db.execute("SELECT * FROM moderation_actions ORDER BY id DESC LIMIT 10 OFFSET ?", ((page - 1) * 10,)).fetchall()
        lines = [f"#{row['id']} · 사용자 {row['user_id']} · {kst_time(row['created_at'])}\n"
                 f"결과: {STATUS_NAMES.get(row['status'], row['status'])} · 오탐 정정: {bool(row['is_false_positive'])}\n"
                 f"삭제: {STATUS_NAMES.get(row['delete_status'], row['delete_status'])} / "
                 f"제재: {STATUS_NAMES.get(row['sanction_status'], row['sanction_status'])}" for row in rows]
        await interaction.response.send_message(embed=create_embed(f"채팅 관리 기록 · {page}페이지", "\n\n".join(lines) or "기록이 없습니다."), ephemeral=True)

    @reviews.command(name="상세", description="특정 자동 제재와 실패 원인을 확인합니다.")
    async def action_detail(self, interaction: discord.Interaction, action_id: app_commands.Range[int, 1]):
        """메시지 본문 없이 감지 금지어·규칙 번호·처리 로그를 관리자에게 보여 준다."""
        self.require_access(interaction, review=True)
        row = select_one(db.cursor(), "moderation_actions", {"id": action_id})
        if not row:
            raise ValueError("해당 처리 번호가 없습니다.")
        logs = db.execute("SELECT * FROM moderation_logs WHERE action_id=? ORDER BY id DESC LIMIT 12", (action_id,)).fetchall()
        body = (f"사용자 {row['user_id']} · 채널 {row['channel_id']} · 메시지 {row['message_id']}\n"
                f"[원본 메시지 보기](https://discord.com/channels/{row['guild_id']}/{row['channel_id']}/{row['message_id']})\n"
                f"발생: {kst_time(row['created_at'])}\n규칙 ID: {row['rule_ids']}\n"
                f"감지된 금지어: {format_matched_words(row, db.cursor(), limit=900)}\n"
                f"최종 결과: {STATUS_NAMES.get(row['status'], row['status'])}\n"
                f"오탐 정정: {bool(row['is_false_positive'])}\n정정 사유: {row['review_reason'] or '없음'}\n\n")
        body += "\n".join(f"{log['event']}: {log['result']} · {log['detail']}" for log in logs)
        await interaction.response.send_message(embed=create_embed(f"자동 제재 #{action_id}", body[:3900]), ephemeral=True)

    @reviews.command(name="대기", description="자동 처벌하지 않은 검토 대상과 미확인 감지를 확인합니다.")
    async def pending_reviews(self, interaction: discord.Interaction, page: app_commands.Range[int, 1] = 1):
        """검토 전용 단어가 감지된 메시지만 관리자에게 비공개 목록으로 보여 준다."""
        self.require_access(interaction, review=True)
        rows = db.execute(
            "SELECT a.* FROM moderation_actions a WHERE a.reviewed_at IS NULL "
            "AND a.is_false_positive=0 AND (a.punishment_type='review' OR EXISTS "
            "(SELECT 1 FROM moderation_logs l WHERE l.action_id=a.id AND l.event='검토 대상 감지')) "
            "ORDER BY a.id DESC LIMIT 10 OFFSET ?", ((page - 1) * 10,),
        ).fetchall()
        lines = []
        for row in rows:
            link = f"https://discord.com/channels/{row['guild_id']}/{row['channel_id']}/{row['message_id']}"
            lines.append(f"#{row['id']} · 사용자 {row['user_id']} · {kst_time(row['created_at'])}\n"
                         f"규칙 ID: {row['rule_ids']} · {STATUS_NAMES.get(row['sanction_status'], row['sanction_status'])}\n"
                         f"[원본 메시지]({link})")
        await interaction.response.send_message(
            embed=create_embed(f"관리자 검토 대기 · {page}페이지", "\n\n".join(lines) or "대기 중인 검토가 없습니다."),
            ephemeral=True,
        )

    @reviews.command(name="확인", description="검토 내용을 기록하고 대기 목록에서 처리 완료합니다.")
    async def acknowledge_review(self, interaction: discord.Interaction, action_id: app_commands.Range[int, 1], reason: str):
        """관리자 검토 의견만 저장하며 경고나 타임아웃을 자동으로 집행하지 않는다."""
        self.require_access(interaction, review=True)
        reason = reason.strip()
        if not reason or len(reason) > 1000:
            raise ValueError("검토 내용을 1~1000자로 입력하세요.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            with transaction(db) as cursor:
                action = select_one(cursor, "moderation_actions", {"id": action_id})
                if not action:
                    raise ValueError("해당 처리 번호가 없습니다.")
                if action["reviewed_at"] is not None:
                    raise ValueError("이미 검토한 기록입니다.")
                if action["status"] in ("pending", "interrupted"):
                    raise ValueError("집행 결과가 확정되지 않았습니다. 실제 상태를 먼저 수동 확인하세요.")
                review_log = select_one(cursor, "moderation_logs", {"action_id": action_id, "event": "검토 대상 감지"})
                if action["punishment_type"] != "review" and not review_log:
                    raise ValueError("검토 전용 단어로 감지된 기록이 아닙니다.")
                values = {"reviewed_by": interaction.user.id, "reviewed_at": int(time.time()), "review_reason": reason}
                if action["punishment_type"] == "review":
                    values["status"] = "reviewed"
                update_data(cursor, "moderation_actions", values, {"id": action_id})
                log_result(cursor, "관리자 검토 확인", "success", reason, action_id, interaction.user.id)
                audit_change(cursor, interaction.user.id, "채팅 감지 검토 완료", f"처리 #{action_id}: {reason}", action["user_id"])
        await interaction.followup.send("검토 내용을 저장했습니다. 이 작업으로 추가 처벌은 집행하지 않았습니다.", ephemeral=True)

    async def undo_timeout(self, action):
        """봇이 적용한 만료 시각과 일치할 때만 타임아웃을 이전 상태로 되돌린다."""
        if action["punishment_type"] != "timeout" or action["sanction_status"] != "success":
            return "해제할 자동 타임아웃이 없습니다."
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            raise ValueError("지정 서버를 찾을 수 없습니다.")
        try:
            member = await guild.fetch_member(action["user_id"])
        except discord.NotFound:
            return "서버를 떠난 사용자입니다."
        current = member.timed_out_until
        expected = action["timeout_applied_until"]
        if not current or current.timestamp() <= time.time():
            return "타임아웃이 이미 만료되었거나 해제되어 있습니다."
        if expected is None or abs(current.timestamp() - expected) > 1:
            return "이후 변경된 타임아웃을 보호하여 현재 제재는 유지했습니다."
        other = db.execute(
            "SELECT id FROM moderation_actions WHERE user_id=? AND id!=? AND is_false_positive=0 AND is_revoked=0 "
            "AND sanction_status='success' AND timeout_applied_until>=? AND created_at>=? LIMIT 1",
            (action["user_id"], action["id"], expected, action["created_at"]),
        ).fetchone()
        if other:
            return "다른 자동 제재를 보호하여 현재 타임아웃은 유지했습니다."
        previous = remaining_timeout(db.cursor(), action, int(time.time()))
        until = datetime.fromtimestamp(previous, timezone.utc) if previous else None
        await member.timeout(until, reason=f"Nexus 자동 제재 #{action['id']} 오탐 정정")
        return "기존 타임아웃을 복구했습니다." if until else "자동 타임아웃을 해제했습니다."

    @reviews.command(name="정정", description="오탐을 기록하고 해당 자동 타임아웃만 가능한 범위에서 해제합니다.")
    async def correct_action(self, interaction: discord.Interaction, action_id: app_commands.Range[int, 1], reason: str):
        """실제 해제 실패를 숨기지 않고 오탐 정정과 기존 처벌 취소를 기록한다."""
        self.require_access(interaction, review=True)
        reason = reason.strip()
        if not reason or len(reason) > 1000:
            raise ValueError("정정 사유를 1~1000자로 입력하세요.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            action = select_one(db.cursor(), "moderation_actions", {"id": action_id})
            if not action:
                raise ValueError("해당 처리 번호가 없습니다.")
            if action.get("source") == "manual":
                raise ValueError("수동 처벌은 /처벌취소에서 해당 처벌 권한으로 변경하세요.")
            if action["is_false_positive"]:
                raise ValueError("이미 오탐 정정된 기록입니다.")
            if action["status"] in ("pending", "interrupted"):
                raise ValueError("집행 결과가 확정되지 않았습니다. Discord 실제 상태를 먼저 수동 확인하세요.")
            try:
                result = await self.undo_timeout(action)
            except discord.HTTPException as error:
                self.record_failure(action_id, "오탐 타임아웃 해제", error)
                interaction.extras["audit_result"] = "failed"
                await interaction.followup.send("Discord 제재 해제에 실패했습니다. 정정 완료로 기록하지 않았습니다.", ephemeral=True)
                return
            stamp = int(time.time())
            with transaction(db) as cursor:
                update_data(cursor, "moderation_actions", {
                    "is_false_positive": 1, "reviewed_by": interaction.user.id,
                    "reviewed_at": stamp, "review_reason": reason,
                    "status": "reviewed" if action["punishment_type"] == "review" else action["status"],
                    "is_revoked": 1, "revoked_by": interaction.user.id,
                    "revoked_at": stamp, "revoke_reason": reason,
                }, {"id": action_id})
                if action["punishment_id"]:
                    update_data(cursor, "punishments", {
                        "is_revoked": 1, "revoked_by": interaction.user.id,
                        "revoked_at": stamp, "revoke_reason": reason,
                    }, {"id": action["punishment_id"]})
                log_result(cursor, "오탐 정정", "success", f"{reason} / {result}", action_id, interaction.user.id)
                audit_change(cursor, interaction.user.id, "자동 제재 오탐 정정", f"처리 #{action_id}: {reason}", action["user_id"])
        await interaction.followup.send(f"오탐으로 정정했습니다. {result}\n이미 삭제된 메시지는 복원되지 않습니다.", ephemeral=True)


async def setup(bot):
    """기존 봇에 채팅 관리 Cog를 등록한다."""
    await bot.add_cog(Moderation(bot))
