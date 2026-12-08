"""실제 운영 원장과 Discord 없이 정당 동의·재산·권한·오프라인 처리를 검사한다."""

import json
import unittest
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock,MagicMock,patch

import discord

import test_basics as fixture
from util.election_schedule import load_elections
from util.parties import (migrate_parties,propose_founding,propose_party,decide_request,
    change_membership,membership,edit_party,donate_party,finish_dissolutions)
from util.economy import open_account
from util.public_finance import retire_treasury


def tearDownModule():
    """임시 템플릿과 파일만 정리한다."""
    fixture.tearDownModule()


class PartyTests(unittest.TestCase):
    """기존 스키마 위에서 정책·동시 요청 방어·영구 동의를 검증한다."""

    def setUp(self):
        """서로 다른 시민과 독립된 메모리 원장을 준비한다."""
        self.base=fixture.Basics()
        self.base.setUp()
        self.db,self.now=self.base.db,self.base.stamp
        self.rules=load_elections()['parties']
        migrate_parties(self.db)
        retire_treasury(self.db,self.now)
        self.base.fund(10000)
        for user in range(103,116):
            open_account(self.db,user,1,f'open:{user}',self.now)

    def tearDown(self):
        """각 검사에서 만든 원장 연결만 닫는다."""
        self.base.tearDown()

    def found(self,name='시민당',actor=101,partner=102):
        """두 시민의 동의를 모두 거쳐 정당을 생성한다."""
        ident=propose_founding(self.db,actor,name,'#3498DB','시민을 위한 정당',[actor,partner],f'found:{name}',self.now,self.rules)
        decide_request(self.db,ident,partner,True,self.now,self.rules)
        return membership(self.db.cursor(),actor)['id']

    def request(self,kind,target=None,key=None):
        """첫 정당 대표의 요청을 일관된 키로 만든다."""
        return propose_party(self.db,101,kind,target,key or f'request:{kind}',self.now,self.rules)

    def test_founding_requires_all_consents_and_charges_once(self):
        """마지막 동의 전에는 결제하지 않고 중복 동의에도 한 번만 소각한다."""
        ident=propose_founding(self.db,101,'시민당','#3498DB','소개',[101,102,103],'found',self.now,self.rules)
        decide_request(self.db,ident,102,True,self.now,self.rules)
        self.assertEqual(self.base.balance(),10000)
        self.assertEqual(self.db.execute('SELECT count(*) FROM parties').fetchone()[0],0)
        decide_request(self.db,ident,103,True,self.now,self.rules)
        decide_request(self.db,ident,103,True,self.now,self.rules)
        self.assertEqual(self.base.balance(),9000)
        self.assertEqual(self.db.execute('SELECT count(*) FROM party_members').fetchone()[0],3)
        self.assertEqual(self.db.execute('SELECT count(*) FROM mailbox_messages WHERE party_request_id=?',(ident,)).fetchone()[0],3)
        self.assertEqual(self.db.execute("SELECT destination_account FROM transactions WHERE transaction_type='party_founding'").fetchone()[0],'sink')

    def test_outsider_and_rejection_do_not_charge(self):
        """요청 대상이 아닌 사람은 동의할 수 없고 거절된 창당은 결제하지 않는다."""
        ident=propose_founding(self.db,101,'당','#aabbcc','',[101,102],'found',self.now,self.rules)
        with self.assertRaises(ValueError):
            decide_request(self.db,ident,103,True,self.now,self.rules)
        self.assertEqual(decide_request(self.db,ident,102,False,self.now,self.rules),'rejected')
        decide_request(self.db,ident,102,True,self.now,self.rules)
        self.assertEqual(self.base.balance(),10000)

    def test_insufficient_funds_rolls_back_final_consent(self):
        """잔액 부족은 마지막 동의와 소속 변경까지 되돌리고 재시도할 수 있다."""
        ident=propose_founding(self.db,101,'당','#aabbcc','',[101,102],'found',self.now,self.rules)
        with self.db:
            self.db.execute('UPDATE citizens SET balance=1 WHERE user_id=101')
        with self.assertRaises(ValueError):
            decide_request(self.db,ident,102,True,self.now,self.rules)
        self.assertEqual(self.db.execute('SELECT decision FROM party_consents WHERE request_id=? AND user_id=102',(ident,)).fetchone()[0],'pending')
        self.base.fund(1000)
        decide_request(self.db,ident,102,True,self.now,self.rules)
        self.assertEqual(self.base.balance(),1)

    def test_limits_normalized_names_and_membership(self):
        """최대 정당 수·정규화 이름 중복·중복 소속을 차단한다."""
        self.found('ABC')
        for name in ('abc','ＡＢＣ'):
            with self.assertRaises(ValueError):
                propose_founding(self.db,103,name,'#abcdef','',[103,104],f'new:{name}',self.now,self.rules)
        with self.assertRaises(ValueError):
            propose_founding(self.db,103,'다른당','#abcdef','',[103,101],'bad-member',self.now,self.rules)
        rules={**self.rules,'maximum':1}
        with self.assertRaises(ValueError):
            propose_founding(self.db,103,'다른당','#abcdef','',[103,104],'full',self.now,rules)
        with self.assertRaises(ValueError):
            propose_founding(self.db,103,'당','#abcdef','',[103],'one',self.now,self.rules)

    def test_join_leave_and_kick_do_not_auto_dissolve(self):
        """무료 가입·탈퇴·대표 추방과 한 명 정당의 유지 정책을 검증한다."""
        ident=self.found()
        change_membership(self.db,103,'join',self.now,'시민당')
        with self.assertRaises(ValueError):
            change_membership(self.db,103,'join',self.now,'시민당')
        with self.assertRaises(ValueError):
            change_membership(self.db,102,'kick',self.now,target=103)
        change_membership(self.db,101,'kick',self.now,target=103)
        change_membership(self.db,102,'leave',self.now)
        self.assertEqual(self.db.execute('SELECT is_active FROM parties WHERE id=?',(ident,)).fetchone()[0],1)
        with self.assertRaises(ValueError):
            change_membership(self.db,101,'leave',self.now)

    def test_transfer_consent_and_old_leader_authority(self):
        """동의 전에는 대표가 유지되고 확정 후 이전 대표의 권한을 회수한다."""
        ident=self.found()
        request=self.request('transfer',102)
        self.assertEqual(membership(self.db.cursor(),101)['leader_id'],101)
        decide_request(self.db,request,102,True,self.now,self.rules)
        decide_request(self.db,request,102,True,self.now,self.rules)
        self.assertEqual(self.db.execute('SELECT leader_id FROM parties WHERE id=?',(ident,)).fetchone()[0],102)
        with self.assertRaises(ValueError):
            self.request('invite',103)
        positions=dict(self.db.execute('SELECT user_id,position FROM party_members WHERE party_id=?',(ident,)))
        self.assertEqual(positions,{101:'당원',102:'대표'})

    def test_invite_rechecks_target_and_representative(self):
        """초대 대상과 제안자의 현재 소속·대표 권한을 수락 시 다시 검사한다."""
        self.found()
        invite=self.request('invite',103)
        change_membership(self.db,103,'join',self.now,'시민당')
        with self.assertRaises(ValueError):
            decide_request(self.db,invite,103,True,self.now,self.rules)
        change_membership(self.db,103,'leave',self.now)
        transfer=self.request('transfer',102)
        decide_request(self.db,transfer,102,True,self.now,self.rules)
        with self.assertRaises(ValueError):
            decide_request(self.db,invite,103,True,self.now,self.rules)

    def test_rename_cost_cooldown_and_duplicate_requests(self):
        """이름 변경만 비용을 소각하고 재전송·색상 수정에 중복 청구하지 않는다."""
        self.found()
        edit_party(self.db,101,'새당',None,None,'rename',self.now,self.rules)
        edit_party(self.db,101,'새당',None,None,'rename',self.now,self.rules)
        edit_party(self.db,101,None,'#112233',None,'color',self.now,self.rules)
        self.assertEqual(self.base.balance(),8800)
        with self.assertRaises(ValueError):
            edit_party(self.db,101,'다음당',None,None,'early',self.now+6*86400,self.rules)
        edit_party(self.db,101,'다음당',None,None,'ready',self.now+7*86400,self.rules)
        self.assertEqual(self.base.balance(),8600)

    def test_donations_conserve_currency_and_are_idempotent(self):
        """기부는 개인에서 정당으로 이전하며 음수·초과액·재전송을 방어한다."""
        ident=self.found()
        donate_party(self.db,101,123,'donate',self.now)
        donate_party(self.db,101,123,'donate',self.now)
        self.assertEqual(self.base.balance(),8877)
        self.assertEqual(self.db.execute('SELECT balance FROM parties WHERE id=?',(ident,)).fetchone()[0],123)
        for amount in (-1,0,True,999999):
            with self.assertRaises(ValueError):
                donate_party(self.db,101,amount,f'bad:{amount}',self.now)

    def test_offline_dissolution_threshold_and_archived_assets(self):
        """기한에 1/3 이상 찬성하면 한 번만 해산하고 보관 재산을 유지한다."""
        ident=self.found()
        change_membership(self.db,103,'join',self.now,'시민당')
        donate_party(self.db,101,50,'donate',self.now)
        request=self.request('dissolve')
        decide_request(self.db,request,102,True,self.now,self.rules)
        self.assertEqual(finish_dissolutions(self.db,self.now+86399),0)
        self.assertEqual(finish_dissolutions(self.db,self.now+3*86400),1)
        self.assertEqual(finish_dissolutions(self.db,self.now+4*86400),0)
        row=self.db.execute('SELECT * FROM parties WHERE id=?',(ident,)).fetchone()
        self.assertEqual((row['is_active'],row['balance']),(0,50))
        self.assertEqual(self.db.execute('SELECT count(*) FROM party_members WHERE party_id=?',(ident,)).fetchone()[0],0)
        self.assertTrue(json.loads(self.db.execute('SELECT result FROM party_requests WHERE id=?',(request,)).fetchone()[0])['passed'])

    def test_dissolution_denominator_is_frozen_and_votes_can_change(self):
        """투표 시작 명부로 분모를 고정하고 마감 전 찬반 변경을 반영한다."""
        ident=self.found()
        change_membership(self.db,103,'join',self.now,'시민당')
        change_membership(self.db,104,'join',self.now,'시민당')
        request=self.request('dissolve')
        decide_request(self.db,request,101,True,self.now,self.rules)
        decide_request(self.db,request,101,False,self.now+1,self.rules)
        decide_request(self.db,request,102,True,self.now+2,self.rules)
        change_membership(self.db,103,'leave',self.now+3)
        finish_dissolutions(self.db,self.now+86400)
        self.assertEqual(self.db.execute('SELECT is_active FROM parties WHERE id=?',(ident,)).fetchone()[0],1)
        result=json.loads(self.db.execute('SELECT result FROM party_requests WHERE id=?',(request,)).fetchone()[0])
        self.assertEqual((result['yes'],result['total'],result['passed']),(1,4,False))

    def test_migration_preserves_data_and_pending_consents(self):
        """다시 마이그레이션해도 동의 대기와 기존 잔액을 삭제하지 않는다."""
        ident=propose_founding(self.db,101,'당','#aabbcc','',[101,102],'found',self.now,self.rules)
        migrate_parties(self.db)
        self.assertEqual(self.db.execute('SELECT count(*) FROM party_consents WHERE request_id=?',(ident,)).fetchone()[0],2)
        decide_request(self.db,ident,102,True,self.now,self.rules)
        migrate_parties(self.db)
        self.assertEqual(self.base.balance(),9000)


