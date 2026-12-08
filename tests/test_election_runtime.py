"""실제 서버 없이 선거 사건·권한·공지 응답 유실·오프라인 검토를 검사한다."""

import asyncio
from datetime import datetime
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,MagicMock,patch

import discord
import test_election_candidates as fixture
from util.economy import KST
from util.election_candidates import reconcile_candidates
from util.election_runtime import (migrate_election_runtime,seed_election_clock,advance_election_clock,
    capture_outage_review,permission_modes,approve_original_schedule,revise_schedule,news)
from util.election_permissions import sync_election_permissions
from util.moderation import transaction


def tearDownModule():
    """검사 템플릿과 임시 폴더만 정리한다."""
    fixture.tearDownModule()


class ClockTests(unittest.TestCase):
    """달력 순서·개정 이력·스케줄러·중복 방지를 검증한다."""

    def setUp(self):
        """정기 선거 전 등록 기간의 임시 원장을 만든다."""
        self.base=fixture.CandidateTests()
        self.base.setUp()
        self.db,self.now,self.config=self.base.db,self.base.now,self.base.config
        migrate_election_runtime(self.db)
        seed_election_clock(self.db,self.now,self.config)
        self.row=self.base.election()

    def tearDown(self):
        """검사 전용 원장을 닫는다."""
        self.base.tearDown()

    def test_event_order_and_scheduler_use_scheduled_times(self):
        """같은 시각의 공고·등록도 순서를 유지하고 마지막 예정 시각을 기록한다."""
        self.assertEqual(self.db.execute('SELECT count(*) FROM election_clock_events').fetchone()[0],9)
        self.assertEqual(advance_election_clock(self.db,self.now),2)
        row=self.db.execute("SELECT * FROM scheduler WHERE task_name='election.clock'").fetchone()
        self.assertEqual((row['last_run'],row['next_run']),(self.row['registration_start'],self.row['registration_end']))
        details=[r[0] for r in self.db.execute("SELECT details FROM admin_logs WHERE action='선거 일정 처리' ORDER BY id")]
        self.assertIn('notice',details[0])
        self.assertIn('registration_open',details[1])
        self.assertEqual(advance_election_clock(self.db,self.now),0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM election_news_outbox').fetchone()[0],1)

    def test_offline_replay_preserves_candidate_snapshot_before_no_pledge_withdrawal(self):
        """이후 공약 미제출로 사퇴해도 과거 마감 시점의 명단은 재현한다."""
        candidate=self.base.register(pledges='')
        stamp=self.row['vote_end']+60
        reconcile_candidates(self.db,stamp)
        self.assertEqual(self.db.execute('SELECT is_active FROM candidates WHERE id=?',(candidate,)).fetchone()[0],0)
        advance_election_clock(self.db,stamp)
        payload=json.loads(self.db.execute("SELECT payload FROM election_clock_events WHERE phase='campaign_open'").fetchone()[0])
        self.assertEqual([r['id'] for r in payload['candidates']],[candidate])
        states={r[0] for r in self.db.execute('SELECT status FROM elections')}
        self.assertEqual(states,{'closed'})

    def test_missing_months_are_created_without_replaying_external_permissions(self):
        """장기 중단 이후 누락 월을 채우되 현재 권한은 과거 투표 단계와 무관하다."""
        stamp=int(datetime(2027,4,8,tzinfo=KST).timestamp())
        seed_election_clock(self.db,stamp,self.config)
        self.assertEqual(self.db.execute('SELECT count(DISTINCT cycle_key) FROM elections').fetchone()[0],5)
        self.assertEqual(permission_modes(self.db,stamp),(False,False))
        self.assertEqual(permission_modes(self.db,stamp,False),(None,None))

    def test_full_registration_outage_requires_review(self):
        """등록 기간 전체를 놓친 경우 실제 투표함 공개를 막고 소유자 검토를 요구한다."""
        stamp=self.row['vote_start']+60
        self.assertEqual(capture_outage_review(self.db,self.row['registration_start']-1,stamp),1)
        self.assertEqual(capture_outage_review(self.db,self.row['registration_start']-1,stamp),0)
        self.assertEqual(permission_modes(self.db,stamp),(False,False))
        approve_original_schedule(self.db,self.row['cycle_key'],1,stamp)
        self.assertEqual(permission_modes(self.db,stamp),(True,False))

    def test_short_interruption_does_not_require_review(self):
        """짧은 재접속 공백을 전체 기간 중단으로 오인하지 않는다."""
        self.assertEqual(capture_outage_review(self.db,self.now-60,self.now),0)

    def test_revisions_preserve_candidates_fees_and_original_term_end(self):
        """투표 전 조정은 기록을 지우지 않고 새로운 개정 사건을 생성한다."""
        candidate=self.base.register()
        schedule=json.loads(self.row['schedule_json'])
        schedule['registration_end']+=86400
        revision=revise_schedule(self.db,self.row['cycle_key'],schedule,1,self.now)
        self.assertEqual(revision,2)
        self.assertEqual(self.db.execute('SELECT term_end FROM elections WHERE id=?',(self.row['id'],)).fetchone()[0],self.row['term_end'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM candidates WHERE id=?',(candidate,)).fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM candidate_fee_payments').fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM election_clock_events WHERE revision=1 AND status='pending'").fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM election_clock_events WHERE revision=2').fetchone()[0],9)

    def test_revisions_reject_invalid_order_and_existing_ballots(self):
        """기간 순서가 잘못되거나 표가 존재하면 단순 조정을 거절한다."""
        schedule=json.loads(self.row['schedule_json'])
        invalid={**schedule,'registration_end':schedule['vote_start']}
        with self.assertRaises(ValueError):
            revise_schedule(self.db,self.row['cycle_key'],invalid,1,self.now)
        candidate=self.base.register()
        with self.db:
            self.db.execute('INSERT INTO votes(election_id,voter_id,candidate_id,department,voted_at) VALUES (?,?,?,?,?)',(self.row['id'],103,candidate,1,self.now))
        with self.assertRaises(ValueError):
            revise_schedule(self.db,self.row['cycle_key'],schedule,1,self.now)

    def test_result_and_term_effects_stay_pending_until_real_handlers_exist(self):
        """개표·취임 처리기를 기다리며 결과나 당선자를 임의로 생성하지 않는다."""
        advance_election_clock(self.db,self.row['term_start']+1)
        rows=self.db.execute("SELECT phase,effect_status FROM election_clock_events WHERE phase IN ('result_due','inauguration_due') ORDER BY sequence").fetchall()
        self.assertEqual([tuple(r) for r in rows],[('result_due','pending'),('inauguration_due','pending')])
        self.assertEqual(self.db.execute('SELECT count(*) FROM election_results').fetchone()[0],0)


class RuntimeDiscordTests(unittest.IsolatedAsyncioTestCase):
    """실제 권한 객체와 가짜 네트워크를 사용해 외부 효과를 검증한다."""

    async def asyncSetUp(self):
        """권한 덮어쓰기 변경 결과가 다음 조회에도 반영되는 서버를 만든다."""
        from cogs.election_runtime import ElectionRuntime
        self.base=ClockTests()
        self.base.setUp()
        self.db,self.now,self.config=self.base.db,self.base.now,self.base.config
        self.roles={}
        for ident in (99,66,67,68):
            role=MagicMock(spec=discord.Role)
            role.id,role.managed,role.permissions=ident,False,discord.Permissions(administrator=ident==68)
            role.is_default.return_value=ident==99
            self.roles[ident]=role
        self.members={}
        for ident in (1,11,101):
            member=MagicMock(spec=discord.Member)
            member.id,member.bot,member.roles=ident,ident==11,[self.roles[66]]
            self.members[ident]=member
        self.channels={}
        self.overwrites={}
        self.guild=SimpleNamespace(id=99,owner_id=1,default_role=self.roles[99],me=self.members[11],
            get_role=self.roles.get,get_member=self.members.get,get_channel=self.channels.get,fetch_member=AsyncMock(side_effect=self.fetch_member))
        self.bot=SimpleNamespace(target_guild=SimpleNamespace(id=99),citizen_role_id=66,user=SimpleNamespace(id=11),
            public_config={},add_view=MagicMock(),is_ready=lambda:False,get_guild=lambda ident:self.guild)
        self.economy=SimpleNamespace(lock=asyncio.Lock(),bot=self.bot,require_guild=self.require,cog_app_command_error=AsyncMock())
        self.bot.get_cog=lambda name:self.economy if name=='Economy' else None
        self.database=patch('cogs.election_runtime.db',self.db)
        self.clock=patch('cogs.election_runtime.time',SimpleNamespace(time=lambda:self.now))
        self.database.start()
        self.clock.start()
        self.cog=ElectionRuntime(self.bot)
        self.history=[]

    async def asyncTearDown(self):
        """작업과 View·임시 원장만 정리한다."""
        self.cog.cog_unload()
        self.clock.stop()
        self.database.stop()
        self.base.tearDown()

    def require(self,interaction):
        """실제 경제 처리기의 서버·사람 검사를 재사용한다."""
        from cogs.economy import Economy
        Economy.require_guild(self.economy,interaction)

    async def fetch_member(self,ident):
        """검사 서버의 저장된 멤버만 반환한다."""
        return self.members[ident]

    def channel(self,ident):
        """실제 PermissionOverwrite를 사용하는 가짜 텍스트 채널을 생성한다."""
        channel=MagicMock(spec=discord.TextChannel)
        channel.id,channel.guild=ident,self.guild
        self.channels[ident]=channel
        store={}
        self.overwrites[ident]=store
        channel.overwrites=store
        channel.overwrites_for.side_effect=lambda target:discord.PermissionOverwrite(**dict(store.get(target,discord.PermissionOverwrite())))
        async def apply(target,overwrite=None,reason=None):
            """채널 권한 API의 결과를 다음 조회에 반영한다."""
            if overwrite is None:
                store.pop(target,None)
            else:
                store[target]=overwrite
        channel.set_permissions=AsyncMock(side_effect=apply)
        channel.send=AsyncMock(return_value=SimpleNamespace(id=999))
        channel.history=self.messages
        return channel

    async def messages(self,**kwargs):
        """공지 이력 조회를 실제 Discord 연결 없이 재현한다."""
        for message in self.history:
            yield message

    def queue_news(self):
        """공공 공지를 임시 대기열에 한 번 예약한다."""
        with transaction(self.db) as cursor:
            news(cursor,'notice','2027-01',1,'🗳️ 선거 공고','가짜 시민 대상 일정 안내',self.now)

    async def test_unused_campaign_is_silent_but_missing_ballot_warns(self):
        """빈 홍보 설정은 정상 미사용이고 필수 투표소 누락만 경고한다."""
        self.bot.public_config={}
        config=dict(self.config,channels=dict(self.config['channels'],campaign='',ballot=''))
        self.cog.errors['campaign']='이전 오류'
        with patch.object(self.cog,'report') as report:
            self.assertIsNone(await self.cog.channel(self.guild,'campaign',config))
            report.assert_not_called()
            self.assertNotIn('campaign',self.cog.errors)
            self.assertIsNone(await self.cog.channel(self.guild,'ballot',config))
            self.assertEqual(report.call_args.args[0],'ballot')

    async def test_deleted_campaign_does_not_block_ballot_permissions(self):
        """삭제된 홍보 채널의 404가 투표소 권한 적용을 막지 않는다."""
        ballot=self.channel(88)
        self.bot.public_config={'ELECTION_BALLOT_CHANNEL_ID':'88','ELECTION_CAMPAIGN_CHANNEL_ID':'89'}
        response=SimpleNamespace(status=404,reason='Not Found')
        self.guild.fetch_channel=AsyncMock(side_effect=discord.NotFound(response,'Unknown Channel'))
        with patch('cogs.election_runtime.permission_modes',return_value=(True,False)):
            await self.cog.sync_permissions(self.guild,dict(self.config,enabled=True))
        self.assertTrue(ballot.overwrites_for(self.roles[66]).view_channel)
        self.assertIn('campaign',self.cog.errors)

    async def test_inaccessible_campaign_does_not_block_ballot_permissions(self):
        """홍보 채널 접근 권한이 없어도 정상 투표소는 동기화한다."""
        ballot=self.channel(88)
        self.bot.public_config={'ELECTION_BALLOT_CHANNEL_ID':'88','ELECTION_CAMPAIGN_CHANNEL_ID':'89'}
        response=SimpleNamespace(status=403,reason='Forbidden')
        self.guild.fetch_channel=AsyncMock(side_effect=discord.Forbidden(response,'Missing Access'))
        with patch('cogs.election_runtime.permission_modes',return_value=(True,False)):
            await self.cog.sync_permissions(self.guild,dict(self.config,enabled=True))
        self.assertTrue(ballot.overwrites_for(self.roles[66]).view_channel)

    async def test_ballot_open_restore_and_no_repeated_api_calls(self):
        """투표함 권한 복원은 원래 NULL과 관리 외 권한을 보존한다."""
        ballot=self.channel(88)
        self.overwrites[88][self.roles[66]]=discord.PermissionOverwrite(attach_files=True)
        await sync_election_permissions(self.db,self.guild,ballot,None,self.roles[66],True,False)
        self.assertTrue(ballot.overwrites_for(self.roles[66]).view_channel)
        self.assertFalse(ballot.overwrites_for(self.roles[99]).view_channel)
        first=ballot.set_permissions.await_count
        await sync_election_permissions(self.db,self.guild,ballot,None,self.roles[66],True,False)
        self.assertEqual(ballot.set_permissions.await_count,first)
        await sync_election_permissions(self.db,self.guild,ballot,None,self.roles[66],False,False)
        restored=ballot.overwrites_for(self.roles[66])
        self.assertIsNone(restored.view_channel)
        self.assertTrue(restored.attach_files)

    async def test_campaign_closes_explicit_allows_preserves_owner_and_restores(self):
        """개별 허용도 잠그고 국왕·관리자 권한과 봇 전송을 보존한다."""
        campaign=self.channel(89)
        self.overwrites[89][self.roles[67]]=discord.PermissionOverwrite(send_messages=True,attach_files=True)
        self.overwrites[89][self.roles[68]]=discord.PermissionOverwrite(send_messages=True)
        self.overwrites[89][self.members[1]]=discord.PermissionOverwrite(send_messages=True)
        await sync_election_permissions(self.db,self.guild,None,campaign,self.roles[66],False,False)
        self.assertFalse(campaign.overwrites_for(self.roles[67]).send_messages)
        self.assertTrue(campaign.overwrites_for(self.roles[68]).send_messages)
        self.assertTrue(campaign.overwrites_for(self.members[1]).send_messages)
        self.assertTrue(campaign.overwrites_for(self.members[11]).send_messages)
        first=campaign.set_permissions.await_count
        await sync_election_permissions(self.db,self.guild,None,campaign,self.roles[66],False,False)
        self.assertEqual(campaign.set_permissions.await_count,first)
        await sync_election_permissions(self.db,self.guild,None,campaign,self.roles[66],False,True)
        first=campaign.set_permissions.await_count
        await sync_election_permissions(self.db,self.guild,None,campaign,self.roles[66],False,True)
        self.assertEqual(campaign.set_permissions.await_count,first)
        self.assertTrue(campaign.overwrites_for(self.roles[67]).send_messages)
        await sync_election_permissions(self.db,self.guild,None,None,None,None,None)
        self.assertTrue(campaign.overwrites_for(self.roles[67]).attach_files)
        self.assertIsNone(campaign.overwrites_for(self.roles[66]).send_messages)

    async def test_uncertain_send_is_reconciled_by_footer_without_duplicate(self):
        """서버에 게시됐지만 응답이 유실되면 이력에서 찾아 다시 보내지 않는다."""
        channel=self.channel(90)
        self.cog.channel=AsyncMock(return_value=channel)
        self.queue_news()
        async def lost_response(**kwargs):
            """게시 성공 직후 연결이 끊긴 상황을 재현한다."""
            self.history.append(SimpleNamespace(id=777,author=self.bot.user,embeds=[kwargs['embed']]))
            raise OSError('가짜 응답 유실')
        channel.send.side_effect=lost_response
        await self.cog.flush_news(self.guild,self.config)
        self.assertEqual(self.db.execute('SELECT status FROM election_news_outbox').fetchone()[0],'uncertain')
        self.now+=120
        await self.cog.flush_news(self.guild,self.config)
        self.assertEqual(channel.send.await_count,1)
        self.assertEqual(self.db.execute('SELECT message_id FROM election_news_outbox').fetchone()[0],777)

    async def test_unknown_delivery_without_history_permission_is_not_resent(self):
        """이력을 읽지 못하면 확인 전 중복 게시하지 않는다."""
        channel=self.channel(90)
        self.cog.channel=AsyncMock(return_value=channel)
        self.queue_news()
        channel.send.side_effect=OSError('응답 없음')
        await self.cog.flush_news(self.guild,self.config)
        async def forbidden(**kwargs):
            """이력 권한 부족으로 부재 여부를 확인할 수 없게 한다."""
            raise discord.Forbidden(SimpleNamespace(status=403,reason='Forbidden'),'가짜 오류')
            yield None
        channel.history=forbidden
        self.now+=120
        await self.cog.flush_news(self.guild,self.config)
        self.assertEqual(channel.send.await_count,1)
        self.assertEqual(self.db.execute('SELECT status FROM election_news_outbox').fetchone()[0],'uncertain')

    async def test_schedule_revision_during_send_does_not_resurrect_old_news(self):
        """전송 대기 중 일정이 개정돼도 이전 공지를 재시도 상태로 되살리지 않는다."""
        channel=self.channel(90)
        self.cog.channel=AsyncMock(return_value=channel)
        self.queue_news()
        async def revise_then_fail(**kwargs):
            """원격 요청 중 소유자가 일정을 바꾼 경합을 재현한다."""
            schedule=json.loads(self.base.row['schedule_json'])
            schedule['registration_end']+=86400
            revise_schedule(self.db,'2027-01',schedule,1,self.now)
            raise OSError('응답 유실')
        channel.send.side_effect=revise_then_fail
        await self.cog.flush_news(self.guild,self.config)
        self.assertEqual(self.db.execute("SELECT status FROM election_news_outbox WHERE event_key='notice'").fetchone()[0],'superseded')

    async def test_review_buttons_reject_non_owner(self):
        """일반 시민이 소유자 검토 버튼을 직접 호출해도 변경하지 못한다."""
        interaction=SimpleNamespace(user=self.members[101],guild_id=99,guild=self.guild)
        with self.assertRaises(ValueError):
            await self.cog.review_view('2027-01').approve(interaction)

    async def test_disconnected_worker_does_not_record_online_heartbeat(self):
        """Gateway 연결이 끊긴 동안 정상 작동 시각을 갱신하지 않는다."""
        await self.cog.worker.coro(self.cog)
        self.assertIsNone(self.db.execute("SELECT 1 FROM settings WHERE key='election.clock.heartbeat'").fetchone())

    async def test_owner_without_citizen_account_can_open_review_info(self):
        """시민 계좌가 없는 서버 소유자도 일정 정보를 열고 검토할 수 있다."""
        interaction=SimpleNamespace(id=555,user=self.members[1],guild_id=99,guild=self.guild,
            response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.info(interaction,'president')
        interaction.response.defer.assert_awaited_once()
        kwargs=interaction.followup.send.call_args.kwargs
        self.assertTrue(kwargs['view'].is_persistent())
        self.assertIn('정보',kwargs['embed'].title)
        self.assertNotIn('득표',str(kwargs['embed'].to_dict()))

    async def test_owner_can_select_old_review_cycle(self):
        """다음 선거 월로 넘어가도 지난 검토 선거를 선택해 조회한다."""
        with self.db:
            self.db.execute("UPDATE elections SET review_pending=1,review_reason='등록 기간 중단' WHERE cycle_key='2027-01'")
        later=int(datetime(2027,1,8,tzinfo=KST).timestamp())
        seed_election_clock(self.db,later,self.config)
        view=self.cog.review_view('2027-02')
        self.assertTrue(any(isinstance(item,discord.ui.Select) for item in view.children))
        interaction=SimpleNamespace(id=556,user=self.members[1],guild_id=99,guild=self.guild,data={'values':['2027-01']},
            response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
        await view.month(interaction)
        self.assertIn('2027-01',interaction.followup.send.call_args.kwargs['embed'].title)

    async def test_expired_ad_cleanup_only_deletes_registered_voice_channel(self):
        """선거 광고 원장에 있는 만료 음성채널만 정리한다."""
        ad=MagicMock(spec=discord.VoiceChannel)
        other=MagicMock(spec=discord.VoiceChannel)
        ad.id,ad.guild,ad.delete=91,self.guild,AsyncMock()
        other.id,other.guild,other.delete=92,self.guild,AsyncMock()
        self.channels.update({91:ad,92:other})
        with self.db:
            self.db.execute('INSERT INTO election_voice_ads(cycle_key,channel_id,starts_at,expires_at) VALUES (?,?,?,?)',('2027-01',91,self.now-100,self.now-1))
        await self.cog.cleanup_ads(self.guild)
        await self.cog.cleanup_ads(self.guild)
        ad.delete.assert_awaited_once()
        other.delete.assert_not_awaited()
