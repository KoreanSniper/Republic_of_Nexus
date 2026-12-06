"""지정된 음성채널 이름에 서버 전체·사람·봇 인원을 표시한다."""

import logging
import os
import time

import discord
from discord.ext import commands, tasks

LOGGER = logging.getLogger(__name__)
CHANNEL_SETTINGS = {
    "total": "POPULATION_TOTAL_CHANNEL_ID",
    "humans": "POPULATION_CITIZEN_CHANNEL_ID",
    "bots": "POPULATION_BOT_CHANNEL_ID",
}


def read_channel_ids(values):
    """설정된 통계 채널만 읽고 잘못된 ID와 중복 연결을 거부한다."""
    result = {}
    for kind, setting in CHANNEL_SETTINGS.items():
        value = values.get(setting, "").strip()
        if not value:
            continue
        if not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**63:
            raise ValueError(f"{setting}에는 채널 ID 숫자를 입력하세요.")
        result[kind] = int(value)
    if len(set(result.values())) != len(result):
        raise ValueError("통계마다 서로 다른 음성채널을 지정하세요.")
    return result


def population_names(members):
    """시민권·계좌와 별개로 현재 서버 사람과 봇을 나누어 이름을 만든다."""
    members = list(members)
    bots = sum(member.bot for member in members)
    return {
        "total": f"🟢ㅣ총인구 {len(members)}명",
        "humans": f"🟣ㅣ국민 {len(members) - bots}명",
        "bots": f"🔵ㅣ봇 {bots}개",
    }


class PopulationStats(commands.Cog):
    """멤버 캐시를 사용하고 채널별 수정 간격을 제한하는 인구 통계 처리기다."""

    def __init__(self, bot, channel_ids):
        """운영 DB를 변경하지 않고 채널 설정과 재시도 시각을 보관한다."""
        self.bot = bot
        self.channel_ids = channel_ids
        self.next_attempt = {}
        self.errors = {}

    def cog_unload(self):
        """확장 해제 시 통계 갱신 작업을 취소한다."""
        self.refresh_worker.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        """시작·재접속 후 현재 인원을 복원하며 작업을 중복 등록하지 않는다."""
        if self.channel_ids and not self.refresh_worker.is_running():
            self.refresh_worker.start()

    def report_error(self, key, detail):
        """같은 설정·권한 오류는 상태가 바뀌기 전까지 한 번만 출력한다."""
        if self.errors.get(key) != detail:
            LOGGER.warning("인구 통계 갱신 대기 · %s · %s", key, detail)
        self.errors[key] = detail

    async def refresh(self):
        """완전한 멤버 목록으로 집계하고 변경된 이름·기본 접속 권한만 수정한다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        if not self.bot.intents.members:
            self.report_error("members", "Server Members Intent를 활성화하세요.")
            return
        if not guild.chunked:
            await guild.chunk(cache=True)
        if not guild.chunked:
            self.report_error("members", "전체 멤버 목록을 받지 못해 불완전한 통계를 게시하지 않습니다.")
            return
        self.errors.pop("members", None)
        names = population_names(guild.members)
        for kind, channel_id in self.channel_ids.items():
            if time.monotonic() < self.next_attempt.get(channel_id, 0):
                continue
            try:
                channel = guild.get_channel(channel_id)
                if not isinstance(channel, discord.VoiceChannel):
                    self.report_error(kind, "지정 서버의 음성채널 ID인지 확인하세요.")
                    continue
                overwrite = channel.overwrites_for(guild.default_role)
                if channel.name == names[kind] and overwrite.connect is False:
                    self.errors.pop(kind, None)
                    continue
                # 실패한 요청도 같은 채널에 즉시 반복하지 않는다.
                self.next_attempt[channel_id] = time.monotonic() + 600
                if overwrite.connect is not False:
                    overwrite.connect = False
                    await channel.set_permissions(guild.default_role, overwrite=overwrite,
                                                  reason="인구 통계 전용 채널 접속 제한")
                if channel.name != names[kind]:
                    await channel.edit(name=names[kind], reason="서버 인구 통계 갱신")
                self.errors.pop(kind, None)
            except discord.HTTPException as error:
                self.report_error(kind, f"채널 관리·권한 관리 권한을 확인하세요. HTTP {error.status}")

    @tasks.loop(seconds=60)
    async def refresh_worker(self):
        """입퇴장이 반영된 캐시를 매분 확인하고 채널 수정은 10분 이상 간격으로 한다."""
        try:
            await self.refresh()
        except Exception:
            LOGGER.exception("인구 통계 처리 오류: 다음 주기에 재시도합니다.")


async def setup(bot):
    """환경 파일을 직접 열지 않고 이미 로딩된 설정으로 통계 Cog를 등록한다."""
    await bot.add_cog(PopulationStats(bot, read_channel_ids(bot.public_config)))
