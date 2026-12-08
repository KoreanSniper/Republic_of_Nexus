"""국고 폐지 뒤 징수 소각·환급 발행과 이전 원장 보존을 검증한다."""

import json
import unittest

import test_basics as fixture
from util.public_finance import retire_treasury,treasury_retired
from util.economy import move_money,policy
from util.moderation import transaction
from util.fines import levy_fine,reduce_fines


def tearDownModule():
    """테스트 템플릿 연결과 임시 폴더만 정리한다."""
    fixture.tearDownModule()


class PublicFinanceTests(unittest.TestCase):
    """시민 잔액·국고 보관액·새 거래 출처를 함께 확인한다."""

    def setUp(self):
        """기존 경제 검사 원장에만 국고 폐지 정책을 적용한다."""
        self.case=fixture.Basics()
        self.case.setUp()
        self.db=self.case.db
        self.case.fund(1000)
        with self.db:
            self.db.execute('UPDATE treasury SET balance=777 WHERE id=1')
        retire_treasury(self.db,self.case.stamp)

    def tearDown(self):
        """테스트 계좌 연결을 닫는다."""
        self.case.tearDown()

    def test_archive_and_idempotent_retirement(self):
        """국고 보관액은 유지하고 같은 원장을 다시 시작해도 보관 시점을 바꾸지 않는다."""
        first=self.db.execute("SELECT value FROM settings WHERE key='finance.treasury_archive'").fetchone()[0]
        retire_treasury(self.db,self.case.stamp+10)
        self.assertEqual(first,self.db.execute("SELECT value FROM settings WHERE key='finance.treasury_archive'").fetchone()[0])
        self.assertEqual(json.loads(first)['balance'],777)
        self.assertTrue(treasury_retired(self.db.cursor()))
        self.assertEqual(policy(self.db.cursor())['funding'],'mint')

    def test_income_burn_and_expense_mint_preserve_archived_balance(self):
        """기존 공공 목적지 호출은 소각, 출처 호출은 신규 발행으로 장부에 남는다."""
        with transaction(self.db) as cursor:
            move_money(cursor,'user:101','treasury',100,'tax','public-burn',self.case.stamp)
            move_money(cursor,'treasury','user:101',200,'refund','public-mint',self.case.stamp)
        self.assertEqual(self.case.balance(),1100)
        self.assertEqual(self.db.execute('SELECT balance FROM treasury').fetchone()[0],777)
        rows=self.db.execute("SELECT source_account,destination_account FROM transactions WHERE request_key LIKE 'public-%' ORDER BY id").fetchall()
        self.assertEqual([tuple(row) for row in rows],[('user:101','sink'),('mint','user:101')])

    def test_fine_refund_does_not_require_treasury_funds(self):
        """이미 소각된 벌금은 국고가 비어 있어도 신규 발행으로 정확히 한 번 환불한다."""
        with self.db:
            self.db.execute('UPDATE treasury SET balance=0')
        levy_fine(self.db,self.case.interaction,self.case.target,100,'검사',self.case.stamp,99)
        self.case.interaction.id=1003
        result,_=reduce_fines(self.db,self.case.interaction,self.case.target,None,self.case.stamp,99)
        reduce_fines(self.db,self.case.interaction,self.case.target,None,self.case.stamp,99)
        self.assertEqual(result['refunded'],100)
        self.assertEqual(self.case.balance(),1000)
        self.assertEqual(self.db.execute('SELECT balance FROM treasury').fetchone()[0],0)



class PublicRolePurchaseTests(unittest.IsolatedAsyncioTestCase):
    """역할 상품 확인 콜백도 새 소각·환급 정책으로 동작하는지 검사한다."""

    async def test_purchase_and_failed_delivery_refund(self):
        """역할 지급 실패 시 소각된 대금을 신규 발행으로 한 번만 반환한다."""
        import test_state_shop_purchase as shops
        import discord
        from types import SimpleNamespace
        case=shops.RolePurchaseTests()
        await case.asyncSetUp()
        try:
            retire_treasury(case.db,case.now)
            row=case.quote()
            case.member.add_roles.side_effect=discord.Forbidden(SimpleNamespace(status=403,reason='Forbidden'),'test')
            await case.service.confirm(case.interaction(),row['id'])
            await case.service.confirm(case.interaction(),row['id'])
            self.assertEqual(case.money(),(1000,0))
            rows=case.db.execute("SELECT source_account,destination_account FROM transactions WHERE transaction_type IN ('state_role_purchase','state_role_refund') ORDER BY id").fetchall()
            self.assertEqual([tuple(row) for row in rows],[('user:101','sink'),('mint','user:101')])
        finally:
            await case.asyncTearDown()
