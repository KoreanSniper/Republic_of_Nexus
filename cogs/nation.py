"""공화국 기록을 공개 설정과 Discord 국가 표시에 동기화한다."""

import logging
import time

import discord
from discord.ext import commands, tasks

from util.nation import apply_revolution_success, ensure_republic, migrate_nation, nation_labels
from util.public_config import CONFIG_PATH, load_public_config, update_public_config

LOGGER = logging.getLogger(__name__)


class Nation(commands.Cog):
    """혁명 결과·공개 설정 저장·외부 이름 변경을 중복 없이 단계적으로 복구한다."""

    def __init__(self, bot, db, config_path=CONFIG_PATH):
        """설정 경로를 주입받아 테스트에서 실제 파일을 사용하지 않는다."""
        self.bot, self.db, self.config_path = bot, db, config_path
        self.errors = {}

    def cog_unload(self):
        """국가 표시 갱신 작업을 종료한다."""
        self.worker.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        """접속 후 현재 공화국과 미반영 성공 결과를 처리한다."""
        if not self.worker.is_running():
            self.worker.start()

    def report(self, key, detail):
        """같은 권한·설정 오류는 변경 전까지 반복 출력하지 않는다."""
        if self.errors.get(key) != detail:
            LOGGER.warning("국가 표시 동기화 대기 · %s · %s", key, detail)
        self.errors[key] = detail

    async def sync(self):
        """DB 차수를 먼저 확정한 뒤 공개 설정과 서버·음성채널을 각각 복구한다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        config = load_public_config(self.config_path)
        active = ensure_republic(self.db, config, guild.owner_id, int(time.time()))
        rows = self.db.execute("""SELECT r.id FROM revolutions r LEFT JOIN nation_revolution_updates u
            ON u.revolution_id=r.id WHERE r.status='success' AND r.ended_at IS NOT NULL
            AND u.revolution_id IS NULL ORDER BY r.ended_at,r.id""").fetchall()
        for row in rows:
            try:
                apply_revolution_success(self.db, row["id"], config, int(time.time()))
            except ValueError as error:
                self.report(f"revolution:{row['id']}", str(error))
        active = self.db.execute("SELECT * FROM republics WHERE is_active=1").fetchone()
        labels = nation_labels(config, active["generation"])
        if str(config.get("REPUBLIC_NUMBER")) != str(labels["number"]):
            config = update_public_config({"REPUBLIC_NUMBER": labels["number"]}, self.config_path)
        self.bot.public_config.update(config)
        for key, current, desired in (("name", guild.name, labels["title"]),
                                       ("description", guild.description, labels["description"])):
            if key == "description" and "COMMUNITY" not in guild.features:
                self.report(key, "Discord 서버 설명은 커뮤니티 서버에서만 지원됩니다.")
                continue
            if current == desired:
                self.errors.pop(key, None)
                continue
            try:
                await guild.edit(**{key: desired}, reason="공화국 국가 표시 동기화")
                self.errors.pop(key, None)
            except discord.HTTPException as error:
                self.report(key, f"서버 관리 권한과 서버 설명 지원 여부를 확인하세요. HTTP {error.status}")
        raw = str(config.get("NATION_STATS_CHANNEL_ID") or "").strip()
        if raw:
            if not raw.isascii() or not raw.isdecimal():
                raise ValueError("NATION_STATS_CHANNEL_ID에는 음성채널 ID를 입력하세요.")
            population_ids = {str(config.get(key)) for key in ("POPULATION_TOTAL_CHANNEL_ID", "POPULATION_CITIZEN_CHANNEL_ID", "POPULATION_BOT_CHANNEL_ID")}
            if raw in population_ids:
                raise ValueError("국가 설명 채널은 인구 통계 채널과 별도로 지정하세요.")
            channel = guild.get_channel(int(raw))
            if not isinstance(channel, discord.VoiceChannel):
                self.report("channel", "지정 서버의 국가 설명용 음성채널을 확인하세요.")
            else:
                try:
                    overwrite = channel.overwrites_for(guild.default_role)
                    if overwrite.connect is not False:
                        overwrite.connect = False
                        await channel.set_permissions(guild.default_role, overwrite=overwrite, reason="국가 설명 전용 채널 접속 제한")
                    if channel.name != labels["channel"]:
                        await channel.edit(name=labels["channel"], reason="공화국 국가 표시 동기화")
                    self.errors.pop("channel", None)
                except discord.HTTPException as error:
                    self.report("channel", f"채널 관리·권한 관리 권한을 확인하세요. HTTP {error.status}")

    @tasks.loop(seconds=60)
    async def worker(self):
        """성공 결과와 외부 반영 실패를 매분 재확인한다."""
        try:
            await self.sync()
        except Exception as error:
            self.report("worker", type(error).__name__)


async def setup(bot):
    """기존 혁명·공화국 테이블을 보존하고 국가 표시 처리기를 연결한다."""
    from util.db_setup import db
    migrate_nation(db)
    await bot.add_cog(Nation(bot, db))
