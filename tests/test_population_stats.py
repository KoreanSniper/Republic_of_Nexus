"""실제 서버·설정 파일 없이 음성채널 통계 갱신을 검증한다."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs.population_stats import PopulationStats, population_names, read_channel_ids


class PopulationTests(unittest.IsolatedAsyncioTestCase):
    """가짜 채널과 완전한 멤버 캐시로 집계·권한·재시도를 확인한다."""

    def setUp(self):
        """사람 두 명과 봇 한 개가 있는 지정 서버를 준비한다."""
        self.channels = {}
        for index in range(1, 4):
            channel = MagicMock(spec=discord.VoiceChannel)
            channel.name = "old"
            channel.overwrites_for.return_value = discord.PermissionOverwrite(view_channel=True)
            channel.edit = AsyncMock()
            channel.set_permissions = AsyncMock()
            self.channels[index] = channel
        self.guild = SimpleNamespace(chunked=True, members=[SimpleNamespace(bot=False),
                                     SimpleNamespace(bot=False), SimpleNamespace(bot=True)],
                                     default_role=object(), get_channel=self.channels.get,
                                     chunk=AsyncMock())
        self.bot = SimpleNamespace(target_guild=SimpleNamespace(id=99),
                                   intents=SimpleNamespace(members=True),
                                   get_guild=MagicMock(return_value=self.guild))
        self.cog = PopulationStats(self.bot, {"total": 1, "humans": 2, "bots": 3})

    def test_settings(self):
        """빈 설정은 비활성화하고 잘못된 숫자·중복 채널을 거부한다."""
        self.assertEqual(read_channel_ids({}), {})
        self.assertEqual(read_channel_ids({"POPULATION_TOTAL_CHANNEL_ID": " 123 "}), {"total": 123})
        for value in ("abc", "-1", "0", str(2**63)):
            with self.assertRaises(ValueError):
                read_channel_ids({"POPULATION_TOTAL_CHANNEL_ID": value})
        with self.assertRaises(ValueError):
            read_channel_ids({"POPULATION_TOTAL_CHANNEL_ID": "1", "POPULATION_BOT_CHANNEL_ID": "1"})

    def test_population_labels(self):
        """시민 DB를 쓰지 않고 사람·봇·합계를 정확한 문구로 구분한다."""
        self.assertEqual(population_names(self.guild.members), {
            "total": "🟢ㅣ총인구 3명", "humans": "🟣ㅣ국민 2명", "bots": "🔵ㅣ봇 1개"})
        self.assertEqual(population_names([])["total"], "🟢ㅣ총인구 0명")

    async def test_names_permissions_and_target(self):
        """이름 갱신과 기본 접속 거부가 기존 보기 권한을 보존하는지 확인한다."""
        await self.cog.refresh()
        self.bot.get_guild.assert_called_once_with(99)
        for kind, channel_id in self.cog.channel_ids.items():
            channel = self.channels[channel_id]
            channel.edit.assert_awaited_once_with(name=population_names(self.guild.members)[kind],
                                                  reason="서버 인구 통계 갱신")
            overwrite = channel.set_permissions.call_args.kwargs["overwrite"]
            self.assertIs(overwrite.connect, False)
            self.assertIs(overwrite.view_channel, True)

    async def test_unchanged_channel_has_no_api_calls(self):
        """재시작 때도 같은 이름과 권한이면 수정 요청을 보내지 않는다."""
        for kind, channel_id in self.cog.channel_ids.items():
            self.channels[channel_id].name = population_names(self.guild.members)[kind]
            self.channels[channel_id].overwrites_for.return_value.connect = False
        await self.cog.refresh()
        for channel in self.channels.values():
            channel.edit.assert_not_awaited()
            channel.set_permissions.assert_not_awaited()

    async def test_cooldown_uses_latest_population(self):
        """입퇴장을 모아 수정 간격이 지난 뒤 최신 인구를 반영한다."""
        with patch("cogs.population_stats.time.monotonic", return_value=100):
            await self.cog.refresh()
        self.guild.members.pop()
        with patch("cogs.population_stats.time.monotonic", return_value=200):
            await self.cog.refresh()
        self.assertEqual(self.channels[1].edit.await_count, 1)
        with patch("cogs.population_stats.time.monotonic", return_value=701):
            await self.cog.refresh()
        self.assertEqual(self.channels[1].edit.call_args.kwargs["name"], "🟢ㅣ총인구 2명")
        self.assertEqual(self.channels[3].edit.call_args.kwargs["name"], "🔵ㅣ봇 0개")

    async def test_incomplete_cache_and_missing_intent(self):
        """누락된 멤버 캐시·인텐트로 잘못된 인원을 게시하지 않는다."""
        self.guild.chunked = False
        await self.cog.refresh()
        self.guild.chunk.assert_awaited_once_with(cache=True)
        self.channels[1].edit.assert_not_awaited()
        self.bot.intents.members = False
        await self.cog.refresh()
        self.assertEqual(self.guild.chunk.await_count, 1)

    async def test_invalid_channel_and_http_failure_are_isolated(self):
        """잘못된 채널·한 채널의 권한 오류가 다른 통계를 막지 않는다."""
        self.channels[1] = SimpleNamespace(name="text-channel")
        self.channels[2].set_permissions.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "test")
        await self.cog.refresh()
        self.channels[2].edit.assert_not_awaited()
        self.channels[3].edit.assert_awaited_once()
        self.assertIn(2, self.cog.next_attempt)

    async def test_ready_starts_once_and_unload_cancels(self):
        """재접속은 작업을 중복 시작하지 않고 확장 해제는 취소한다."""
        worker = MagicMock()
        worker.is_running.side_effect = [False, True]
        with patch.object(self.cog, "refresh_worker", worker):
            await self.cog.on_ready()
            await self.cog.on_ready()
            self.cog.cog_unload()
        worker.start.assert_called_once()
        worker.cancel.assert_called_once()
