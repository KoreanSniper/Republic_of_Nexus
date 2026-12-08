"""가짜 API로 선거법 외부 집행·부분 실패·복원·미환수 수량을 검사한다."""

from datetime import datetime,timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,patch

import discord
import test_election_law_ui as fixture
from util.election_law_enforcement import flush_law_effects
from util.election_law import lodge_appeal,resolve_appeal
from util.parties import propose_founding,decide_request,propose_party,finish_dissolutions,change_membership


def tearDownModule():
    """검사 전용 템플릿과 임시 폴더만 닫는다."""
    fixture.tearDownModule()


class FakeRole:
    """역할 계층·권한을 실제 API 없이 비교한다."""

    def __init__(self,ident,position=10,permissions=0):
        """명시적 역할 ID와 순서·권한을 저장한다."""
        self.id,self.position,self.managed=ident,position,False
        self.permissions=SimpleNamespace(value=permissions)

    def __ge__(self,other):
        """봇 역할 순서보다 높은지 확인한다."""
        return self.position>=(other.position if isinstance(other,FakeRole) else other)

    def is_default(self):
        """이 가짜 상품 역할은 기본 역할이 아님을 반환한다."""
        return False


class LawEnforcementTests(unittest.IsolatedAsyncioTestCase):
    """원장 한 번·외부 재시도·다른 제재 보존을 확인한다."""

    async def asyncSetUp(self):
        """UI 검사 원장과 변경 가능한 가짜 역할·타임아웃을 재사용한다."""
        self.base=fixture.LawCallbackTests()
        await self.base.asyncSetUp()
        self.cog,self.db,self.now=self.base.cog,self.base.db,self.base.now
        self.guild,self.member=self.base.guild,self.base.members[101]
        self.guild.me.guild_permissions=SimpleNamespace(moderate_members=True,manage_roles=True)
        self.member.top_role=10
        self.member.guild_permissions=SimpleNamespace(administrator=False)
        self.member.timed_out_until=None
        self.member.timeout=AsyncMock(side_effect=self.set_timeout)
        self.member.remove_roles=AsyncMock(side_effect=self.remove_role)
        self.member.add_roles=AsyncMock(side_effect=self.add_role)
        self.roles={}
        self.guild.get_role=lambda ident:self.roles.get(ident)

    async def asyncTearDown(self):
        """가짜 서버 작업과 독립 원장을 정리한다."""
        await self.base.asyncTearDown()

    async def set_timeout(self,until,**kwargs):
        """실제 Discord 대신 가짜 멤버의 만료 시각을 변경한다."""
        self.member.timed_out_until=until

    async def remove_role(self,role,**kwargs):
        """가짜 멤버에게서 지정 역할만 제거한다."""
        self.member.roles=[r for r in self.member.roles if r.id!=role.id]

    async def add_role(self,role,**kwargs):
        """가짜 멤버에게 지정 역할을 중복 없이 복원한다."""
        if role not in self.member.roles:
            self.member.roles.append(role)

    def decide(self,code,key,options=None):
        """기존 법률 코어로 증거 확인 사건을 생성한다."""
        ident=self.base.base.report(code,key)
        self.base.base.decide(ident,options=options)
        return ident

    def only(self,report,kind):
        """검사할 외부 의무 이외는 이 검사에서 실행하지 않게 한다."""
        with self.db:
            self.db.execute("UPDATE election_law_effects SET status='done' WHERE report_id=? AND kind!=?",(report,kind))
        return self.db.execute('SELECT * FROM election_law_effects WHERE report_id=? AND kind=?',(report,kind)).fetchone()

    async def flush(self,stamp=None):
        """실제 시간과 무관한 명시적 검사 시각에서 집행 대기열을 처리한다."""
        with patch('util.election_law_enforcement.time.time',return_value=self.now+5 if stamp is None else stamp):
            await flush_law_effects(self.cog)

    def repeated_spam(self):
        """명세의 두 번째 홍보 도배 타임아웃 의무를 만든다."""
        self.decide('campaign_spam','first')
        ident=self.decide('campaign_spam','second')
        self.db.execute("UPDATE election_law_effects SET status='done' WHERE report_id!=?",(ident,))
        self.db.commit()
        return ident,self.only(ident,'timeout')

    async def test_timeout_is_absolute_and_does_not_stack(self):
        """같은 집행을 다시 읽어도 타임아웃을 누적 연장하지 않는다."""
        ident,row=self.repeated_spam()
        expected=json.loads(row['payload'])['until']
        await self.flush()
        await self.flush(self.now+100)
        self.member.timeout.assert_awaited_once()
        self.assertEqual(int(self.member.timed_out_until.timestamp()),expected)
        action=self.db.execute("SELECT * FROM moderation_actions WHERE punishment_type='timeout'").fetchone()
        self.assertEqual(action['timeout_seconds'],3600)

    async def test_longer_unrelated_timeout_is_preserved(self):
        """다른 사유의 긴 타임아웃을 선거법 짧은 기간으로 줄이지 않는다."""
        self.repeated_spam()
        self.member.timed_out_until=datetime.fromtimestamp(self.now+9000,timezone.utc)
        await self.flush()
        self.member.timeout.assert_not_awaited()

    async def test_expired_unapplied_timeout_does_not_restart(self):
        """중단 중 절대 기한이 지난 제재를 재실행 시 새 한 시간으로 시작하지 않는다."""
        self.repeated_spam()
        await self.flush(self.now+10000)
        self.member.timeout.assert_not_awaited()
        action=self.db.execute("SELECT status FROM moderation_actions WHERE punishment_type='timeout'").fetchone()
        self.assertEqual(action[0],'expired')

    async def test_role_removal_snapshot_and_retry(self):
        """역할 회수 실패 후 재시도해도 원래 역할 스냅샷과 벌금을 복제하지 않는다."""
        role=FakeRole(77)
        self.roles[77]=role
        self.member.roles=[role]
        ident=self.decide('ballot_disclosure','roles',{'revoke_roles':[77]})
        row=self.only(ident,'revoke_authority')
        self.member.remove_roles.side_effect=OSError('응답 실패')
        await self.flush()
        payload=json.loads(self.db.execute('SELECT payload FROM election_law_effects WHERE id=?',(row['id'],)).fetchone()[0])
        self.assertEqual(payload['applied_roles'],[77])
        self.member.remove_roles.side_effect=self.remove_role
        await self.flush(self.now+130)
        self.assertEqual(self.member.roles,[])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM financial_fines').fetchone()[0],1)

    async def test_appeal_restores_only_original_role_once(self):
        """재심 취소가 실제 회수한 원래 역할만 한 번 복원한다."""
        role=FakeRole(77)
        self.roles[77]=role
        self.member.roles=[role]
        ident=self.decide('ballot_disclosure','appealroles',{'revoke_roles':[77]})
        self.only(ident,'revoke_authority')
        await self.flush()
        lodge_appeal(self.db,ident,101,'재심 자료','',self.now+10)
        resolve_appeal(self.db,ident,999,False,'취소 확인',self.now+11)
        self.only(ident,'restore_roles_timeout')
        await self.flush(self.now+12)
        await self.flush(self.now+13)
        self.assertEqual(self.member.roles,[role])
        self.member.add_roles.assert_awaited_once()

    async def test_changed_role_permissions_are_not_silently_restored(self):
        """회수 후 관리자 권한이 붙은 역할을 옛 상품 역할로 간주해 복원하지 않는다."""
        role=FakeRole(77)
        self.roles[77]=role
        self.member.roles=[role]
        ident=self.decide('ballot_disclosure','changedroles',{'revoke_roles':[77]})
        self.only(ident,'revoke_authority')
        await self.flush()
        lodge_appeal(self.db,ident,101,'재심 자료','',self.now+10)
        resolve_appeal(self.db,ident,999,False,'취소 확인',self.now+11)
        row=self.only(ident,'restore_roles_timeout')
        role.permissions.value=8
        await self.flush(self.now+12)
        self.member.add_roles.assert_not_awaited()
        self.assertEqual(self.db.execute('SELECT status FROM election_law_effects WHERE id=?',(row['id'],)).fetchone()[0],'pending')

    async def test_delete_message_is_idempotent(self):
        """실제 메시지 ID가 확정되면 삭제 완료 건을 반복 호출하지 않는다."""
        ident=self.decide('campaign_spam','delete')
        row=self.only(ident,'delete_messages')
        payload=json.loads(row['payload'])
        payload['links']=['https://discord.com/channels/99/201/301']
        with self.db:
            self.db.execute('UPDATE election_law_effects SET payload=? WHERE id=?',(json.dumps(payload),row['id']))
        message=SimpleNamespace(delete=AsyncMock())
        channel=SimpleNamespace(get_partial_message=lambda ident:message)
        self.guild.get_channel_or_thread=lambda ident:channel
        await self.flush()
        await self.flush(self.now+130)
        message.delete.assert_awaited_once()

    async def test_screenshot_is_not_treated_as_discord_message(self):
        """증거 이미지 URL만으로 임의 채널 메시지를 삭제하지 않는다."""
        ident=self.decide('campaign_spam','screenshot')
        row=self.only(ident,'delete_messages')
        self.guild.get_channel_or_thread=AsyncMock()
        await self.flush()
        self.guild.get_channel_or_thread.assert_not_called()
        current=self.db.execute('SELECT status,error FROM election_law_effects WHERE id=?',(row['id'],)).fetchone()
        self.assertEqual(current['status'],'pending')
        self.assertIn('메시지 HTTPS',current['error'])

    async def test_partial_goods_recovery_and_appeal_refund(self):
        """가능한 재고만 회수하고 추가 확보분·재심 환급을 중복 없이 기록한다."""
        with self.db:
            self.db.execute('INSERT INTO goods_catalog(id,name,category) VALUES (?,?,?)',('law-test-ore','검사 광물','raw'))
            self.db.execute('INSERT INTO citizen_inventory VALUES (101,?,1,2)',('law-test-ore',))
        ident=self.decide('bribery','goods',{'recovery_goods':[{'product':'law-test-ore','region':1,'quantity':3}]})
        row=self.only(ident,'recover_goods_roles')
        await self.flush()
        self.assertEqual(self.db.execute('SELECT collected FROM election_law_goods').fetchone()[0],2)
        self.assertEqual(self.db.execute('SELECT status FROM election_law_effects WHERE id=?',(row['id'],)).fetchone()[0],'pending')
        with self.db:
            self.db.execute('UPDATE citizen_inventory SET quantity=1 WHERE product_id=?',('law-test-ore',))
        await self.flush(self.now+130)
        self.assertEqual(self.db.execute('SELECT collected FROM election_law_goods').fetchone()[0],3)
        self.assertEqual(self.db.execute('SELECT quantity FROM citizen_inventory WHERE product_id=?',('law-test-ore',)).fetchone()[0],0)
        lodge_appeal(self.db,ident,101,'재심','',self.now+140)
        resolve_appeal(self.db,ident,999,False,'취소',self.now+141)
        self.assertEqual(self.db.execute('SELECT quantity FROM citizen_inventory WHERE product_id=?',('law-test-ore',)).fetchone()[0],3)

    def configure_dm(self,send=None):
        """동일 봇이 보낸 DM 이력을 가짜 채널에 보존한다."""
        self.dm_messages=[]
        async def history(**kwargs):
            """실제 Discord를 읽지 않고 가짜 전송 이력만 돌려준다."""
            for message in self.dm_messages:
                yield message
        self.dm=SimpleNamespace(history=history)
        async def default_send(**kwargs):
            """전송 Embed를 가짜 DM 이력과 결과에 저장한다."""
            message=SimpleNamespace(id=123456,author=SimpleNamespace(id=888),embeds=[kwargs['embed']])
            self.dm_messages.append(message)
            return message
        self.dm_target=SimpleNamespace(dm_channel=self.dm,send=AsyncMock(side_effect=send or default_send))
        self.cog.bot.get_user=lambda user:self.dm_target
        self.cog.bot.user=SimpleNamespace(id=888)

    async def test_notice_stores_mail_before_dm_and_adds_payment_button(self):
        """DM과 별도로 우편을 한 번 저장하고 실제 미납 납부 버튼을 재사용한다."""
        with self.db:
            self.db.execute('UPDATE citizens SET balance=20 WHERE user_id=101')
        ident=self.decide('unsolicited_dm','notice')
        self.only(ident,'notice')
        self.configure_dm()
        view=discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(label='미납액 납부',custom_id='test:payment'))
        fines=SimpleNamespace(unpaid_total=lambda user:480,payment_view=lambda user:view)
        original=self.cog.bot.get_cog
        self.cog.bot.get_cog=lambda name:fines if name=='Fines' else original(name)
        await self.flush()
        await self.flush(self.now+130)
        self.dm_target.send.assert_awaited_once()
        self.assertIs(self.dm_target.send.call_args.kwargs['view'],view)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM mailbox_messages WHERE law_report_id=?',(ident,)).fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT notice_status FROM moderation_actions').fetchone()[0],'success')

    async def test_lost_notice_response_recovers_from_dm_history(self):
        """DM 성공 응답이 유실돼도 같은 통지를 다시 보내지 않는다."""
        ident=self.decide('unsolicited_dm','lostnotice')
        row=self.only(ident,'notice')
        async def lost_send(**kwargs):
            """전송은 기록하되 네트워크 응답만 유실시킨다."""
            self.dm_messages.append(SimpleNamespace(id=555,author=SimpleNamespace(id=888),embeds=[kwargs['embed']]))
            raise OSError('응답 유실')
        self.configure_dm(lost_send)
        await self.flush()
        self.assertEqual(self.db.execute('SELECT status FROM election_law_effects WHERE id=?',(row['id'],)).fetchone()[0],'uncertain')
        await self.flush(self.now+130)
        self.dm_target.send.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT status FROM election_law_effects WHERE id=?',(row['id'],)).fetchone()[0],'done')

    async def test_blocked_dm_retains_mail_without_financial_retry(self):
        """DM 차단은 우편을 남기며 벌금·포상금을 다시 실행하지 않는다."""
        ident=self.decide('unsolicited_dm','blockednotice')
        row=self.only(ident,'notice')
        error=discord.Forbidden(SimpleNamespace(status=403,reason='Forbidden'),{'message':'DM blocked','code':50007})
        self.configure_dm()
        self.dm_target.send.side_effect=error
        await self.flush()
        self.assertEqual(self.db.execute('SELECT status FROM election_law_effects WHERE id=?',(row['id'],)).fetchone()[0],'done')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM mailbox_messages WHERE law_report_id=?',(ident,)).fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT notice_status FROM moderation_actions').fetchone()[0],'failed')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM financial_fines').fetchone()[0],1)

    def found_party(self):
        """정당 원장의 실제 양측 동의로 검사 정당을 설립한다."""
        rules=self.base.base.config['parties']
        ident=propose_founding(self.db,101,'검사당','#3498DB','검사',[101,102],'law-found',self.now,rules)
        decide_request(self.db,ident,102,True,self.now,rules)
        party=self.db.execute('SELECT party_id FROM party_requests WHERE id=?',(ident,)).fetchone()[0]
        return ident,party

    async def test_void_founding_and_appeal_preserve_original_membership(self):
        """위법 창당 무효·재심 복구가 기존 회원 가입일과 정당 재산을 보존한다."""
        request,party=self.found_party()
        original=[tuple(r) for r in self.db.execute('SELECT * FROM party_members ORDER BY user_id')]
        ident=self.decide('party_fraud','partyfound',{'party_activity':{'request_id':request}})
        self.only(ident,'void_party_activity')
        await self.flush()
        self.assertEqual(self.db.execute('SELECT is_active FROM parties WHERE id=?',(party,)).fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM party_members').fetchone()[0],0)
        lodge_appeal(self.db,ident,101,'재심','',self.now+10)
        resolve_appeal(self.db,ident,999,False,'취소',self.now+11)
        self.only(ident,'restore_party_activity')
        await self.flush(self.now+12)
        self.assertEqual([tuple(r) for r in self.db.execute('SELECT * FROM party_members ORDER BY user_id')],original)

    async def test_void_dissolution_restores_members_who_joined_during_vote(self):
        """투표 중 가입한 비투표권 회원도 실제 해산 직전 스냅샷대로 복구한다."""
        request,party=self.found_party()
        rules=self.base.base.config['parties']
        dissolve=propose_party(self.db,101,'dissolve',None,'law-dissolve',self.now+1,rules)
        decide_request(self.db,dissolve,102,True,self.now+2,rules)
        change_membership(self.db,103,'join',self.now+3,name='검사당')
        original=[tuple(r) for r in self.db.execute('SELECT * FROM party_members ORDER BY user_id')]
        finish_dissolutions(self.db,self.now+86402)
        self.now+=86403
        self.base.base.now=self.now
        ident=self.decide('party_fraud','partydissolve',{'party_activity':{'request_id':dissolve}})
        self.only(ident,'void_party_activity')
        await self.flush()
        self.assertEqual(self.db.execute('SELECT is_active FROM parties WHERE id=?',(party,)).fetchone()[0],1)
        self.assertEqual([tuple(r) for r in self.db.execute('SELECT * FROM party_members ORDER BY user_id')],original)
