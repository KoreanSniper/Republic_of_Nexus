"""실제 선거·계좌·메시지 없이 후보 등록·반환·공약·영구 동의를 검사한다."""

import asyncio
import copy
from datetime import datetime
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,MagicMock,patch

import discord
import test_basics as fixture
from util.economy import KST,open_account
from util.public_finance import retire_treasury
from util.parties import migrate_parties,propose_founding,decide_request,change_membership
from util.election_schedule import load_elections
from util.election_candidates import (migrate_candidates,ensure_elections,select_contest,propose_candidate,
    decide_candidate,withdraw_candidate,set_pledges,reconcile_candidates,refund_registration_fees)


def tearDownModule():
    """임시 템플릿 연결과 폴더만 정리한다."""
    fixture.tearDownModule()


class CandidateTests(unittest.TestCase):
    """기존 스키마에서 등록과 실제 납부자 원장을 함께 검증한다."""

    def setUp(self):
        """후보 등록 기간과 충분한 경과일을 가진 가짜 시민을 준비한다."""
        self.base=fixture.Basics()
        self.base.setUp()
        self.db=self.base.db
        self.now=int(datetime(2026,12,24,10,tzinfo=KST).timestamp())
        self.config=load_elections()
        migrate_parties(self.db)
        migrate_candidates(self.db)
        retire_treasury(self.db,self.now)
        for user in range(101,109):
            if user>102:
                open_account(self.db,user,1,f'open:{user}',self.now-10*86400)
        with self.db:
            self.db.execute('UPDATE citizens SET joined_at=?,balance=10000',(self.now-10*86400,))
        ensure_elections(self.db,self.now,self.config)

    def tearDown(self):
        """독립된 검사 원장만 닫는다."""
        self.base.tearDown()

    def election(self,kind='president',user=101,stamp=None):
        """검사 시점의 지역·유형별 선거 레코드를 읽는다."""
        return select_contest(self.db,kind,user,self.now if stamp is None else stamp,self.config)

    def propose(self,kind='president',actor=101,partner=102,share=400,key='proposal',stamp=None,pledges='시민 서비스 개선'):
        """등록비 분담과 공약을 포함한 미결제 동의 요청을 생성한다."""
        stamp=self.now if stamp is None else stamp
        election=self.election(kind,actor,stamp)
        return propose_candidate(self.db,election['id'],actor,partner,share,pledges,key,stamp,self.config)

    def register(self,**kwargs):
        """상대방 동의까지 마친 후보 번호를 반환한다."""
        ident=self.propose(**kwargs)
        row=self.db.execute('SELECT * FROM candidate_requests WHERE id=?',(ident,)).fetchone()
        decide_candidate(self.db,ident,row['partner_id'] or row['actor_id'],True,kwargs.get('stamp',self.now),self.config)
        return self.db.execute('SELECT candidate_id FROM candidate_requests WHERE id=?',(ident,)).fetchone()[0]

    def balance(self,user):
        """시민의 실제 정수 Nex 잔액을 조회한다."""
        return self.db.execute('SELECT balance FROM citizens WHERE user_id=?',(user,)).fetchone()[0]

    def finalize(self,election,winner=None):
        """후속 개표 단계가 확정한 상태를 임시 원장에서만 모사한다."""
        with self.db:
            self.db.execute("UPDATE elections SET status='finalized',finalized_at=?,winner_candidate_id=? WHERE id=?",(self.now,winner,election))

    def test_twelve_contests_schedule_and_repeat_start(self):
        """세 선거 유형·열 도지사 선거가 중복 생성되지 않고 일정을 보존한다."""
        ensure_elections(self.db,self.now,self.config)
        self.assertEqual(self.db.execute('SELECT count(*) FROM elections WHERE cycle_key IS NOT NULL').fetchone()[0],12)
        before=self.election()['registration_end']
        changed=copy.deepcopy(self.config)
        changed['schedule']['registration_close_days_before']=8
        ensure_elections(self.db,self.now,changed)
        self.assertEqual(self.election()['registration_end'],before)

    def test_running_mate_consent_charges_actual_payers_once(self):
        """양측 동의 전 미결제·분담금별 소각·중복 수락 방지를 검증한다."""
        ident=self.propose(share=321)
        self.assertEqual((self.balance(101),self.balance(102)),(10000,10000))
        with self.assertRaises(ValueError):
            decide_candidate(self.db,ident,101,True,self.now,self.config)
        decide_candidate(self.db,ident,102,True,self.now,self.config)
        decide_candidate(self.db,ident,102,True,self.now,self.config)
        self.assertEqual((self.balance(101),self.balance(102)),(9679,9321))
        self.assertEqual(self.db.execute('SELECT count(*) FROM candidates').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM election_participants').fetchone()[0],2)
        self.assertEqual([tuple(r) for r in self.db.execute('SELECT user_id,amount FROM candidate_fee_payments ORDER BY user_id')],[(101,321),(102,679)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM transactions WHERE transaction_type='election_registration' AND destination_account='sink'").fetchone()[0],2)

    def test_insufficient_partner_funds_rolls_back_entire_ticket(self):
        """두 번째 계좌 잔액 부족 시 첫 계좌 차감·후보 생성까지 취소한다."""
        ident=self.propose()
        with self.db:
            self.db.execute('UPDATE citizens SET balance=0 WHERE user_id=102')
        with self.assertRaises(ValueError):
            decide_candidate(self.db,ident,102,True,self.now,self.config)
        self.assertEqual(self.balance(101),10000)
        self.assertEqual(self.db.execute('SELECT count(*) FROM candidates').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT status FROM candidate_requests WHERE id=?',(ident,)).fetchone()[0],'pending')

    def test_registration_window_and_last_minute_consent(self):
        """등록 시작 전·마감 후의 신청과 늦은 동의를 거절한다."""
        with self.assertRaises(ValueError):
            self.propose(stamp=self.now-3*86400)
        ident=self.propose()
        end=self.election()['registration_end']
        with self.assertRaises(ValueError):
            decide_candidate(self.db,ident,102,True,end,self.config)
        reconcile_candidates(self.db,end)
        self.assertEqual(self.db.execute('SELECT status FROM candidate_requests WHERE id=?',(ident,)).fetchone()[0],'expired')

    def test_age_and_candidate_ban(self):
        """시민 등록 경과일과 선거법상 출마 제한을 검사한다."""
        with self.db:
            self.db.execute('UPDATE citizens SET joined_at=? WHERE user_id=102',(self.now-6*86400,))
        with self.assertRaises(ValueError):
            self.propose()
        with self.db:
            self.db.execute('UPDATE citizens SET joined_at=? WHERE user_id=102',(self.now-7*86400,))
            self.db.execute('INSERT INTO election_candidacy_bans(user_id,starts_at,ends_at,reason,source_key) VALUES (?,?,?,?,?)',(102,self.now-1,self.now+1,'검사','ban'))
        with self.assertRaises(ValueError):
            self.propose()
        with self.db:
            self.db.execute('UPDATE election_candidacy_bans SET revoked_at=?',(self.now,))
        self.propose()

    def test_same_party_and_party_candidate_limit(self):
        """정당 혼합 조·정당별 중복 조와 동의 후 정당 변경을 차단한다."""
        rules=self.config['parties']
        request=propose_founding(self.db,101,'시민당','#3498DB','',[101,102],'party',self.now,rules)
        decide_request(self.db,request,102,True,self.now,rules)
        with self.assertRaises(ValueError):
            self.propose(actor=101,partner=103)
        ident=self.propose()
        change_membership(self.db,102,'leave',self.now)
        with self.assertRaises(ValueError):
            decide_candidate(self.db,ident,102,True,self.now,self.config)
        change_membership(self.db,102,'join',self.now,'시민당')
        self.register(key='valid')
        for user in (103,104):
            change_membership(self.db,user,'join',self.now,'시민당')
        with self.assertRaises(ValueError):
            self.propose(actor=103,partner=104,key='same-party')

    def test_duplicate_offices_and_governor_residence(self):
        """조의 두 사람 모두 다른 직책 중복 출마를 막고 등록 거주지를 사용한다."""
        self.register()
        with self.assertRaises(ValueError):
            self.propose(kind='parliament',actor=103,partner=102,share=200,key='duplicate')
        election=self.election('governor',103)
        self.assertEqual(election['department'],1)
        request=self.propose(kind='governor',actor=103,partner=None,share=200,key='governor')
        with self.db:
            self.db.execute('UPDATE citizens SET registered_department=2 WHERE user_id=103')
        with self.assertRaises(ValueError):
            decide_candidate(self.db,request,103,True,self.now,self.config)

    def test_zero_share_and_governor_single_confirmation(self):
        """0 Nex 분담도 동의는 필요하며 도지사는 본인이 최종 확정한다."""
        self.register(share=0)
        self.assertEqual((self.balance(101),self.balance(102)),(10000,9000))
        self.register(kind='governor',actor=103,partner=None,share=200,key='governor')
        self.assertEqual(self.balance(103),9800)

    def test_consecutive_three_regular_terms_block_same_office(self):
        """세 번 연속 같은 직책을 맡았다면 한 정규 임기를 건너뛰게 한다."""
        with self.db:
            for cycle in ('2026-10','2026-11','2026-12'):
                self.db.execute('INSERT INTO officials(user_id,position,term_start,election_cycle,election_office) VALUES (?,?,?,?,?)',(101,'대통령',1,cycle,'president'))
        with self.assertRaises(ValueError):
            self.propose()
        with self.db:
            self.db.execute("DELETE FROM officials WHERE election_cycle='2026-11'")
        self.propose()

    def test_pledges_daily_limit_history_and_no_pledge_expiry(self):
        """공동 공약 하루 한 번·이력 보존과 종료 시 미제출 사퇴를 확인한다."""
        candidate=self.register(pledges='')
        election=self.election()
        set_pledges(self.db,election['id'],101,'첫 공약','pledge1',self.now)
        set_pledges(self.db,election['id'],101,'첫 공약','pledge1',self.now)
        set_pledges(self.db,election['id'],102,'같은 날 한 번 수정','pledge2',self.now)
        with self.assertRaises(ValueError):
            set_pledges(self.db,election['id'],102,'다른 공약','pledge-extra',self.now)
        set_pledges(self.db,election['id'],102,'다음 날 공약','pledge3',self.now+86400)
        self.assertEqual(self.db.execute('SELECT count(*) FROM election_pledge_history WHERE candidate_id=?',(candidate,)).fetchone()[0],3)
        other=self.register(kind='governor',actor=103,partner=None,share=200,key='governor',pledges='')
        reconcile_candidates(self.db,election['campaign_end'])
        self.assertEqual(self.db.execute('SELECT candidate_status FROM candidates WHERE id=?',(other,)).fetchone()[0],'no_pledge')
        self.assertEqual(self.db.execute('SELECT is_active FROM candidates WHERE id=?',(candidate,)).fetchone()[0],1)

    def test_partner_withdrawal_and_reregistration_preserve_history(self):
        """한 명 사퇴로 조 전체를 취소하고 새 등록과 이전 사퇴 버튼을 구분한다."""
        candidate=self.register()
        election=self.election()
        withdraw_candidate(self.db,election['id'],102,'withdraw',self.now,candidate)
        newer=self.register(key='newer')
        withdraw_candidate(self.db,election['id'],102,'withdraw',self.now,candidate)
        self.assertNotEqual(candidate,newer)
        self.assertEqual(self.db.execute('SELECT is_active FROM candidates WHERE id=?',(newer,)).fetchone()[0],1)
        with self.assertRaises(ValueError):
            withdraw_candidate(self.db,election['id'],102,'old-button',self.now,candidate)
        self.assertEqual(self.db.execute('SELECT count(*) FROM candidate_fee_payments').fetchone()[0],4)

    def test_ineligibility_disqualifies_whole_ticket(self):
        """한 후보의 재적 상실이 조 전체 자격과 중복 출마 점유를 해제한다."""
        candidate=self.register()
        with self.db:
            self.db.execute('UPDATE citizens SET is_active=0 WHERE user_id=102')
        self.assertEqual(reconcile_candidates(self.db,self.now+1),1)
        self.assertEqual(reconcile_candidates(self.db,self.now+2),0)
        row=self.db.execute('SELECT * FROM candidates WHERE id=?',(candidate,)).fetchone()
        self.assertEqual((row['is_active'],row['candidate_status']),(0,'disqualified'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM election_participants').fetchone()[0],0)

    def test_refunds_wait_for_final_result_and_return_actual_shares(self):
        """결선 전 반환을 막고 당선 조의 실제 납부액을 한 번만 신규 발행한다."""
        candidate=self.register(share=321)
        election=self.election()['id']
        with self.assertRaises(ValueError):
            refund_registration_fees(self.db,election,self.now)
        self.finalize(election,candidate)
        self.assertEqual(refund_registration_fees(self.db,election,self.now),1000)
        self.assertEqual(refund_registration_fees(self.db,election,self.now),0)
        self.assertEqual((self.balance(101),self.balance(102)),(10000,10000))
        self.assertEqual(self.db.execute("SELECT count(*) FROM transactions WHERE transaction_type='election_fee_refund' AND source_account='mint'").fetchone()[0],2)

    def test_loser_fractional_refunds_accumulate_without_rounding_loss(self):
        """홀수 분담의 50%는 소수분으로 보관하고 1 Nex마다 실제 지급한다."""
        self.register(share=401)
        election=self.election()['id']
        self.finalize(election)
        self.assertEqual(refund_registration_fees(self.db,election,self.now),499)
        self.assertEqual([r[0] for r in self.db.execute('SELECT tenths FROM election_refund_fractions ORDER BY user_id')],[5,5])
        later=int(datetime(2027,1,24,10,tzinfo=KST).timestamp())
        self.register(share=401,key='next-cycle',stamp=later)
        election=self.election(stamp=later)['id']
        self.finalize(election)
        self.assertEqual(refund_registration_fees(self.db,election,later),501)
        self.assertEqual([r[0] for r in self.db.execute('SELECT tenths FROM election_refund_fractions ORDER BY user_id')],[0,0])

    def test_withdrawn_and_missing_pledge_have_no_refund(self):
        """사퇴·공약 미제출은 반환 원장만 정산하고 신규 Nex를 지급하지 않는다."""
        candidate=self.register()
        election=self.election()['id']
        withdraw_candidate(self.db,election,102,'withdraw',self.now,candidate)
        self.finalize(election)
        self.assertEqual(refund_registration_fees(self.db,election,self.now),0)
        self.assertEqual((self.balance(101),self.balance(102)),(9600,9400))
        self.assertEqual(self.db.execute('SELECT count(*) FROM candidate_fee_payments WHERE refunded_at IS NOT NULL').fetchone()[0],2)

    def test_migration_upgrade_preserves_old_index_data_and_pending_requests(self):
        """기존 전체 중복 제약을 활성 후보 제약으로 바꾸되 기록과 동의를 보존한다."""
        ident=self.propose()
        with self.db:
            self.db.execute('DROP INDEX unique_candidate')
            self.db.execute('CREATE UNIQUE INDEX unique_candidate ON candidates(election_id,user_id)')
        migrate_candidates(self.db)
        decide_candidate(self.db,ident,102,True,self.now,self.config)
        migrate_candidates(self.db)
        self.assertEqual(self.db.execute('SELECT count(*) FROM candidates').fetchone()[0],1)
        self.assertIn('WHERE',self.db.execute("SELECT sql FROM sqlite_master WHERE name='unique_candidate'").fetchone()[0])

    def test_active_or_infinite_prison_sentence_prevents_registration(self):
        """유한 형기와 무기징역 모두 출마 자격에서 제외한다."""
        with self.db:
            self.db.execute('CREATE TABLE IF NOT EXISTS prison_sentences(action_id INTEGER PRIMARY KEY,user_id INTEGER,started_at INTEGER,ends_at INTEGER,active INTEGER)')
            action=self.db.execute("INSERT INTO moderation_actions(message_id,guild_id,channel_id,user_id,rule_ids,punishment_type,reason,created_at,sanction_status,status) VALUES (789,99,88,102,'[]','timeout','검사',?,'success','success')",(self.now,)).lastrowid
            self.db.execute('INSERT INTO prison_sentences VALUES (?,?,?,?,1)',(action,102,self.now,self.now+60))
        with self.assertRaises(ValueError):
            self.propose()
        with self.db:
            self.db.execute('UPDATE prison_sentences SET ends_at=NULL')
        with self.assertRaises(ValueError):
            self.propose()
        with self.db:
            self.db.execute('UPDATE prison_sentences SET active=0')
        self.propose()


class CandidateCallbackTests(unittest.IsolatedAsyncioTestCase):
    """실제 후보 View·우편·역할 이벤트를 가짜 Discord로 검사한다."""

    async def asyncSetUp(self):
        """기존 검사 원장과 실제 시민 멤버 형식의 가짜 서버를 만든다."""
        from cogs.election_candidates import ElectionCandidates
        self.base=CandidateTests()
        self.base.setUp()
        self.db,self.now=self.base.db,self.base.now
        self.members={}
        for user in (101,102,103):
            member=MagicMock(spec=discord.Member)
            member.id,member.bot,member.roles=user,False,[SimpleNamespace(id=66)]
            member.guild=SimpleNamespace(id=99)
            self.members[user]=member
        self.bot=SimpleNamespace(target_guild=SimpleNamespace(id=99),citizen_role_id=66,add_view=MagicMock())
        self.economy=SimpleNamespace(lock=asyncio.Lock(),bot=self.bot,require_guild=self.require,send_pages=AsyncMock(),cog_app_command_error=AsyncMock())
        self.parties=SimpleNamespace(citizen=self.citizen)
        self.bot.get_cog=lambda name:{'Economy':self.economy,'Parties':self.parties}.get(name)
        self.database=patch('cogs.election_candidates.db',self.db)
        self.clock=patch('cogs.election_candidates.time',SimpleNamespace(time=lambda:self.now))
        self.database.start()
        self.clock.start()
        self.cog=ElectionCandidates(self.bot)

    async def asyncTearDown(self):
        """실행 중인 작업·View·임시 DB를 종료한다."""
        self.cog.cog_unload()
        self.clock.stop()
        self.database.stop()
        self.base.tearDown()

    def require(self,interaction):
        """기존 경제 Cog의 실제 단일 서버 검사를 호출한다."""
        from cogs.economy import Economy
        Economy.require_guild(self.economy,interaction)

    async def citizen(self,user):
        """현재 시민 역할을 실제 변경 가능한 가짜 멤버에서 확인한다."""
        if 66 not in {r.id for r in self.members[user].roles}:
            raise ValueError('현재 시민권이 필요합니다.')
        return self.members[user]

    def interaction(self,user=102,guild=99):
        """개인 응답을 수집하고 실제 API 호출은 하지 않는 상호작용을 만든다."""
        return SimpleNamespace(id=123456,user=self.members[user],guild_id=guild,data={},
            response=SimpleNamespace(defer=AsyncMock(),send_message=AsyncMock(),send_modal=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))

    async def test_persistent_request_restart_and_exactly_once_callback(self):
        """재등록된 러닝메이트 버튼으로 한 번만 후보·결제를 확정한다."""
        ident=self.base.propose()
        await self.cog.cog_load()
        self.assertTrue(self.cog.views[ident].is_persistent())
        await self.cog.views[ident].accept(self.interaction())
        await self.cog.views[ident].accept(self.interaction())
        self.assertEqual((self.base.balance(101),self.base.balance(102)),(9600,9400))
        self.assertEqual(self.db.execute('SELECT count(*) FROM candidates').fetchone()[0],1)

    async def test_wrong_recipient_guild_and_lost_citizenship(self):
        """제삼자·다른 서버·시민권 상실 상태에서 결제를 확정하지 않는다."""
        ident=self.base.propose()
        with self.assertRaises(ValueError):
            await self.cog.decide(self.interaction(103),ident,True)
        with self.assertRaises(discord.app_commands.CheckFailure):
            await self.cog.decide(self.interaction(guild=100),ident,True)
        self.members[101].roles=[]
        with self.assertRaises(ValueError):
            await self.cog.decide(self.interaction(),ident,True)
        self.assertEqual(self.base.balance(102),10000)

    async def test_long_pledge_embed_and_full_text_button(self):
        """서식 이스케이프가 늘어난 공약도 Embed 제한과 전문 열람을 유지한다."""
        ident=self.base.propose(pledges='_*_'*1000)
        embed=self.cog.request_embed(ident)
        self.assertLessEqual(len(embed.description),4096)
        self.assertLessEqual(len(embed),6000)
        self.assertTrue(all(len(field.value)<=1024 for field in embed.fields))
        await self.cog.request_view(ident).pledges(self.interaction())
        lines=self.economy.send_pages.call_args.args[2]
        self.assertGreater(len(''.join(lines)),3000)

    async def test_combined_mailbox_owner_check(self):
        """우편 Select가 본인 후보 요청만 열고 정당 우편도 함께 조회한다."""
        from cogs.election_candidates import ElectionInbox
        ident=self.base.propose()
        view=ElectionInbox(self.cog,102)
        interaction=self.interaction()
        interaction.data={'values':[f'c:{ident}']}
        await view.open_request(interaction)
        self.assertTrue(interaction.response.send_message.call_args.kwargs['view'].is_persistent())
        other=ElectionInbox(self.cog,103)
        with self.assertRaises(ValueError):
            await other.open_request(interaction)

    async def test_citizenship_loss_event_disqualifies_ticket(self):
        """실제 시민 역할 제거 이벤트가 러닝메이트 조 전체를 해제한다."""
        candidate=self.base.register()
        before=SimpleNamespace(roles=[SimpleNamespace(id=66)])
        after=self.members[102]
        after.roles=[]
        await self.cog.on_member_update(before,after)
        self.assertEqual(self.db.execute('SELECT candidate_status FROM candidates WHERE id=?',(candidate,)).fetchone()[0],'disqualified')

    async def test_candidate_list_defers_before_paged_followup(self):
        """후보 소개는 초기 응답을 먼저 지연하고 득표를 노출하지 않는다."""
        self.base.register()
        interaction=self.interaction()
        await self.cog.candidates(interaction,'president')
        interaction.response.defer.assert_awaited_once()
        lines=self.economy.send_pages.call_args.args[2]
        self.assertIn('기호 1',''.join(lines))
        self.assertNotIn('득표',''.join(lines))
