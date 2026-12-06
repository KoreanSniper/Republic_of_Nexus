"""임시 원장에서 상점의 생애주기와 실제 개인 화면 콜백을 연결해 검사한다."""

import time
import unittest

import test_shop_operations as fixture
from util.shop_portal import FoundShopConfirm
from util.shop_product_views import ProductService,ProductConfirm
from util.shop_sales_views import SalesService,PurchaseSalesView
from util.shop_inventory_views import InventoryService,InventoryConfirm
from util.shop_operation_views import OperationService,OwnerOperationConfirm
from util.shop_statistics import shop_statistics
from util.shops import offer_shop,resolve_shop,close_shop


def tearDownModule():
    """운영 자료와 무관한 검사용 연결과 폴더만 정리한다."""
    fixture.tearDownModule()


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    """각 화면의 확정 결과가 다음 단계의 실제 원장에 반영되는지 확인한다."""

    async def test_lifecycle_from_confirmation_to_closure(self):
        """신설·입고·구매·전달·소비·이전·양도·폐점을 이어 실행한다."""
        base=fixture.OperationTests()
        await base.asyncSetUp()
        try:
            db,portal,config=base.db,base.portal,base.policy
            total=base.total()
            found=FoundShopConfirm(portal,101,'흐름 검사 상점','시민 직접 운영',1,500)
            await found.confirm(base.interaction(101))
            shop=db.execute("SELECT id FROM shops WHERE name='흐름 검사 상점'").fetchone()[0]
            product=ProductConfirm(ProductService(portal),101,shop,'register',dict(catalog='bread',name='갓 구운 빵',description='검사 상품',price=10,quantity=5,emoji='🍞',mode='paid',unit=2))
            await product.confirm(base.interaction(101))
            ident=db.execute('SELECT id FROM products WHERE shop_id=?',(shop,)).fetchone()[0]
            sales=SalesService(portal)
            await sales.visit(base.interaction(102),shop)
            _,quote=sales.quote(102,shop,ident,3)
            purchase=PurchaseSalesView(sales,102,quote)
            await purchase.confirm(base.interaction(102))
            await purchase.confirm(base.interaction(102))
            goods=InventoryService(portal)
            gift=InventoryConfirm(goods,102,1,'bread',1,'transfer',101)
            await gift.confirm(base.interaction(102))
            await InventoryConfirm(goods,101,1,'bread',1,'consume').confirm(base.interaction(101))
            operation=OwnerOperationConfirm(OperationService(portal),101,shop,'relocate',dict(region=2,fee=100))
            await operation.confirm(base.interaction(101))
            stamp=int(time.time())
            offer=offer_shop(db,shop,101,103,'workflow-transfer',stamp,config)
            resolve_shop(db,offer['offer_id'],103,True,stamp+1,config)
            self.assertEqual(db.execute('SELECT owner_id FROM shops WHERE id=?',(shop,)).fetchone()[0],103)
            stats=shop_statistics(db,shop,stamp+2,'all')
            self.assertEqual((stats['gross'],stats['net'],stats['supply_cost'],stats['other_cost']),(30,29,10,600))
            close_shop(db,shop,103,stamp+3,config)
            self.assertEqual(db.execute("SELECT quantity FROM citizen_inventory WHERE user_id=103 AND department=2 AND product_id='bread'").fetchone()[0],2)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM purchases WHERE shop_id=?',(shop,)).fetchone()[0],1)
            self.assertEqual(db.execute('SELECT status FROM shops WHERE id=?',(shop,)).fetchone()[0],'closed')
            self.assertEqual(base.total(),total)
        finally:
            await base.asyncTearDown()
