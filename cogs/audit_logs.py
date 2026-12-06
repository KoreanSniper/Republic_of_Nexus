"""메시지 작성·수정·삭제와 슬래시 명령 처리 결과를 지정 채널에 기록한다."""

import asyncio
import json
import logging
import time

import discord
from discord.ext import commands, tasks

from cogs.moderation import api_error
from util.audit_logs import command_name, command_arguments, enqueue_audit, redact_content
from util.log_embeds import attachment_metadata, cached_author, log_author, log_text, log_time
from util.db_setup import db
from util.db_utils import insert_data, select_one, update_data
from util.message_edits import edited_message, ignore_automated_edit, remember_message_author
from util.moderation import transaction

LOGGER = logging.getLogger(__name__)


class AuditLogs(commands.Cog):
    """가려진 메시지 상태와 영속 대기열을 이용해 운영 로그를 전송한다."""

    def __init__(self, bot):
        """봇과 로그 전송 잠금을 저장한다."""
        self.bot = bot
        self.delivery_lock = asyncio.Lock()

    def cog_unload(self):
        """Cog를 제거하면 로그 전송 작업을 종료한다."""
        self.delivery_worker.cancel()

    def accepts_channel(self, guild_id, channel_id):
        """DM·외부 서버와 상세 운영 로그 채널을 메시지 수집에서 제외한다."""
        excluded = {self.bot.message_log_channel_id, self.bot.command_log_channel_id, self.bot.punishment_channel_id}
        return guild_id == self.bot.target_guild.id and channel_id not in excluded

    def safe_content(self, content):
        """본문에서 현재 봇 토큰과 알려진 비밀값 표현을 가린다."""
        return redact_content(content, getattr(self.bot.http, "token", None))[:4000]

    def snapshot(self, message):
        """파일을 열지 않고 작성자·가려진 본문·첨부 이름과 이미지 주소를 수집한다."""
        return {
            "message_id": message.id, "guild_id": message.guild.id,
            "channel_id": message.channel.id, "user_id": message.author.id,
            "content": self.safe_content(message.content), "attachment_count": len(message.attachments),
            "source_created_at": int(message.created_at.timestamp()), "updated_at": int(time.time()), "revision": 0,
            "author_name": self.safe_content(getattr(message.author, 'display_name', str(message.author.id))),
            "avatar_url": str(message.author.display_avatar.url) if getattr(message.author, 'display_avatar', None) else None,
            "attachments": json.dumps(attachment_metadata(message.attachments), ensure_ascii=False),
        }

    def record_command(self, interaction, phase, error_type=None):
        """슬래시 명령의 실행자·결과와 비밀값을 가린 일반 인자를 저장한다."""
        if interaction.guild_id != self.bot.target_guild.id:
            return
        key_phase = "start" if phase == "started" else "result"
        payload = {
            "command": command_name(interaction), "user_id": interaction.user.id,
            "channel_id": interaction.channel_id, "interaction_id": interaction.id,
            "phase": phase, "error_type": error_type, "at": int(time.time()),
            "arguments": command_arguments(interaction, getattr(self.bot.http, 'token', None)),
            "author_name": self.safe_content(interaction.user.display_name),
            "avatar_url": str(interaction.user.display_avatar.url),
        }
        with transaction(db) as cursor:
            enqueue_audit(cursor, f"command:{interaction.id}:{key_phase}", "command", payload)

    @commands.Cog.listener()
    async def on_app_command_completion(self, interaction, command):
        """콜백 완료와 명시적으로 전달된 실제 처리 실패·확인 대기 상태를 기록한다."""
        result = interaction.extras.get("audit_result", "completed")
        if result not in ("completed", "failed", "partial", "confirmation"):
            result = "completed"
        self.record_command(interaction, result)

    @commands.Cog.listener()
    async def on_ready(self):
        """재접속 때 작업을 중복 등록하지 않고 미전송 로그 처리를 시작한다."""
        if self.bot.message_log_channel_id is None:
            LOGGER.warning("MESSAGE_LOG_CHANNEL_ID가 없어 메시지 로그 전송이 대기합니다.")
        if self.bot.command_log_channel_id is None:
            LOGGER.warning("COMMAND_LOG_CHANNEL_ID가 없어 명령어 로그 전송이 대기합니다.")
        if not self.delivery_worker.is_running():
            self.delivery_worker.start()

    @commands.Cog.listener()
    async def on_message(self, message):
        """대상 서버의 사람 메시지 작성 기록과 가려진 상태를 한 번 저장한다."""
        if not message.guild or not self.accepts_channel(message.guild.id, message.channel.id):
            return
        remember_message_author(self.bot,message)
        if message.author.bot or message.webhook_id:
            return
        snapshot = self.snapshot(message)
        with transaction(db) as cursor:
            if not select_one(cursor, "audit_message_cache", {"message_id": message.id}):
                insert_data(cursor, "audit_message_cache", snapshot)
            enqueue_audit(cursor, f"message:{message.id}:create", "message", {
                **snapshot, "event": "create", "at": int(time.time()), "content_available": True,
            })

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        """캐시 여부와 관계없이 본문·첨부 변경을 기록하며 동일 상태 중복은 제외한다."""
        if not self.accepts_channel(payload.guild_id, payload.channel_id):
            return
        if "content" not in payload.data and "attachments" not in payload.data:
            return
        if ignore_automated_edit(self.bot,payload):
            return
        previous = select_one(db.cursor(), "audit_message_cache", {"message_id": payload.message_id})
        cached = payload.cached_message
        if cached and (cached.author.bot or cached.webhook_id):
            return
        if previous is None and cached:
            previous = self.snapshot(cached)
        if previous is None:
            if (payload.data.get("author") or {}).get("bot"):
                return
            try:
                message = await edited_message(self.bot,payload)
            except discord.HTTPException:
                author = payload.data.get("author") or {}
                edited_at = payload.data.get("edited_timestamp") or str(time.time_ns())
                with transaction(db) as cursor:
                    enqueue_audit(cursor, f"message:{payload.message_id}:edit:unknown:{edited_at}", "message", {
                        "message_id": payload.message_id, "guild_id": payload.guild_id,
                        "channel_id": payload.channel_id, "user_id": author.get("id"),
                        "content": self.safe_content(payload.data["content"]) if "content" in payload.data else None,
                        "attachment_count": len(payload.data["attachments"]) if "attachments" in payload.data else None,
                        "attachments": attachment_metadata(payload.data.get('attachments') or []),
                        "event": "edit", "at": int(time.time()), "before_content": None,
                        "content_available": "content" in payload.data,
                    })
                return
            if message is None or message.author.bot or message.webhook_id:
                return
            current = self.snapshot(message)
        else:
            current = dict(previous)
            if "content" in payload.data:
                current["content"] = self.safe_content(payload.data["content"])
            if "attachments" in payload.data:
                current["attachment_count"] = len(payload.data["attachments"])
                current["attachments"] = json.dumps(attachment_metadata(payload.data['attachments']), ensure_ascii=False)
        with transaction(db) as cursor:
            stored = select_one(cursor, "audit_message_cache", {"message_id": payload.message_id})
            previous = stored or previous
            if previous and current["content"] == previous["content"] and current["attachment_count"] == previous["attachment_count"] and current.get('attachments', '[]') == previous.get('attachments', '[]'):
                return
            current["revision"] = (previous["revision"] if previous else 0) + 1
            current["updated_at"] = int(time.time())
            if stored:
                update_data(cursor, "audit_message_cache", current, {"message_id": payload.message_id})
            else:
                insert_data(cursor, "audit_message_cache", current)
            enqueue_audit(cursor, f"message:{payload.message_id}:edit:{current['revision']}", "message", {
                **current, "event": "edit", "at": int(time.time()),
                "before_content": previous["content"] if previous else None,
                "before_attachment_count": previous["attachment_count"] if previous else None,
                "content_available": True,
            })

    def record_delete(self, guild_id, channel_id, message_id, cached=None):
        """삭제된 메시지의 기존 상태를 기록하고 저장된 현재 상태를 제거한다."""
        if not self.accepts_channel(guild_id, channel_id):
            return
        if cached and (cached.author.bot or cached.webhook_id):
            return
        with transaction(db) as cursor:
            stored = select_one(cursor, "audit_message_cache", {"message_id": message_id})
            snapshot = stored or (self.snapshot(cached) if cached else None)
            content_available = snapshot is not None
            if snapshot is None:
                snapshot = {"message_id": message_id, "guild_id": guild_id, "channel_id": channel_id,
                            "user_id": None, "content": "", "attachment_count": None}
            enqueue_audit(cursor, f"message:{message_id}:delete", "message", {
                **snapshot, "event": "delete", "at": int(time.time()), "content_available": content_available,
            })
            cursor.execute("DELETE FROM audit_message_cache WHERE message_id=?", (message_id,))

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        """단일 메시지 삭제를 캐시와 관계없이 수신한다."""
        self.record_delete(payload.guild_id, payload.channel_id, payload.message_id, payload.cached_message)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        """일괄 삭제도 메시지별 고유 키로 기록해 중복 전송을 방지한다."""
        cached = {message.id: message for message in payload.cached_messages}
        for message_id in payload.message_ids:
            self.record_delete(payload.guild_id, payload.channel_id, message_id, cached.get(message_id))

    def display_content(self, content, available=True):
        """누락된 본문을 안내하고 공통 출력 함수에 넘길 원문 길이를 제한한다."""
        if not available or content is None:
            return "원문 정보가 없어 내용을 확인할 수 없습니다."
        return str(content)[:1000] or "텍스트 없음"

    def build_embed(self, kind, payload):
        """사용자 지정 양식으로 메시지·명령 로그를 만들고 변경과 결과를 구분한다."""
        user_id = payload['user_id']
        channel_id = payload['channel_id']
        author = cached_author(self.bot, user_id) if user_id else {}
        author_name = payload.get('author_name') or author.get('name')
        avatar_url = payload.get('avatar_url') or author.get('avatar_url')
        if kind == "message":
            event = payload['event']
            labels = {"create": "📝 메시지 전송 로그", "edit": "✏️ 메시지 수정 로그", "delete": "🗑️ 메시지 삭제 로그"}
            colors = {"create": 0x5752F7, "edit": 0xF1C40F, "delete": 0xE74C3C}
            embed = discord.Embed(title=labels[event], color=colors[event])
            log_author(embed, user_id, author_name, avatar_url)
            embed.add_field(name="👤 작성자", value=f"<@{user_id}>" if user_id else "정보 없음", inline=True)
            embed.add_field(name="📍 채널", value=f"<#{channel_id}>", inline=True)
            embed.add_field(name={"create": "🕒 전송 시간", "edit": "🕒 수정 시간", "delete": "🕒 삭제 시간"}[event], value=log_time(payload.get('source_created_at', payload['at']) if event == 'create' else payload['at']), inline=False)
            if payload["event"] == "edit":
                embed.add_field(name="💬 수정 전", value=log_text(self.display_content(payload.get("before_content")), quote=True), inline=False)
                embed.add_field(name="💬 수정 후", value=log_text(self.display_content(payload['content']), quote=True), inline=False)
            else:
                embed.add_field(name="💬 메시지 내용", value=log_text(self.display_content(payload['content'], payload.get('content_available', True)), quote=True), inline=False)
            records = payload.get('attachments') or []
            if isinstance(records, str):
                records = json.loads(records)
            count = payload.get('attachment_count')
            if count or records:
                names = '\n'.join(log_text(item.get('filename', '첨부파일'), 160) for item in records)
                embed.add_field(name="📎 첨부파일", value=names[:1000] or f'{count}개 · 이전 기록에 파일명 없음', inline=False)
                for item in records:
                    url = item.get('image_url')
                    if url and attachment_metadata([{'filename': 'preview.png', 'url': url}])[0]['image_url']:
                        embed.set_image(url=url)
                        break
            embed.add_field(name="사용자 ID", value=f"`{user_id}`" if user_id else "정보 없음", inline=True)
            embed.add_field(name="메시지 ID", value=f"`{payload['message_id']}`", inline=True)
            embed.set_footer(text="Nexus | 메시지 관리 시스템")
        else:
            phases = {"started": "실행 시작", "completed": "성공", "failed": "실패",
                      "partial": "일부 처리", "confirmation": "사용자 확인 대기"}
            phase = payload["phase"]
            if phase == "started":
                return None
            embed = discord.Embed(title="⌨️ 명령어 사용 로그", color=0x9B59B6)
            log_author(embed, user_id, author_name, avatar_url)
            embed.add_field(name="👤 실행자", value=f"<@{user_id}>", inline=True)
            embed.add_field(name="📍 채널", value=f"<#{channel_id}>", inline=True)
            embed.add_field(name="🕒 실행 시간", value=log_time(payload['at']), inline=False)
            embed.add_field(name="⌨️ 명령어", value=f"`/{log_text(payload['command'], 100)}`", inline=False)
            embed.add_field(name="📋 인자", value=log_text(payload.get('arguments', '이전 기록에 인자 정보 없음'), quote=True), inline=False)
            result = phases.get(phase, phase)
            if payload.get("error_type"):
                result += f" · {payload['error_type'][:100]}"
            embed.add_field(name="📊 실행 결과", value=log_text(result), inline=False)
            embed.add_field(name="사용자 ID", value=f"`{user_id}`", inline=True)
            embed.add_field(name="채널 ID", value=f"`{channel_id}`", inline=True)
            embed.set_footer(text="Nexus | 명령어 관리 시스템")
        return embed

    def record_delivery_error(self, row, detail):
        """전송 실패를 남기고 다음 주기에 같은 로그를 재시도한다."""
        with transaction(db) as cursor:
            cursor.execute("UPDATE audit_log_outbox SET attempts=attempts+1,error=? WHERE event_key=?",
                           (detail[:500], row["event_key"]))
        if row["error"] != detail[:500]:
            LOGGER.warning("운영 로그 전송 대기: %s", detail)

    async def flush(self):
        """같은 서버의 설정된 채널로만 로그를 보내고 실제 전송 성공을 기록한다."""
        async with self.delivery_lock:
            rows = db.execute("SELECT * FROM audit_log_outbox WHERE delivered_at IS NULL ORDER BY attempts,created_at,event_key LIMIT 25").fetchall()
            for row in rows:
                try:
                    payload = json.loads(row["payload"])
                    embed = self.build_embed(row["kind"], payload)
                    if embed is None:
                        with transaction(db) as cursor:
                            update_data(cursor, "audit_log_outbox", {"delivered_at": int(time.time()), "message_id": None, "error": None}, {"event_key": row["event_key"]})
                        continue
                    channel_id = self.bot.message_log_channel_id if row["kind"] == "message" else self.bot.command_log_channel_id
                    if channel_id is None:
                        self.record_delivery_error(row, f"{row['kind']} 로그 채널 ID가 없거나 올바르지 않습니다.")
                        continue
                    channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
                    if not isinstance(channel, (discord.TextChannel, discord.Thread)) or channel.guild.id != self.bot.target_guild.id:
                        raise ValueError("로그 채널은 지정된 서버의 텍스트 채널 또는 스레드여야 합니다.")
                    message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                except (discord.HTTPException, ValueError, KeyError, TypeError) as error:
                    detail = api_error(error) if isinstance(error, discord.HTTPException) else str(error) if isinstance(error, ValueError) else f"운영 로그 형식 오류: {type(error).__name__}"
                    self.record_delivery_error(row, detail)
                    continue
                with transaction(db) as cursor:
                    update_data(cursor, "audit_log_outbox", {"delivered_at": int(time.time()), "message_id": message.id, "error": None}, {"event_key": row["event_key"]})

    @tasks.loop(seconds=5)
    async def delivery_worker(self):
        """미전송 운영 로그를 주기적으로 처리하고 실패해도 다음 주기에 계속한다."""
        try:
            await self.flush()
        except Exception:
            LOGGER.exception("메시지·명령어 로그 처리 오류")


async def setup(bot):
    """기존 기능 다음에 메시지·명령어 로그 Cog를 등록한다."""
    await bot.add_cog(AuditLogs(bot))
