"""상품 등록·유료 입고·보유 입고와 이력 보존을 검사한다."""

import unittest
from unittest.mock import AsyncMock

import test_shop_portal as fixture
from util.shop_products import register_product,restock_product,edit_product,delete_product,product_item
from util.shops import change_citizen_goods,buy_shop
from util.moderation import transaction
from util.shop_product_views import ProductService,RegisterProductModal,ProductConfirm


def tearDownModule():
    """각 실행에서 원장 템플릿과 임시 폴더를 정리한다."""
    fixture.tearDownModule()


class ProductTests(unittest.IsolatedAsyncioTestCase):
    """실제 국가 계좌를 건드리지 않고 상품 수량·대금의 변화를 검증한다."""

    async def asyncSetUp(self):
        """기반 검사의 가짜 시민·원장과 상품 처리기를 준비한다."""
        self.base=fixture.ShopPortalTests()
        await self.base.asyncSetUp()
        self.db,self.policy=self.base.db,self.base.policy
        self.shop=self.base.case.shop()
        self.stamp=1700000000
        self.service=ProductService(self.base.portal)
        with self.db:
            self.db.execute("UPDATE goods_catalog SET supply_price=2,managed_in_db=1 WHERE id='bread'")

    async def asyncTearDown(self):
        """메모리 원장을 닫는다."""
        await self.base.asyncTearDown()

    def register(self,key='register',quantity=5,mode='paid',name='식빵'):
        """확정 단가로 상품을 등록하는 공통 검사 입력이다."""
        return register_product(self.db,101,self.shop,'bread',name,'신선한 빵',10,quantity,'🍞',mode,key,self.stamp,self.policy,2)

    async def test_paid_register_replay_and_currency_conservation(self):
        """입고비는 점주→국고로 이동하고 반복 등록은 추가 지급하지 않는다."""
        total=self.base.case.total()
        result=self.register()
        self.assertEqual(result,self.register())
        self.assertEqual(result['cost'],10)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],9490)
        self.assertEqual(self.db.execute('SELECT quantity FROM products').fetchone()[0],5)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM shop_stock_movements').fetchone()[0],1)
        self.assertEqual(self.base.case.total(),total)

    async def test_paid_cost_stale_and_funds_rollback(self):
        """단가 변경·잔액 부족·미설정 단가이면 상품 등록도 함께 롤백한다."""
        with self.db:
            self.db.execute("UPDATE goods_catalog SET supply_price=3 WHERE id='bread'")
        with self.assertRaises(ValueError):
            self.register('stale')
        with self.db:
            self.db.execute("UPDATE goods_catalog SET supply_price=2 WHERE id='bread'")
            self.db.execute('UPDATE citizens SET balance=0 WHERE user_id=101')
        before=self.base.case.total()
        with self.assertRaises(ValueError):
            self.register('funds')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM products').fetchone()[0],0)
        self.assertEqual(self.base.case.total(),before)
        with self.db:
            self.db.execute("UPDATE goods_catalog SET supply_price=NULL WHERE id='bread'")
        with self.assertRaises(ValueError):
            self.register('unset')

    async def test_inventory_supply_withdraw_discard_and_replay(self):
        """개인 상품을 입고·회수·폐기하며 무료 상품을 추가하지 않는다."""
        ident=self.register(quantity=0,mode='inventory')['product_id']
        with transaction(self.db) as cursor:
            change_citizen_goods(cursor,101,'bread',1,10)
        result=restock_product(self.db,101,self.shop,ident,6,'inventory','stock',self.stamp,self.policy)
        self.assertEqual(result,restock_product(self.db,101,self.shop,ident,6,'inventory','stock',self.stamp,self.policy))
        restock_product(self.db,101,self.shop,ident,2,'withdraw','withdraw',self.stamp,self.policy)
        restock_product(self.db,101,self.shop,ident,1,'discard','discard',self.stamp,self.policy)
        self.assertEqual(product_item(self.db.cursor(),self.shop,ident)['quantity'],3)
        self.assertEqual(self.db.execute('SELECT quantity FROM citizen_inventory WHERE user_id=101').fetchone()[0],6)
        with self.assertRaises(ValueError):
            restock_product(self.db,101,self.shop,ident,10,'inventory','excess',self.stamp,self.policy)
        with self.assertRaises(ValueError):
            restock_product(self.db,101,self.shop,ident,1,'free','free',self.stamp,self.policy)

    async def test_edit_delete_keep_purchased_goods_and_history(self):
        """상품명 수정·삭제 후에도 판매 당시 이름과 구매자 상품을 보존한다."""
        ident=self.register()['product_id']
        buy_shop(self.db,self.shop,102,ident,1,10,'purchase',self.stamp,self.policy)
        product=product_item(self.db.cursor(),self.shop,ident)
        edit_product(self.db,101,self.shop,ident,{'name':'새 이름'},'rename',self.stamp,self.policy,product['version'])
        with self.assertRaises(ValueError):
            edit_product(self.db,101,self.shop,ident,{'price':20},'stale-edit',self.stamp,self.policy,product['version'])
        delete_product(self.db,101,self.shop,ident,'delete',self.stamp,self.policy)
        delete_product(self.db,101,self.shop,ident,'delete',self.stamp,self.policy)
        row=self.db.execute('SELECT * FROM products WHERE id=?',(ident,)).fetchone()
        self.assertEqual(row['quantity'],0)
        self.assertIsNotNone(row['deleted_at'])
        self.assertEqual(self.db.execute('SELECT product_name FROM purchases').fetchone()[0],'식빵')
        self.assertEqual(self.db.execute('SELECT quantity FROM citizen_inventory WHERE user_id=102').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT quantity FROM citizen_inventory WHERE user_id=101').fetchone()[0],4)

    async def test_limits_and_owner_rechecked(self):
        """상품 종류·재고 한도와 타인의 조작을 저장 시점에 차단한다."""
        self.policy['shop_policy']['maximum_stock']=3
        with self.assertRaises(ValueError):
            self.register(quantity=4)
        self.policy['shop_policy']['maximum_products']=1
        ident=self.register(quantity=0)['product_id']
        with self.assertRaises(ValueError):
            self.register('second',0,name='두 번째 상품')
        with self.assertRaises(ValueError):
            restock_product(self.db,102,self.shop,ident,1,'paid','other',self.stamp,self.policy,2)
        with self.assertRaises(ValueError):
            edit_product(self.db,102,self.shop,ident,{'price':1},'edit-other',self.stamp,self.policy)

    async def test_database_catalog_override_survives_config_sync(self):
        """관리자 카탈로그 단가는 재시작 초기 설정으로 덮어쓰지 않는다."""
        from util.shop_schema import migrate_shops
        with transaction(self.db) as cursor:
            migrate_shops(cursor)
        self.assertEqual(self.db.execute("SELECT supply_price FROM goods_catalog WHERE id='bread'").fetchone()[0],2)

    async def test_name_selection_ui_and_duplicate_confirmation(self):
        """상품 등록 입력에는 ID가 없고 최종 버튼은 한 번만 입고한다."""
        interaction=self.base.interaction()
        await self.service.catalog(interaction,self.shop)
        self.assertTrue(interaction.response.send_message.call_args.kwargs['ephemeral'])
        modal=RegisterProductModal(self.service,self.shop,'bread','paid')
        self.assertEqual(len(modal.children),5)
        self.assertFalse(any('ID' in item.label for item in modal.children))
        payload=dict(catalog='bread',mode='paid',unit=2,name='식빵',description='',price=10,quantity=5,emoji='🍞')
        view=ProductConfirm(self.service,101,self.shop,'register',payload)
        for unused in range(2):
            await view.confirm(interaction)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM products').fetchone()[0],1)
        self.assertLess(len(interaction.followup.send.call_args.kwargs['embed']),6000)
