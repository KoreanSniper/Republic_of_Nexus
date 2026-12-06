"""새 검색·방문·결제 흐름의 조건 변경과 동시 거래를 검증한다."""

import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

import test_shop_products as fixture
from util.shops import found_shop,buy_shop
from util.shop_sales_views import SalesService,PurchaseSalesView


def tearDownModule():
    """검사용 기본 원장과 임시 폴더를 정리한다."""
    fixture.tearDownModule()


class SalesTests(unittest.IsolatedAsyncioTestCase):
    """개인 화면과 기존 결제 원장의 실제 동작을 함께 검사한다."""

    async def asyncSetUp(self):
        """판매 상품 하나와 서로 다른 시민 계좌를 준비한다."""
        self.base=fixture.ProductTests()
        await self.base.asyncSetUp()
        self.db,self.policy,self.shop=self.base.db,self.base.policy,self.base.shop
        self.portal=self.base.base.portal
        self.product=self.base.register()['product_id']
        self.service=SalesService(self.portal)

    async def asyncTearDown(self):
        """각 테스트 원장을 닫는다."""
        await self.base.asyncTearDown()

    def interaction(self,user=102):
        """구매자 또는 점주의 가짜 개인 상호작용을 만든다."""
        return self.base.base.interaction(user)

    async def test_filters_product_query_sort_and_same_message(self):
        """상품 이름 검색·지역·영업 상태·정렬을 동일 메시지에 적용한다."""
        other=found_shop(self.db,103,'아르덴 식품',None,'other',1,self.policy)['shop_id']
        with self.db:
            self.db.execute("UPDATE shops SET business_state='resting' WHERE id=?",(other,))
        interaction=self.interaction()
        await self.portal.search(interaction,'식빵',edit=True,region=0)
        kwargs=interaction.response.edit_message.call_args.kwargs
        self.assertIn('검사 상점',kwargs['embed'].description)
        self.assertEqual(len(kwargs['view'].children),8)
        await self.portal.search(interaction,region=2,state='resting',order='recent')
        self.assertIn('아르덴 식품',interaction.response.send_message.call_args.kwargs['embed'].description)
        await self.portal.search(interaction,region=2,state='open',order='sales')
        self.assertIn('검색 결과 0개',interaction.response.send_message.call_args.kwargs['embed'].description)

    async def test_visit_displays_goods_and_quote_balances(self):
        """방문 화면에 상품이 바로 보이며 구매 견적은 추가세 없이 계산한다."""
        interaction=self.interaction()
        await self.service.visit(interaction,self.shop)
        kwargs=interaction.response.send_message.call_args.kwargs
        self.assertTrue(kwargs['ephemeral'])
        self.assertTrue(any('식빵' in field.name for field in kwargs['embed'].fields))
        embed,snapshot=self.service.quote(102,self.shop,self.product,4)
        fields={f.name:f.value for f in embed.fields}
        self.assertEqual(fields['거래세 · 판매자 부담'],'2 Nex')
        self.assertEqual(fields['최종 결제 금액'],'**40 Nex**')
        self.assertEqual(fields['구매 후 잔액'],'9,960 Nex')

    async def test_confirm_once_and_cancel_without_charge(self):
        """확정 연타는 한 번만 결제하고 취소는 어떤 자산도 옮기지 않는다."""
        interaction=self.interaction()
        embed,snapshot=self.service.quote(102,self.shop,self.product,2)
        before=self.base.base.case.total()
        view=PurchaseSalesView(self.service,102,snapshot)
        for unused in range(2):
            await view.confirm(interaction)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0],1)
        self.assertEqual(self.base.base.case.total(),before)
        view=PurchaseSalesView(self.service,102,snapshot)
        interaction.data={'custom_id':'cancel'}
        await view.action(interaction)
        with self.assertRaises(ValueError):
            await view.confirm(interaction)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0],1)

    async def test_changed_price_requires_new_confirmation(self):
        """확인 뒤 변경된 가격은 바로 청구하지 않고 새 견적을 표시한다."""
        interaction=self.interaction()
        embed,snapshot=self.service.quote(102,self.shop,self.product,1)
        with self.db:
            self.db.execute('UPDATE products SET price=20,version=version+1 WHERE id=?',(self.product,))
        view=PurchaseSalesView(self.service,102,snapshot)
        await view.confirm(interaction)
        kwargs=interaction.followup.send.call_args.kwargs
        self.assertIn('결제하지 않았습니다',kwargs['embed'].title)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0],0)
        await kwargs['view'].confirm(interaction)
        self.assertEqual(self.db.execute('SELECT total_price FROM purchases').fetchone()[0],20)

    async def test_region_status_and_owner_change_cancel_settlement(self):
        """이전·영업 종료·양도는 원래 확인 화면으로 결제되지 않는다."""
        embed,snapshot=self.service.quote(102,self.shop,self.product,1)
        with self.db:
            self.db.execute('UPDATE shops SET department=2 WHERE id=?',(self.shop,))
        with self.assertRaises(ValueError):
            buy_shop(self.db,self.shop,102,self.product,1,10,'moved',1,self.policy,snapshot['owner'],snapshot['department'],snapshot['version'],snapshot['tax_bps'])
        with self.db:
            self.db.execute("UPDATE shops SET department=1,business_state='resting' WHERE id=?",(self.shop,))
        with self.assertRaises(ValueError):
            self.service.quote(102,self.shop,self.product,1)
        with self.db:
            self.db.execute("UPDATE shops SET business_state='open',owner_id=103 WHERE id=?",(self.shop,))
        with self.assertRaises(ValueError):
            buy_shop(self.db,self.shop,102,self.product,1,10,'owner',1,self.policy,snapshot['owner'],snapshot['department'],snapshot['version'],snapshot['tax_bps'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0],0)

    async def test_database_failure_rolls_back_all_balances_and_goods(self):
        """구매 기록 저장 오류가 발생해도 대금·세금·상품은 전부 롤백한다."""
        with self.db:
            self.db.execute("CREATE TRIGGER fail_purchase BEFORE INSERT ON purchases BEGIN SELECT RAISE(ABORT,'검사용 실패'); END")
        balances=[tuple(row) for row in self.db.execute('SELECT user_id,balance FROM citizens ORDER BY user_id')]
        treasury=self.db.execute('SELECT balance FROM treasury').fetchone()[0]
        with self.assertRaises(sqlite3.IntegrityError):
            buy_shop(self.db,self.shop,102,self.product,2,10,'db-failure',1,self.policy)
        self.assertEqual([tuple(row) for row in self.db.execute('SELECT user_id,balance FROM citizens ORDER BY user_id')],balances)
        self.assertEqual(self.db.execute('SELECT balance FROM treasury').fetchone()[0],treasury)
        self.assertEqual(self.db.execute('SELECT quantity FROM products WHERE id=?',(self.product,)).fetchone()[0],5)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM citizen_inventory WHERE user_id=102').fetchone()[0],0)

    async def test_two_connections_cannot_buy_the_same_last_item(self):
        """서로 다른 연결의 동시 구매도 마지막 상품 하나만 인도한다."""
        with self.db:
            self.db.execute('UPDATE products SET quantity=1 WHERE id=?',(self.product,))
            self.db.execute('UPDATE citizens SET department=1 WHERE user_id=103')
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'parallel.sqlite3'
            with closing(sqlite3.connect(path)) as target:
                self.db.backup(target)
            def purchase(user):
                """작업자마다 독립된 SQLite 연결과 고유 요청을 사용한다."""
                with closing(sqlite3.connect(path)) as connection:
                    connection.row_factory=sqlite3.Row
                    connection.execute('PRAGMA foreign_keys=ON')
                    try:
                        buy_shop(connection,self.shop,user,self.product,1,10,f'parallel:{user}',1,self.policy)
                        return True
                    except ValueError:
                        return False
            results=await asyncio.gather(asyncio.to_thread(purchase,102),asyncio.to_thread(purchase,103))
            self.assertEqual(sum(results),1)
            with closing(sqlite3.connect(path)) as checked:
                self.assertEqual(checked.execute('SELECT COUNT(*) FROM purchases').fetchone()[0],1)
                self.assertEqual(checked.execute('SELECT quantity FROM products WHERE id=?',(self.product,)).fetchone()[0],0)
