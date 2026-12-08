"""실제 Discord 없이 사건 열람 범위·승인 전 무집행·영구 버튼을 검사한다."""

import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock,AsyncMock,patch

import discord
import test_election_law as fixture
from util.election_law import report_violation
from util.election_rerun_views import RerunFeeChoice


def tearDownModule():
    """실제 운영 데이터와 무관한 임시 폴더만 정리한다."""
    fixture.tearDownModule()


class FakeResponse:
    """초기 응답을 두 번 보내면 실제 API처럼 오류를 발생시킨다."""

    def __init__(self):
        """응답 전 상태와 전송 모달을 초기화한다."""
        self.done=False
        self.modal=None

    def is_done(self):
        """초기 응답 완료 여부를 반환한다."""
        return self.done

    async def defer(self,**kwargs):
        """이미 응답한 상호작용을 다시 응답하지 못하게 한다."""
        if self.done:
            raise RuntimeError('중복 초기 응답')
        self.done=True

    async def send_modal(self,modal):
        """모달 전송 한 번만 초기 응답으로 인정한다."""
        await self.defer()
        self.modal=modal

    async def send_message(self,**kwargs):
        """한 번의 초기 메시지 응답과 그 구성만 저장한다."""
        await self.defer()
        self.message=kwargs


class LawCallbackTests(unittest.IsolatedAsyncioTestCase):
    """소유자·당사자·타인의 실제 권한 경계를 가짜 서버에서 검사한다."""

    async def asyncSetUp(self):
        """기존 메모리 원장과 실제 Member 형식의 가짜 사용자들을 준비한다."""
        from cogs.election_law import ElectionLaw
        self.base=fixture.ElectionLawTests()
        self.base.setUp()
        self.db,self.now=self.base.db,self.base.now
        self.guild=SimpleNamespace(id=99,owner_id=999,me=SimpleNamespace(top_role=100),get_member=lambda user:self.members.get(user),get_role=lambda ident:None)
        self.members={}
        for user in (101,102,103,104,999):
            member=MagicMock(spec=discord.Member)
            member.id,member.bot,member.roles,member.guild=user,False,[],self.guild
            self.members[user]=member
        self.economy=SimpleNamespace(lock=asyncio.Lock(),require_guild=self.require,send_pages=AsyncMock(),cog_app_command_error=AsyncMock())
        self.runtime=SimpleNamespace(require_owner=self.require_owner)
        self.bot=SimpleNamespace(target_guild=self.guild,public_config={},add_view=MagicMock(),is_ready=lambda:False,
            get_cog=lambda name:{'Economy':self.economy,'ElectionRuntime':self.runtime}.get(name))
        with patch('cogs.election_law.db',self.db):
            self.cog=ElectionLaw(self.bot)
        self.cog.flush_effects=AsyncMock()
        with patch.object(self.cog.worker,'start'):
            await self.cog.cog_load()
        self.case=self.base.report()

    async def asyncTearDown(self):
        """가짜 View와 독립 원장만 정리한다."""
        self.cog.cog_unload()
        self.base.tearDown()

    def require(self,interaction):
        """다른 서버와 봇 사용자를 거부한다."""
        if interaction.guild_id!=99 or interaction.user.bot:
            raise ValueError('지정 서버 전용')

    def require_owner(self,interaction):
        """해당 서버 소유자만 최종 처분과 재심을 승인한다."""
        self.require(interaction)
        if interaction.user.id!=999:
            raise ValueError('소유자 전용')

    def interaction(self,user=999,responded=False):
        """실제 API를 보내지 않고 응답 상태·Embed를 수집한다."""
        response=FakeResponse()
        response.done=responded
        return SimpleNamespace(id=12345,user=self.members[user],guild_id=99,guild=self.guild,channel_id=88,
            response=response,followup=SimpleNamespace(send=AsyncMock()),data={})

    async def test_subject_and_reporter_can_view_but_other_citizen_cannot(self):
        """본인 당사자만 비공개 사건에 접근한다."""
        self.cog.read_case(self.interaction(101),self.case)
        self.cog.read_case(self.interaction(103),self.case)
        with self.assertRaises(ValueError):
            self.cog.read_case(self.interaction(102),self.case)

    async def test_foreign_server_cannot_read(self):
        """같은 ID를 아는 외부 서버 사용자에게 사건을 노출하지 않는다."""
        interaction=self.interaction(999)
        interaction.guild_id=100
        with self.assertRaises(ValueError):
            self.cog.read_case(interaction,self.case)

    async def test_case_screen_acknowledges_once_and_is_private(self):
        """초기 응답·후속 전송을 중복하지 않고 개인 Embed로 표시한다."""
        interaction=self.interaction(101)
        await self.cog.show_case(interaction,self.case)
        self.assertTrue(interaction.response.done)
        self.assertTrue(interaction.followup.send.call_args.kwargs['ephemeral'])
        self.assertTrue(interaction.followup.send.call_args.kwargs['view'].is_persistent())

    async def test_already_deferred_case_screen_does_not_defer_twice(self):
        """모달 제출 뒤 이미 지연 응답한 경우 그대로 후속 안내한다."""
        interaction=self.interaction(101,True)
        await self.cog.show_case(interaction,self.case)
        interaction.followup.send.assert_awaited_once()

    async def test_verdict_preview_does_not_change_money(self):
        """심사 초안은 구체적인 처분만 표시하며 최종 승인 전 금융을 변경하지 않는다."""
        interaction=self.interaction(999,True)
        await self.cog.prepare_verdict(interaction,self.case,True,'확인 사실','https://example.test/review',{'law_code':'unsolicited_dm'})
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM financial_fines').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM election_law_verdict_drafts').fetchone()[0],1)
        view=interaction.followup.send.call_args.kwargs['view']
        self.assertTrue(view.is_persistent())
        self.assertIn('500',interaction.followup.send.call_args.kwargs['embed'].description)

    async def test_final_owner_confirmation_is_idempotent(self):
        """소유자의 같은 승인 버튼 연타가 벌금을 복제하지 않는다."""
        await self.cog.prepare_verdict(self.interaction(999,True),self.case,True,'확인 사실','https://example.test/review',{'law_code':'unsolicited_dm'})
        ident=self.db.execute('SELECT id FROM election_law_verdict_drafts').fetchone()[0]
        await self.cog.confirm_verdict(self.interaction(),ident)
        await self.cog.confirm_verdict(self.interaction(),ident)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM financial_fines').fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type='election_report_reward'").fetchone()[0],1)

    async def test_non_owner_cannot_prepare_or_confirm(self):
        """일반 시민은 심사 초안이나 승인 ID를 알아도 집행하지 못한다."""
        with self.assertRaises(ValueError):
            await self.cog.prepare_verdict(self.interaction(101,True),self.case,True,'확인 사실','https://example.test/review',{'law_code':'unsolicited_dm'})
        with self.assertRaises(ValueError):
            await self.cog.confirm_verdict(self.interaction(101),1)

    async def test_defendant_details_do_not_expose_reporter_evidence(self):
        """대상에게 심사 사유를 안내하되 신고자의 원본 사적 자료를 별도 노출하지 않는다."""
        await self.cog.show_details(self.interaction(101),self.case)
        text=' '.join(self.economy.send_pages.call_args.args[2])
        self.assertNotIn('example.test/evidence',text)

    async def test_reporter_sees_own_evidence(self):
        """신고자 본인은 본인이 제출한 자료를 확인할 수 있다."""
        await self.cog.show_details(self.interaction(103),self.case)
        text=' '.join(self.economy.send_pages.call_args.args[2])
        self.assertIn('example.test/evidence',text)

    async def test_private_list_excludes_other_cases(self):
        """개인 목록은 다른 시민끼리의 사건을 섞지 않는다."""
        report_violation(self.db,self.base.election['id'],104,102,'unsolicited_dm','다른 사건','https://example.test/other',88,self.now)
        interaction=self.interaction(101,True)
        await self.cog.list_cases(interaction,0)
        view=interaction.followup.send.call_args.kwargs['view']
        select=next(child for child in view.children if isinstance(child,discord.ui.Select))
        self.assertEqual(len(select.options),1)

    async def test_bad_financial_option_is_rejected_before_preview(self):
        """부정확한 환수액은 승인 초안에 저장하기 전 거부한다."""
        with self.assertRaises(ValueError):
            await self.cog.prepare_verdict(self.interaction(999,True),self.case,True,'확인 사실','https://example.test/review',{'law_code':'unsolicited_dm','recovery_nex':'100'})
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM election_law_verdict_drafts').fetchone()[0],0)

    async def test_rerun_picker_is_owner_only_and_has_current_contests(self):
        """소유자만 같은 주기의 정확한 선거를 선택한다."""
        cycle=self.base.election['cycle_key']
        interaction=self.interaction()
        await self.cog.open_rerun_picker(interaction,cycle)
        view=interaction.response.message['view']
        self.assertEqual(len(view.children[0].options),12)
        with self.assertRaises(ValueError):
            await self.cog.open_rerun_picker(self.interaction(101),cycle)

    async def test_rerun_control_is_persistent_and_preserves_source(self):
        """원선거 관리 화면은 영구 버튼이며 표시만으로 원본을 무효 처리하지 않는다."""
        interaction=self.interaction()
        await self.cog.show_rerun(interaction,self.base.election['id'])
        self.assertTrue(interaction.followup.send.call_args.kwargs['view'].is_persistent())
        self.assertNotEqual(self.db.execute('SELECT status FROM elections WHERE id=?',(self.base.election['id'],)).fetchone()[0],'void')

    async def test_schedule_requires_explicit_void_before_fee_choice(self):
        """정상 선거에서 재선거 일정 버튼만 눌러 기존 선거를 대체하지 못한다."""
        view=self.cog.rerun_view(self.base.election['id'])
        with self.assertRaises(ValueError):
            await view.schedule(self.interaction())

    async def test_rerun_fee_choice_is_explicit_and_not_implicit_default(self):
        """등록비 처리를 실제 선택해야만 고정된 정산 방식의 모달이 열린다."""
        view=RerunFeeChoice(self.cog,self.base.election['id'])
        interaction=self.interaction()
        interaction.data={'values':['refund']}
        await view.choose(interaction)
        self.assertTrue(interaction.response.modal.refund)
        other=self.interaction()
        other.data={'values':['preserve']}
        await view.choose(other)
        self.assertFalse(other.response.modal.refund)

    async def test_citizen_cannot_open_rerun_invalidation(self):
        """당사자가 사건을 볼 수 있어도 선거 무효 권한을 얻지 않는다."""
        view=self.cog.rerun_view(self.base.election['id'])
        with self.assertRaises(ValueError):
            await view.invalidate(self.interaction(101))

    async def test_repair_accepts_only_reference_not_penalty_change(self):
        """대기 메시지 자료를 보완해도 금액·기간·대상을 변조하지 못한다."""
        ident=self.base.report('campaign_spam','repair')
        self.base.decide(ident)
        row=self.db.execute("SELECT * FROM election_law_effects WHERE report_id=? AND kind='delete_messages'",(ident,)).fetchone()
        link='https://discord.com/channels/99/1/2'
        await self.cog.repair_effect(self.interaction(999,True),ident,row['id'],{'links':[link]},'실제 홍보 메시지 확인')
        payload=json.loads(self.db.execute('SELECT payload FROM election_law_effects WHERE id=?',(row['id'],)).fetchone()[0])
        self.assertEqual(payload['links'],[link])
        with self.assertRaises(ValueError):
            await self.cog.repair_effect(self.interaction(999,True),ident,row['id'],{'until':self.now+99999},'기간 변경 시도')

    async def test_repair_rejects_foreign_guild_message(self):
        """다른 서버의 자료를 삭제 대상 보완으로 넣을 수 없다."""
        ident=self.base.report('campaign_spam','foreignrepair')
        self.base.decide(ident)
        row=self.db.execute("SELECT id FROM election_law_effects WHERE report_id=? AND kind='delete_messages'",(ident,)).fetchone()
        with self.assertRaises(ValueError):
            await self.cog.repair_effect(self.interaction(999,True),ident,row['id'],{'links':['https://discord.com/channels/100/1/2']},'다른 서버 참조')
