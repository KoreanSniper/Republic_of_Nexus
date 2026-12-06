"""단일 서버의 입퇴장 이벤트를 여권 이미지 알림으로 전송한다."""

import asyncio
import io
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import aiohttp
import discord
from discord.ext import commands, tasks

from util.member_notice_image import render_member_card
from util.member_notices import migrate_member_notices, notice_channels, queue_member_notice

LOGGER = logging.getLogger(__name__)


class MemberNotices(commands.Cog):
    """입퇴장 스냅샷을 저장하고 재시작 후 미전송 이미지부터 처리한다."""

    def __init__(self, bot, db, channel_ids):
        """기존 연결을 재사용하며 알림 전송만 잠금으로 직렬화한다."""
        self.bot = bot
        self.db = db
        self.channel_ids = channel_ids
        self.lock = asyncio.Lock()

    def cog_unload(self):
        """Cog 해제 시 전송 작업을 종료한다."""
        self.delivery_worker.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        """기존 서버 멤버에게 환영을 재발송하지 않고 저장된 대기열만 복구한다."""
        if self.channel_ids and not self.delivery_worker.is_running():
            self.delivery_worker.start()

    @commands.Cog.listener()
    async def on_member_join(self, member):
        """관측한 신규 입장·재입장의 가입 회차별 환영 카드만 예약한다."""
        self.enqueue(member, "welcome")

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        """시민 데이터 삭제 없이 퇴장 당시 정보로 출국 카드 전송을 예약한다."""
        self.enqueue(member, "departure")

    def enqueue(self, member, kind):
        """대상 서버와 활성화된 채널에만 알림을 저장한다."""
        if member.guild.id == self.bot.target_guild.id and kind in self.channel_ids:
            queue_member_notice(self.db, member, kind, int(time.time()))

    async def departure_details(self, guild, row, payload):
        """감사 로그에 확인된 강퇴·차단만 표시하고 기록 부재를 자발적 이주로 추정하지 않는다."""
        if not guild.me or not guild.me.guild_permissions.view_audit_log:
            return payload
        stamp = datetime.fromtimestamp(row["created_at"], timezone.utc)
        for action, kind, reason in ((discord.AuditLogAction.ban, "ban", "서버 차단"),
                                     (discord.AuditLogAction.kick, "kick", "관리자 강퇴")):
            try:
                async for entry in guild.audit_logs(limit=20, action=action, after=stamp-timedelta(seconds=20)):
                    if entry.target and entry.target.id == row["user_id"] and abs((entry.created_at-stamp).total_seconds()) <= 20:
                        return {**payload, "departure_type": kind, "reason": reason}
            except discord.HTTPException:
                return payload
        return payload

    async def avatar_bytes(self, url):
        """Discord CDN의 제한된 크기 프로필만 읽고 실패하면 기본 실루엣을 사용한다."""
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in ("cdn.discordapp.com", "media.discordapp.net"):
            return None
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
                async with session.get(url, allow_redirects=False) as response:
                    if response.status != 200:
                        return None
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(16384):
                        data.extend(chunk)
                        if len(data) > 512*1024:
                            return None
                    return bytes(data)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None

    async def flush(self):
        """기존 대기열에서 최대 다섯 건을 전송하며 실패 건만 간격을 두어 재시도한다."""
        async with self.lock:
            guild = self.bot.get_guild(self.bot.target_guild.id)
            if guild is None or not self.channel_ids:
                return
            placeholders = ",".join("?" for _ in self.channel_ids)
            rows = self.db.execute(f"""SELECT * FROM member_notices
                WHERE guild_id=? AND message_id IS NULL AND next_attempt<=?
                AND kind IN ({placeholders}) ORDER BY id LIMIT 5""",
                (guild.id, int(time.time()), *self.channel_ids)).fetchall()
            for row in rows:
                channel_id = self.channel_ids.get(row["kind"])
                if channel_id is None:
                    continue
                try:
                    channel = guild.get_channel(channel_id)
                    if not isinstance(channel, discord.TextChannel):
                        raise ValueError("지정 서버의 환영·퇴장 텍스트 채널 ID를 확인하세요.")
                    payload = json.loads(row["payload"])
                    if row["kind"] == "departure" and row["attempts"] == 0:
                        payload = await self.departure_details(guild, row, payload)
                        with self.db:
                            self.db.execute("UPDATE member_notices SET payload=? WHERE id=?",
                                            (json.dumps(payload, ensure_ascii=False), row["id"]))
                    avatar = await self.avatar_bytes(payload.get("avatar_url", ""))
                    config = getattr(self.bot, "public_config", {})
                    fonts = {"regular": config.get("CARD_FONT_REGULAR_PATH"), "bold": config.get("CARD_FONT_BOLD_PATH")}
                    card = await asyncio.to_thread(render_member_card, row["kind"], payload, avatar, fonts)
                    if len(card) > guild.filesize_limit:
                        raise ValueError("입퇴장 이미지가 서버 파일 업로드 제한을 초과했습니다.")
                    with io.BytesIO(card) as stream:
                        attachment = discord.File(stream, filename=f"nexus-{row['kind']}-{row['id']}.png")
                        try:
                            message = await channel.send(file=attachment, allowed_mentions=discord.AllowedMentions.none())
                        finally:
                            attachment.close()
                    with self.db:
                        self.db.execute("UPDATE member_notices SET message_id=?,error='' WHERE id=?", (message.id, row["id"]))
                except Exception as error:
                    detail = str(error) if isinstance(error, (ValueError, RuntimeError)) else type(error).__name__
                    with self.db:
                        self.db.execute("UPDATE member_notices SET attempts=attempts+1,error=?,next_attempt=? WHERE id=?",
                                        (detail[:400], int(time.time())+min(3600, 30*2**min(row["attempts"], 7)), row["id"]))
                    if row["error"] != detail[:400]:
                        LOGGER.warning("입퇴장 이미지 전송 대기 · 알림 %s · %s", row["id"], detail)

    @tasks.loop(seconds=10)
    async def delivery_worker(self):
        """알림을 재시도하고 오류가 다른 봇 기능을 중단하지 않도록 한다."""
        try:
            await self.flush()
        except Exception:
            LOGGER.exception("입퇴장 이미지 대기열 처리 오류")


async def setup(bot):
    """기존 DB에 알림 스키마만 추가하고 환경에서 로딩된 채널을 연결한다."""
    from util.db_setup import db
    migrate_member_notices(db)
    await bot.add_cog(MemberNotices(bot, db, notice_channels(bot.public_config)))