class PartyCallbackTests(unittest.IsolatedAsyncioTestCase):
    """실제 View·Cog 콜백의 시민권·수신자·재등록·우편 연동을 검사한다."""

    async def asyncSetUp(self):
        """가짜 Discord 서버와 실제 임시 SQLite 처리기를 연결한다."""
        from cogs.parties import Parties
        from cogs.economy import Economy
        self.base=fixture.Basics()
        self.base.setUp()
        self.db,self.now=self.base.db,self.base.stamp
        migrate_parties(self.db)
        self.base.fund(5000)
        self.members={}
        for user in (101,102):
            member=MagicMock(spec=discord.Member)
            member.id,member.bot,member.roles=user,False,[SimpleNamespace(id=66)]
            self.members[user]=member
        self.guild=SimpleNamespace(fetch_member=AsyncMock(side_effect=self.fetch))
        self.bot=SimpleNamespace(target_guild=SimpleNamespace(id=99),citizen_role_id=66,add_view=MagicMock(),get_guild=lambda ident:self.guild)
        self.economy=SimpleNamespace(lock=asyncio.Lock(),bot=self.bot,cog_app_command_error=AsyncMock())
        self.economy.require_guild=self.require
        self.bot.get_cog=lambda name:self.economy
        self.database=patch('cogs.parties.db',self.db)
        self.database.start()
        self.cog=Parties(self.bot)

    async def asyncTearDown(self):
        """영구 View와 작업을 멈추고 임시 연결만 정리한다."""
        self.cog.cog_unload()
        self.database.stop()
        self.base.tearDown()

    def require(self,interaction):
        """실제 경제 처리기의 단일 서버 검사로 위임한다."""
        from cogs.economy import Economy
        Economy.require_guild(self.economy,interaction)

    async def fetch(self,user):
        """검사에 등록한 시민만 Discord 조회 결과로 반환한다."""
        return self.members[user]

    def interaction(self,user=102,guild=99):
        """개인 응답을 수집하는 실제 멤버 형식의 상호작용을 만든다."""
        return SimpleNamespace(id=123456,user=self.members[user],guild_id=guild,response=SimpleNamespace(defer=AsyncMock(),send_message=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))

    def propose(self):
        """검사 중 결제 전 상태의 공동 창당 신청을 만든다."""
        return propose_founding(self.db,101,'시민당','#3498DB','소개',[101,102],'found',self.now,self.cog.rules())

    async def test_persistent_accept_callback_and_restart_registration(self):
        """재시작 등록된 영구 버튼을 눌러 한 번만 창당하고 잔액을 확인한다."""
        ident=self.propose()
        await self.cog.cog_load()
        view=self.cog.views[ident]
        self.assertTrue(view.is_persistent())
        await view.accept(self.interaction())
        await view.accept(self.interaction())
        self.assertEqual(self.base.balance(),4000)
        self.assertEqual(self.db.execute('SELECT count(*) FROM parties').fetchone()[0],1)
        result=self.cog.request_embed(ident).to_dict()
        self.assertLess(len(str(result)),6000)
        self.assertIn('확정',str(result))

    async def test_current_citizenship_and_wrong_guild_are_rejected(self):
        """과거 시민 기록이 있어도 실제 시민 역할이 없거나 다른 서버면 차단한다."""
        ident=self.propose()
        self.members[102].roles=[]
        with self.assertRaises(ValueError):
            await self.cog.decide(self.interaction(),ident,True)
        with self.assertRaises(discord.app_commands.CheckFailure):
            await self.cog.decide(self.interaction(guild=100),ident,True)
        self.assertEqual(self.base.balance(),5000)

    async def test_non_recipient_cannot_confirm_transfer(self):
        """대표 양도 대상 외에는 같은 정당원이어도 수락할 수 없다."""
        ident=self.propose()
        decide_request(self.db,ident,102,True,self.now,self.cog.rules())
        transfer=propose_party(self.db,101,'transfer',102,'transfer',self.now,self.cog.rules())
        with self.assertRaises(ValueError):
            await self.cog.request_view(transfer).accept(self.interaction(101))
        self.assertEqual(membership(self.db.cursor(),101)['leader_id'],101)

    async def test_inbox_select_opens_own_request_only(self):
        """우편 Select가 본인의 요청과 영구 버튼을 실제 콜백으로 연다."""
        from cogs.parties import PartyMailbox
        ident=self.propose()
        view=PartyMailbox(self.cog,102)
        interaction=self.interaction()
        interaction.data={'values':[str(ident)]}
        await view.open_request(interaction)
        kwargs=interaction.response.send_message.call_args.kwargs
        self.assertTrue(kwargs['ephemeral'])
        self.assertTrue(kwargs['view'].is_persistent())
        self.assertIn('창당',kwargs['embed'].title)

    async def test_member_pages_defer_initial_response(self):
        """정당 당원 조회가 후속 페이지 전송 전에 초기 응답을 지연한다."""
        ident=self.propose()
        decide_request(self.db,ident,102,True,self.now,self.cog.rules())
        self.economy.send_pages=AsyncMock()
        interaction=self.interaction()
        await self.cog.dashboard(interaction,'members')
        interaction.response.defer.assert_awaited_once()
        self.economy.send_pages.assert_awaited_once()

    async def test_party_ranking_defers_initial_response(self):
        """공식 정당 순위도 초기 응답 후 페이지를 전송한다."""
        from cogs.official_commands import OfficialCommands
        self.economy.send_pages=AsyncMock()
        official=OfficialCommands(self.bot)
        interaction=self.interaction()
        with patch('cogs.official_commands.db',self.db):
            await official.party_ranking.callback(official,interaction)
        interaction.response.defer.assert_awaited_once()
        self.economy.send_pages.assert_awaited_once()
