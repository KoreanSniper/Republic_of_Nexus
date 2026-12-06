"""실제 집행에 성공한 제재를 지역 채널에 익명 기사로 게시한다."""

import json
import logging
import time

import discord
from discord.ext import commands, tasks

from cogs.moderation import api_error
from util.db_setup import db
from util.db_utils import select_one, update_data
from util.local_news import REGIONS, build_news_embed, resolve_department
from util.moderation import transaction

LOGGER = logging.getLogger(__name__)


class LocalNews(commands.Cog):
    """기존 제재 잠금과 별도의 기사 대기열로 익명 지역 뉴스를 처리한다."""

    def __init__(self, bot):
        """자동·수동 처벌과 같은 잠금을 사용해 취소된 기사의 뒤늦은 게시를 방지한다."""
        self.bot = bot
        self.lock = bot.get_cog("Moderation").lock

    def cog_unload(self):
        """Cog를 제거하면 지역 뉴스 재전송 작업을 종료한다."""
        self.news_worker.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        """재접속 시 작업을 중복 시작하지 않고 미전송 기사 처리를 재개한다."""
        if not self.news_worker.is_running():
            self.news_worker.start()

    def remember_error(self, row, detail):
        """게시 오류를 DB에 보존하고 같은 오류를 반복 출력하지 않는다."""
        with transaction(db) as cursor:
            cursor.execute("UPDATE regional_punishment_news SET attempts=attempts+1,error=? WHERE id=?",
                           (detail[:1000], row["id"]))
        if row["error"] != detail[:1000]:
            LOGGER.warning("지역 뉴스 게시 대기: %s", detail)

    async def recover_department(self, row, action):
        """이미 확정된 지역은 유지하고 미확정 대기 기사는 현재 시민 DB와 실제 역할로 보완한다."""
        if row["department_id"] in REGIONS:
            return row["department_id"]
        department_id = action.get("department_id")
        if department_id not in REGIONS:
            department_id = resolve_department(db.cursor(), action["user_id"])
        if department_id not in REGIONS:
            mappings = db.execute("SELECT COUNT(*) FROM departments WHERE role_id IS NOT NULL").fetchone()[0]
            if not mappings:
                raise ValueError("지역 역할 연결이 없습니다. .env의 DEPARTMENT_ROLE_1_ID~10_ID를 설정하고 재시작하세요.")
            guild = self.bot.get_guild(self.bot.target_guild.id)
            if guild is None:
                raise ValueError("지정된 서버를 찾을 수 없습니다.")
            try:
                member = await guild.fetch_member(action["user_id"])
            except discord.NotFound as error:
                raise ValueError("대상이 서버에 없고 시민 DB에도 거주지가 없어 지역 확인을 보류합니다.") from error
            department_id = resolve_department(db.cursor(), member.id, [role.id for role in member.roles])
        if department_id not in REGIONS:
            raise ValueError("연결된 지역 역할이 없거나 여러 개입니다. .env의 역할 ID와 대상의 지역 역할을 확인하세요.")
        with transaction(db) as cursor:
            update_data(cursor, "regional_punishment_news", {"department_id": department_id, "error": None}, {"id": row["id"]})
            if action.get("department_id") not in REGIONS:
                update_data(cursor, "moderation_actions", {"department_id": department_id}, {"id": action["id"]})
        return department_id

    async def flush(self):
        """대상 식별 정보 없이 지역이 확정된 기사만 지정 서버 채널에 게시한다."""
        async with self.lock:
            rows = db.execute(
                "SELECT * FROM regional_punishment_news WHERE delivered_at IS NULL AND suppressed=0 "
                "ORDER BY attempts,id LIMIT 10"
            ).fetchall()
            for row in rows:
                action = select_one(db.cursor(), "moderation_actions", {"id": row["action_id"]})
                if not action or action["guild_id"] != self.bot.target_guild.id:
                    self.remember_error(row, "지정된 서버의 제재 기록이 아닙니다.")
                    continue
                if row["article_type"] == "punishment" and (action["is_revoked"] or action["is_false_positive"]):
                    with transaction(db) as cursor:
                        update_data(cursor, "regional_punishment_news", {"suppressed": 1}, {"id": row["id"]})
                    continue
                try:
                    department_id = await self.recover_department(row, action)
                except (discord.HTTPException, ValueError) as error:
                    self.remember_error(row, str(error) if isinstance(error, ValueError) else api_error(error))
                    continue
                channel_id = self.bot.local_news_channel_ids.get(department_id)
                if channel_id is None:
                    self.remember_error(row, f"LOCAL_NEWS_CHANNEL_{department_id}_ID 설정 누락 또는 잘못된 ID")
                    continue
                try:
                    channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
                    if not isinstance(channel, (discord.TextChannel, discord.Thread)) or channel.guild.id != self.bot.target_guild.id:
                        raise ValueError("지역뉴스 채널은 지정된 서버의 텍스트 채널 또는 스레드여야 합니다.")
                    payload = json.loads(row["payload"])
                    if row["article_type"] == "correction":
                        await self.correct_original(row, payload)
                    message = await channel.send(embed=build_news_embed(department_id, payload),
                                                 allowed_mentions=discord.AllowedMentions.none())
                except (discord.HTTPException, ValueError) as error:
                    self.remember_error(row, str(error) if isinstance(error, ValueError) else api_error(error))
                    continue
                with transaction(db) as cursor:
                    update_data(cursor, "regional_punishment_news", {
                        "delivered_at": int(time.time()), "published_channel_id": channel.id,
                        "message_id": message.id, "error": None,
                    }, {"id": row["id"]})

    async def correct_original(self, row, payload):
        """이미 게시한 제재가 취소되면 원래 익명 기사에도 정정을 반영한다."""
        original = select_one(db.cursor(), "regional_punishment_news", {
            "action_id": row["action_id"], "article_type": "punishment",
        })
        if not original or not original["message_id"] or not original["published_channel_id"]:
            return
        try:
            channel = self.bot.get_channel(original["published_channel_id"]) or await self.bot.fetch_channel(original["published_channel_id"])
            if not isinstance(channel, (discord.TextChannel, discord.Thread)) or channel.guild.id != self.bot.target_guild.id:
                raise ValueError("기존 기사의 채널이 지정된 서버에 없습니다.")
            message = await channel.fetch_message(original["message_id"])
            await message.edit(embed=build_news_embed(original["department_id"], payload, corrected=True),
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            return

    @tasks.loop(seconds=15)
    async def news_worker(self):
        """지역 채널 전송에 실패한 기사를 재시도하며 제재 자체는 재집행하지 않는다."""
        try:
            await self.flush()
        except Exception:
            LOGGER.exception("지역뉴스 처리 오류: 다음 주기에 다시 시도합니다.")


async def setup(bot):
    """기존 처벌 Cog 뒤에 익명 지역뉴스 Cog를 등록한다."""
    await bot.add_cog(LocalNews(bot))
