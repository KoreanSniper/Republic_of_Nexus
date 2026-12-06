"""보관함의 지역 격리·자발적 소비·시민 전달을 검증한다."""

import unittest
from unittest.mock import AsyncMock

import discord

import test_shop_portal as fixture
from util.shops import change_citizen_goods
from util.goods_use import consume_goods,transfer_goods
from util.moderation import transaction
from util.economy import MAX_BALANCE
from util.shop_inventory_views import InventoryService,TransferUserView,InventoryConfirm


def tearDownModule():
    """검사용 원장과 임시 폴더를 정리한다."""
    fixture.tearDownModule()


class InventoryTests(unittest.IsolatedAsyncioTestCase):
    """개인 보유 상품만 옮기고 경제 계좌는 변경하지 않는지 확인한다."""

    async def asyncSetUp(self):
        """각 지역에 보관된 식품과 비소비 상품을 준비한다."""
        self.base=fixture.ShopPortalTests()
        await self.base.asyncSetUp()
        self.db,self.policy=self.base.db,self.base.policy
        self.service=InventoryService(self.base.portal)
        with transaction(self.db) as cursor:
            change_citizen_goods(cursor,101,'bread',1,10)
            change_citizen_goods(cursor,101,'bread',2,3)
            change_citizen_goods(cursor,101,'wood',1,5)

    async def asyncTearDown(self):
        """테스트별 원장 연결을 닫는다."""
        await self.base.asyncTearDown()

    def quantity(self,user,product='bread',region=1):
        """지역별 상품 수량을 직접 확인한다."""
        row=self.db.execute('SELECT quantity FROM citizen_inventory WHERE user_id=? AND product_id=? AND department=?',(user,product,region)).fetchone()
        return row[0] if row else 0

    async def test_transfer_conserves_goods_money_and_is_idempotent(self):
        """전달은 같은 지역 상품만 이동하고 Nex를 만들거나 차감하지 않는다."""
        before=self.base.case.total()
        result=transfer_goods(self.db,101,102,'bread',1,4,'give',1,self.policy)
        self.assertEqual(result,transfer_goods(self.db,101,102,'bread',1,4,'give',1,self.policy))
        self.assertEqual(self.quantity(101),6)
        self.assertEqual(self.quantity(102),4)
        self.assertEqual(self.quantity(101,region=2),3)
        self.assertEqual(self.base.case.total(),before)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM shop_inventory_transfers').fetchone()[0],1)

    async def test_transfer_rejects_other_region_self_and_insufficient_stock(self):
        """다른 지역·자기 전달·과다 수량이면 상품을 건드리지 않는다."""
        for target,quantity,key in [(103,1,'region'),(101,1,'self'),(102,11,'too-many')]:
            with self.assertRaises(ValueError):
                transfer_goods(self.db,101,target,'bread',1,quantity,key,1,self.policy)
        self.assertEqual(self.quantity(101),10)
        self.assertEqual(self.quantity(102),0)

    async def test_receiver_overflow_rolls_back_sender(self):
        """받는 사람 보관함 초과 시 먼저 차감한 발신 재고도 복원한다."""
        with self.db:
            self.db.execute("INSERT INTO citizen_inventory VALUES (102,'bread',1,?)",(MAX_BALANCE,))
        with self.assertRaises(ValueError):
            transfer_goods(self.db,101,102,'bread',1,1,'overflow',1,self.policy)
        self.assertEqual(self.quantity(101),10)
        self.assertEqual(self.quantity(102),MAX_BALANCE)

    async def test_catalog_consumption_region_and_no_currency_reward(self):
        """카탈로그 소비 가능 속성과 현재 위치만 적용하고 보상은 지급하지 않는다."""
        before=self.base.case.total()
        for product,region,key in [('wood',1,'not-food'),('bread',2,'remote')]:
            with self.assertRaises(ValueError):
                consume_goods(self.db,101,product,region,1,key,1,self.policy)
        result=consume_goods(self.db,101,'bread',1,2,'eat',1,self.policy)
        self.assertEqual(result,consume_goods(self.db,101,'bread',1,2,'eat',1,self.policy))
        with self.db:
            self.db.execute("UPDATE goods_catalog SET consumable=1,managed_in_db=1 WHERE id='wood'")
        consume_goods(self.db,101,'wood',1,1,'catalog-consume',1,self.policy)
        self.assertEqual(self.quantity(101),8)
        self.assertEqual(self.quantity(101,'wood'),4)
        self.assertEqual(self.base.case.total(),before)

    async def test_private_region_ui_and_native_user_select(self):
        """지역 조회는 상품을 이동하지 않고 전달 대상은 User Select로 고른다."""
        interaction=self.base.interaction()
        await self.service.listing(interaction,2)
        kwargs=interaction.response.send_message.call_args.kwargs
        self.assertTrue(kwargs['ephemeral'])
        self.assertTrue(kwargs['view'].buttons['use'].disabled)
        self.assertEqual(self.quantity(101,region=2),3)
        view=TransferUserView(self.service,101,1,'bread')
        self.assertIsInstance(view.children[0],discord.ui.UserSelect)
        self.assertLess(len(kwargs['embed']),6000)

    async def test_final_citizen_check_and_duplicate_delivery(self):
        """최종 시민권 검사 실패 시 보존하며 성공한 버튼 연타는 한 번만 전달한다."""
        interaction=self.base.interaction()
        view=InventoryConfirm(self.service,101,1,'bread',2,'transfer',102)
        self.base.cog.citizen=AsyncMock(side_effect=ValueError('시민권 상실'))
        with self.assertRaises(ValueError):
            await view.confirm(interaction)
        self.assertEqual(self.quantity(101),10)
        self.base.cog.citizen=AsyncMock()
        for unused in range(2):
            await view.confirm(interaction)
        self.assertEqual(self.quantity(101),8)
        self.assertEqual(self.quantity(102),2)
