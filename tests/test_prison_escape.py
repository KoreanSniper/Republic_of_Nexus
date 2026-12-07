"""운영 원장·실제 역할 변경 없이 가상 탈옥·형기 정지·재검거를 확인한다."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import discord
import test_basics as fixture
from util.moderation import transaction
from util.prison import shorten_sentence
from util.prison_escape import attempt_escape,advance_recapture,active_escape,paused_remaining,HOUR


def tearDownModule():
    """테스트 원장 템플릿과 임시 작업 폴더를 정리한다."""
    fixture.tearDownModule()


class EscapeTests(unittest.IsolatedAsyncioTestCase):
    """기존 감옥 실제 처리기에 가짜 서버와 확정 난수를 연결한다."""

    async def asyncSetUp(self):
        """기존 시민 역할 복구 검사의 독립 원장과 역할을 준비한다."""
        self.base = fixture.PrisonCitizenTests()
        await self.base.asyncSetUp()
        self.db,self.cog,self.guild,self.member = self.base.db,self.base.cog,self.base.guild,self.base.member
        self.now = self.base.stamp
        self.roles = self.base.roles
        fugitive = MagicMock(spec=discord.Role)
        fugitive.id,fugitive.managed = 88,False
        fugitive.is_default.return_value = False
        fugitive.__ge__.return_value = False
        self.roles[88] = fugitive
        for role in self.roles.values():
            role.permissions = discord.Permissions.none()
        self.cog.bot.prison_role_id = 55
        self.cog.bot.target_guild = NS(id=99)
        self.cog.bot.public_config = {'PRISON_CHANNEL_ID':'123','FUGITIVE_ROLE_ID':'88','NATIONAL_NEWS_CHANNEL_ID':''}
        self.cog.punishments.flush_logs = AsyncMock()
        await self.cog.apply_user(self.guild,101)

    async def asyncTearDown(self):
        """추가 버튼과 테스트 원장만 정리한다."""
        self.cog.cog_unload()
        await self.base.asyncTearDown()

    def escape(self, request=10001, stamp=None, outcome=0):
        """실제 DB 처리기에 성공·실패를 고정한 가짜 난수를 준다."""
        return attempt_escape(self.db,request,101,99,self.now if stamp is None else stamp,88,66,lambda maximum:outcome)

    def end(self):
        """현재 테스트 형기의 종료 시각을 읽는다."""
        return self.db.execute('SELECT ends_at FROM prison_sentences WHERE action_id=?',(self.base.action_id,)).fetchone()[0]

    async def test_one_percent_boundary_cooldown_and_duplicate_request(self):
        """0만 성공하고 실패도 한 시간 쿨타임을 가지며 같은 요청은 다시 추첨하지 않는다."""
        with self.db:
            self.db.execute('UPDATE prison_sentences SET ends_at=?',(self.now+2*HOUR,))
        before = self.end()
        failed = self.escape(outcome=1)
        self.assertFalse(failed['success'])
        self.assertEqual(self.end(),before)
        self.assertEqual(self.escape(outcome=0),failed)
        with self.assertRaises(ValueError):
            self.escape(request=10002,stamp=self.now+HOUR-1)
        success = self.escape(request=10003,stamp=self.now+HOUR,outcome=0)
        self.assertTrue(success['success'])

    async def test_failure_upper_random_bound(self):
        """난수의 마지막 값도 실패이며 형기와 역할을 변경하지 않는다."""
        self.assertFalse(self.escape(outcome=99)['success'])
        self.assertIn(self.roles[55],self.member.roles)

    async def test_pause_and_citizen_fugitive_roles(self):
        """탈옥 성공 후 시민·탈옥수만 추가하고 남은 형기는 자동 만료하지 않는다."""
        result = self.escape()
        self.assertTrue(result['success'])
        self.assertIsNone(self.end())
        await self.cog.apply_user(self.guild,101)
        self.assertNotIn(self.roles[55],self.member.roles)
        self.assertIn(self.roles[66],self.member.roles)
        self.assertIn(self.roles[88],self.member.roles)
        self.assertEqual(paused_remaining(self.db.cursor(),101,self.base.action_id)['remaining'],3600)
        advance_recapture(self.db,101,self.now+3*HOUR,lambda maximum:99)
        self.assertIsNone(self.end())
        self.assertEqual(paused_remaining(self.db.cursor(),101,self.base.action_id)['remaining'],3600)
        with self.assertRaises(ValueError):
            shorten_sentence(self.db,20001,101,99,self.now+10)

    async def test_offline_hourly_draws_recapture_at_first_hit(self):
        """누락된 첫 두 시간만 추첨하고 당첨된 예정 시각부터 기존 잔여 형기를 재개한다."""
        self.escape()
        values = iter([99,0,0])
        result = advance_recapture(self.db,101,self.now+3*HOUR,lambda maximum:next(values))
        self.assertEqual(result['captured_at'],self.now+2*HOUR)
        self.assertEqual(self.end(),self.now+3*HOUR)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM prison_recapture_draws').fetchone()[0],2)
        self.assertIsNone(advance_recapture(self.db,101,self.now+4*HOUR,lambda maximum:0))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM prison_recapture_draws').fetchone()[0],2)

    async def test_recapture_roles_and_remaining_sentence_unchanged(self):
        """재검거 시 감옥 역할로 돌아가고 3600초 잔여 형기만 남는다."""
        self.escape()
        await self.cog.apply_user(self.guild,101)
        advance_recapture(self.db,101,self.now+HOUR,lambda maximum:0)
        with patch('cogs.prison.time.time',return_value=self.now+HOUR):
            await self.cog.apply_user(self.guild,101)
        self.assertEqual(self.end()-(self.now+HOUR),3600)
        self.assertIn(self.roles[55],self.member.roles)
        self.assertNotIn(self.roles[66],self.member.roles)
        self.assertNotIn(self.roles[88],self.member.roles)

    async def test_life_sentence_can_escape_and_remains_life_after_capture(self):
        """무기징역도 탈옥할 수 있고 재검거 후에도 유한 형기를 임의로 만들지 않는다."""
        with self.db:
            self.db.execute('UPDATE prison_sentences SET ends_at=NULL')
        self.assertTrue(self.escape()['success'])
        self.assertIsNone(paused_remaining(self.db.cursor(),101,self.base.action_id)['remaining'])
        result = advance_recapture(self.db,101,self.now+HOUR,lambda maximum:0)
        self.assertEqual(result['status'],'recaptured')
        self.assertIsNone(self.end())

    async def test_hour_boundary_no_early_draw_and_no_replay(self):
        """한 시간이 지나기 전 추첨하지 않고 동일 시간 조회는 추첨을 반복하지 않는다."""
        self.escape()
        advance_recapture(self.db,101,self.now+HOUR-1,lambda maximum:self.fail('조기 추첨'))
        advance_recapture(self.db,101,self.now+HOUR,lambda maximum:99)
        advance_recapture(self.db,101,self.now+HOUR,lambda maximum:self.fail('중복 추첨'))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM prison_recapture_draws').fetchone()[0],1)

    async def test_paused_sentence_admin_pardon_closes_escape(self):
        """사면된 형기는 재검거하지 않고 탈옥수 역할과 기존 역할을 정리한다."""
        self.escape()
        await self.cog.apply_user(self.guild,101)
        with self.db:
            self.db.execute('UPDATE moderation_actions SET is_revoked=1')
        await self.cog.apply_user(self.guild,101)
        self.assertIsNone(active_escape(self.db.cursor(),101))
        self.assertEqual(self.db.execute('SELECT status FROM prison_escapes').fetchone()[0],'closed')
        self.assertNotIn(self.roles[88],self.member.roles)
        self.assertIn(self.roles[66],self.member.roles)

    async def test_duplicate_concurrent_attempts_one_roll(self):
        """같은 버튼 요청을 다시 받아도 성공 기록과 형기 보관은 한 개다."""
        first = self.escape()
        second = self.escape(outcome=99)
        self.assertEqual(first,second)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM prison_escapes').fetchone()[0],1)
        with self.assertRaises(ValueError):
            self.escape(request=10002)

    async def test_expired_sentence_cannot_escape(self):
        """이미 만료된 형기를 탈옥 버튼으로 되살리지 않는다."""
        with self.db:
            self.db.execute('UPDATE prison_sentences SET ends_at=?',(self.now-1,))
        with self.assertRaises(ValueError):
            self.escape()

    async def test_news_outbox_posts_once_anonymously(self):
        """탈옥 성공 뉴스를 설정 채널에 한 번 보내고 사용자 ID·닉네임은 공개하지 않는다."""
        self.escape()
        await self.cog.apply_user(self.guild,101)
        channel = MagicMock(spec=discord.TextChannel)
        channel.id,channel.guild = 9999,self.guild
        channel.send = AsyncMock(return_value=NS(id=12345))
        self.cog.bot.public_config['NATIONAL_NEWS_CHANNEL_ID']='9999'
        self.cog.bot.get_channel = lambda ident: channel
        await self.cog.flush_escape_news(self.guild)
        await self.cog.flush_escape_news(self.guild)
        channel.send.assert_awaited_once()
        embed = channel.send.await_args.kwargs['embed']
        self.assertIn('탈옥',embed.title)
        self.assertNotIn('<@',json.dumps(embed.to_dict(),ensure_ascii=False))
        self.assertEqual(self.db.execute('SELECT news_status FROM prison_escapes').fetchone()[0],'delivered')

    async def test_roles_retry_without_second_escape_or_time_loss(self):
        """역할 API 실패 후에도 탈옥 기록·정지 형기를 보존하고 기존 상태를 재적용한다."""
        self.escape()
        self.member.add_roles.side_effect = RuntimeError('일시 오류')
        with self.assertRaises(RuntimeError):
            await self.cog.apply_user(self.guild,101)
        self.assertIsNone(self.end())
        self.assertEqual(self.db.execute('SELECT role_sync_pending FROM prison_escapes').fetchone()[0],1)
        self.member.add_roles.side_effect = self.base.add_roles
        await self.cog.apply_user(self.guild,101)
        self.assertIn(self.roles[88],self.member.roles)
        self.assertEqual(self.db.execute('SELECT role_sync_pending FROM prison_escapes').fetchone()[0],0)

    async def test_red_persistent_button_present(self):
        """기존 형기 단축 버튼과 함께 빨간 영구 탈옥 버튼이 등록된다."""
        button = next(button for button in self.cog.view.children if button.custom_id=='nexus:prison:escape')
        self.assertEqual(button.style,discord.ButtonStyle.danger)
        self.assertTrue(self.cog.view.is_persistent())
        self.assertEqual(len(self.cog.view.children),2)

    async def test_admin_reduction_uses_frozen_remaining_time(self):
        """탈옥 중 유한 형기를 감형하면 정지된 잔여 시간만 줄어든다."""
        self.escape()
        await self.cog.apply_user(self.guild,101)
        self.cog.punishments.require_guild = Mock()
        self.cog.punishments.require_change = Mock()
        interaction = NS(id=44444,guild_id=99,guild=self.guild,user=NS(id=1),extras={},
                         response=NS(defer=AsyncMock()),followup=NS(send=AsyncMock()))
        with patch('cogs.prison.require_authority',return_value=100),patch('cogs.prison.protect_target',return_value=0),patch('cogs.prison.time.time',return_value=self.now+100):
            await self.cog.reduce(interaction,self.member,'timeout','10M')
        self.assertEqual(paused_remaining(self.db.cursor(),101,self.base.action_id)['remaining'],3000)
        self.assertIsNone(self.end())
        advance_recapture(self.db,101,self.now+HOUR,lambda maximum:0)
        self.assertEqual(self.end(),self.now+HOUR+3000)

    async def test_new_sentence_reimprisons_without_inflating_old_time(self):
        """새 수감 명령은 탈옥 상태를 끝내되 기존 형기에 가산하지 않는다."""
        self.escape()
        other = self.base.sentence(self.now+1000)
        result = advance_recapture(self.db,101,self.now+100,lambda maximum:99)
        self.assertEqual(result['status'],'recaptured')
        self.assertEqual(self.end(),self.now+100+3600)
        self.assertEqual(self.db.execute('SELECT ends_at FROM prison_sentences WHERE action_id=?',(other,)).fetchone()[0],self.now+1000)

    async def test_offline_capture_and_served_sentence_releases_on_restart(self):
        """오프라인 재검거 뒤 잔여 복역도 끝났으면 재시작 시 바로 석방한다."""
        self.escape()
        await self.cog.apply_user(self.guild,101)
        advance_recapture(self.db,101,self.now+3*HOUR,lambda maximum:0)
        with patch('cogs.prison.time.time',return_value=self.now+3*HOUR):
            await self.cog.apply_user(self.guild,101)
        self.assertNotIn(self.roles[55],self.member.roles)
        self.assertNotIn(self.roles[88],self.member.roles)
        self.assertIn(self.roles[66],self.member.roles)
        self.assertEqual(self.db.execute('SELECT active FROM prison_sentences').fetchone()[0],0)

    async def test_actual_red_button_callback_cooldown(self):
        """실제 버튼 콜백을 두 번 눌러도 실패한 첫 시도 뒤 한 시간 동안 다시 추첨하지 않는다."""
        actor = MagicMock(spec=discord.Member)
        actor.id,actor.bot = 101,False
        click = NS(id=50001,user=actor,guild_id=99,guild=self.guild,channel_id=123,
                   response=NS(defer=AsyncMock(),send_message=AsyncMock()),followup=NS(send=AsyncMock()))
        draw = Mock(return_value=99)
        def fixed_attempt(*args,**kwargs):
            """실제 저장 로직에 확정 실패 난수를 주입한다."""
            return attempt_escape(*args,**kwargs,draw=draw)
        button = next(button for button in self.cog.view.children if button.custom_id=='nexus:prison:escape')
        with patch('cogs.prison.attempt_escape',side_effect=fixed_attempt):
            await button.callback(click)
            click.id = 50002
            await button.callback(click)
        draw.assert_called_once()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM prison_escape_attempts').fetchone()[0],1)
        self.assertIn('1시간',click.followup.send.await_args.args[0])

    async def test_cross_connection_same_request_one_escape(self):
        """별도 연결의 동시 재요청도 탈옥 기록과 형기 스냅샷을 하나만 만든다."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'escape.db'
            connection = sqlite3.connect(path)
            self.db.backup(connection)
            connection.close()
            def invoke(index):
                """스레드마다 별도 연결로 같은 탈옥 요청을 처리한다."""
                connection = sqlite3.connect(path,timeout=5)
                connection.row_factory = sqlite3.Row
                try:
                    return attempt_escape(connection,70001,101,99,self.now,88,66,lambda maximum:0)
                finally:
                    connection.close()
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(invoke,range(2)))
            self.assertEqual(results[0],results[1])
            connection = sqlite3.connect(path)
            try:
                self.assertEqual(connection.execute('SELECT COUNT(*) FROM prison_escapes').fetchone()[0],1)
                self.assertEqual(connection.execute('SELECT COUNT(*) FROM prison_escape_sentences').fetchone()[0],1)
            finally:
                connection.close()

    async def test_uncertain_news_response_reconciles_existing_message(self):
        """전송 응답이 유실돼도 같은 사건의 기존 기사를 찾아 중복 게시하지 않는다."""
        self.escape()
        await self.cog.apply_user(self.guild,101)
        channel = MagicMock(spec=discord.TextChannel)
        channel.id,channel.guild = 9999,self.guild
        channel.send = AsyncMock(side_effect=TimeoutError('전송 응답 유실'))
        self.cog.bot.public_config['NATIONAL_NEWS_CHANNEL_ID']='9999'
        self.cog.bot.get_channel = lambda ident:channel
        with patch('cogs.prison.time.time',return_value=self.now):
            await self.cog.flush_escape_news(self.guild)
        self.assertEqual(self.db.execute('SELECT news_status FROM prison_escapes').fetchone()[0],'uncertain')
        record = dict(self.db.execute('SELECT * FROM prison_escapes').fetchone())
        message = NS(id=777,author=self.cog.bot.user,embeds=[self.cog.escape_news_embed(record)])
        async def history(**kwargs):
            """Discord에 실제로는 게시된 한 메시지를 반환한다."""
            yield message
        channel.history = history
        with patch('cogs.prison.time.time',return_value=self.now+61):
            await self.cog.flush_escape_news(self.guild)
        channel.send.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT message_id FROM prison_escapes').fetchone()[0],777)

    async def test_channel_lookup_failure_retries_without_unknown_send(self):
        """채널 조회 단계의 오류는 전송 결과 유실로 오해하지 않고 정상 재시도한다."""
        self.escape()
        await self.cog.apply_user(self.guild,101)
        self.cog.bot.public_config['NATIONAL_NEWS_CHANNEL_ID']='9999'
        self.cog.bot.get_channel = lambda ident:None
        self.cog.bot.fetch_channel = AsyncMock(side_effect=RuntimeError('일시 조회 실패'))
        await self.cog.flush_escape_news(self.guild)
        self.assertEqual(self.db.execute('SELECT news_status FROM prison_escapes').fetchone()[0],'pending')
        channel = MagicMock(spec=discord.TextChannel)
        channel.id,channel.guild = 9999,self.guild
        channel.send = AsyncMock(return_value=NS(id=99999))
        self.cog.bot.fetch_channel.side_effect = None
        self.cog.bot.fetch_channel.return_value = channel
        await self.cog.flush_escape_news(self.guild)
        channel.send.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT news_status FROM prison_escapes').fetchone()[0],'delivered')


if __name__ == '__main__':
    unittest.main()
