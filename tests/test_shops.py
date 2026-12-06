"""기업 코드 없이 상점과 기존 자산 보존을 임시 원장으로 검증한다."""

import asyncio
import json
import os
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch

import test_basics as fixture
from util.economy import open_account
from util.moderation import transaction
from util.shops import found_shop,stock_shop,buy_shop,close_shop,offer_shop,resolve_shop,update_shop,change_citizen_goods
from util.shop_schema import migrate_shops


def tearDownModule():
    """실제 DB 대신 사용한 임시 연결과 폴더를 정리한다."""
    if os.getcwd()==fixture.SANDBOX.name:
        fixture.tearDownModule()


class ShopTests(unittest.IsolatedAsyncioTestCase):
    """개인 상점과 기존 운영 계좌 상점의 독립 동작을 확인한다."""

    async def asyncSetUp(self):
        """시민 셋과 독립된 상점 정책을 준비한다."""
        self.db=sqlite3.connect(':memory:')
        self.db.row_factory=sqlite3.Row
        self.db.executescript(fixture.SCHEMA)
        self.db.execute('PRAGMA foreign_keys=ON')
        self.stamp=1700000000
        self.policy=json.loads((fixture.PROJECT/'config/shops.json').read_text(encoding='utf-8'))
        for user,region in ((101,1),(102,1),(103,2)):
            open_account(self.db,user,region,f'open:{user}',self.stamp)
            with self.db: self.db.execute('UPDATE citizens SET balance=10000 WHERE user_id=?',(user,))

    async def asyncTearDown(self):
        """각 검사 메모리 원장을 닫는다."""
        self.db.close()

    def total(self):
        """시민·국고·기존 운영 계좌 잔액의 합을 계산한다."""
        return sum(self.db.execute('SELECT COALESCE(SUM(balance),0) FROM '+table).fetchone()[0] for table in ('citizens','treasury','companies'))

    def shop(self, name='검사 상점', owner=101):
        """시민의 개인 계좌로 상점을 신설한다."""
        return found_shop(self.db,owner,name,None,'found:'+name,self.stamp,self.policy)['shop_id']

    def stocked(self):
        """임시 원장에만 준비한 개인 상품을 상점에 입고한다."""
        shop=self.shop()
        with transaction(self.db) as cursor: change_citizen_goods(cursor,101,'bread',1,10)
        result=stock_shop(self.db,shop,101,'bread',10,10,'stock:1',self.stamp,self.policy)
        return shop,result['product_id']

    async def test_registration_limit_replay_and_no_corporate_creation(self):
        """신설비·한도·중복 요청을 확인하고 기업 신설 경로를 차단한다."""
        before=self.total()
        shop=self.shop()
        self.assertEqual(shop,self.shop())
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],9500)
        self.assertEqual(self.total(),before)
        self.shop('두 번째');self.shop('세 번째')
        with self.assertRaises(ValueError): self.shop('네 번째')
        with self.assertRaises(ValueError): found_shop(self.db,101,'기업 신설 차단',1,'bad',self.stamp,self.policy)
        with self.assertRaises(ValueError): found_shop(self.db,102,'검사 상점',None,'dup',self.stamp,self.policy)

    async def test_purchase_money_goods_tax_and_replay(self):
        """대금·판매세·구매 상품은 한 번만 반영하고 화폐 합계를 보존한다."""
        shop,product=self.stocked();before=self.total()
        result=buy_shop(self.db,shop,102,product,4,10,'buy:1',self.stamp,self.policy)
        self.assertEqual(result,buy_shop(self.db,shop,102,product,4,10,'buy:1',self.stamp,self.policy))
        self.assertEqual(result['tax'],2)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],9538)
        self.assertEqual(self.db.execute('SELECT quantity FROM citizen_inventory WHERE user_id=102').fetchone()[0],4)
        self.assertEqual(self.db.execute('SELECT quantity FROM products').fetchone()[0],6)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0],1)
        self.assertEqual(self.total(),before)

    async def test_invalid_region_price_and_funds_rollback(self):
        """다른 지역·가격 변경·잔액 부족 시 원장을 보존한다."""
        shop,product=self.stocked()
        with self.db: self.db.execute('UPDATE citizens SET balance=1 WHERE user_id=102')
        before=self.total()
        for user,price,key in ((103,10,'region'),(102,9,'price'),(102,10,'funds'),(101,10,'self')):
            with self.assertRaises(ValueError): buy_shop(self.db,shop,user,product,2,price,key,self.stamp,self.policy)
        self.assertEqual(self.total(),before)
        self.assertEqual(self.db.execute('SELECT quantity FROM products').fetchone()[0],10)

    async def test_transfer_and_closure_preserve_stock(self):
        """우편 수락 전 소유권을 유지하고 폐점 재고를 한 번만 반환한다."""
        shop,product=self.stocked()
        offer=offer_shop(self.db,shop,101,102,'offer',self.stamp,self.policy)['offer_id']
        self.assertEqual(self.db.execute('SELECT owner_id FROM shops').fetchone()[0],101)
        with self.assertRaises(ValueError): resolve_shop(self.db,offer,103,True,self.stamp,self.policy)
        for unused in range(2): self.assertEqual(resolve_shop(self.db,offer,102,True,self.stamp,self.policy),'accepted')
        with self.assertRaises(ValueError): update_shop(self.db,shop,101,'탈취','',self.stamp)
        update_shop(self.db,shop,102,'변경된 이름','소개',self.stamp)
        before=self.total()
        for unused in range(2): close_shop(self.db,shop,102,self.stamp,self.policy)
        self.assertEqual(self.db.execute('SELECT quantity FROM citizen_inventory WHERE user_id=102').fetchone()[0],10)
        self.assertEqual(self.db.execute('SELECT quantity,is_active FROM products').fetchone()[0],0)
        self.assertEqual(self.total(),before)

    async def test_existing_corporate_shop_assets_remain_usable(self):
        """기존 상점은 백업 후 개인 소유로 바뀌며 기업 잔액은 보존한다."""
        import tempfile
        from util.shop_legacy import detach_legacy_shops
        shop,product=self.stocked()
        with self.db:
            self.db.execute("INSERT INTO companies(id,name,owner_id,department,created_at,balance) VALUES (1,'보관 계좌',101,1,1,500)")
            self.db.execute('UPDATE shops SET company_id=1 WHERE id=?',(shop,))
        before=self.total()
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(detach_legacy_shops(self.db,folder),1)
            self.assertEqual(detach_legacy_shops(self.db,folder),0)
            buy_shop(self.db,shop,102,product,4,10,'legacy-buy',self.stamp,self.policy)
            self.assertEqual(self.db.execute('SELECT balance FROM companies WHERE id=1').fetchone()[0],500)
            close_shop(self.db,shop,101,self.stamp,self.policy)
            self.assertEqual(self.db.execute('SELECT quantity FROM citizen_inventory WHERE user_id=101').fetchone()[0],6)
            self.assertEqual(self.total(),before)

    async def test_schema_renames_catalog_without_losing_rows_or_foreign_keys(self):
        """상품 원장을 보존 이름으로 이전하고 반복 이전 시 중복을 막는다."""
        shop,product=self.stocked()
        with self.db: self.db.execute('ALTER TABLE goods_catalog RENAME TO company_goods')
        before=self.total()
        with transaction(self.db) as cursor: migrate_shops(cursor)
        with transaction(self.db) as cursor: migrate_shops(cursor)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM goods_catalog').fetchone()[0],13)
        self.assertEqual(self.db.execute('SELECT quantity FROM products WHERE id=?',(product,)).fetchone()[0],10)
        self.assertEqual(self.db.execute('PRAGMA foreign_key_check').fetchall(),[])
        self.assertEqual(self.total(),before)
        self.assertIsNone(self.db.execute("SELECT name FROM sqlite_master WHERE name='company_production'").fetchone())

    async def test_consumption_survives_enterprise_removal(self):
        """개인 상품 조회와 자발적 식품 소비가 기업 없이 동작한다."""
        from util.goods_use import consume_goods
        from cogs.citizens import citizen_embed
        with transaction(self.db) as cursor: change_citizen_goods(cursor,101,'bread',1,10)
        before=self.total()
        result=consume_goods(self.db,101,'bread',1,4,'eat',self.stamp,self.policy)
        self.assertEqual(result,consume_goods(self.db,101,'bread',1,4,'eat',self.stamp,self.policy))
        for category in ('goods','consumption'):
            embed,_,_=citizen_embed(self.db,101,'검사 시민',category)
            self.assertTrue(any('빵' in field.name for field in embed.fields))
        self.assertEqual(self.total(),before)

    async def test_independent_cog_persistent_mail_and_purchase_callback(self):
        """상점 독립 Cog·신구 우편 버튼·구매 확인의 연결을 검사한다."""
        import cogs.shops as module
        from util.shop_mail import ShopInboxView
        from util.shop_portal import FoundShopConfirm
        from util.shop_sales_views import SalesService,PurchaseSalesView
        shop,product=self.stocked()
        offer=offer_shop(self.db,shop,101,102,'mail',self.stamp,self.policy)['offer_id']
        bot=SimpleNamespace(get_cog=lambda name:SimpleNamespace(lock=asyncio.Lock()),target_guild=SimpleNamespace(id=99),add_view=Mock())
        cog=module.Shops(bot);cog.policy=self.policy;cog.require=Mock();cog.citizen=AsyncMock()
        interaction=SimpleNamespace(user=SimpleNamespace(id=102,bot=False),guild_id=99,response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
        with patch.object(module,'db',self.db):
            self.assertTrue(cog.shop_view(shop).is_persistent())
            self.assertTrue(cog.offer_view(offer).is_persistent())
            self.assertIn('company-offer:shop:',cog.offer_views[(offer,True)].children[0].custom_id)
            self.assertIn('상점 양도',ShopInboxView(cog,102).embed().title)
            self.assertFalse(any(hasattr(child,'options') for child in FoundShopConfirm(cog.portal(),101,'이름','',1,500).children))
            service=SalesService(cog.portal())
            _,snapshot=service.quote(102,shop,product,2)
            confirm=PurchaseSalesView(service,102,snapshot)
            for unused in range(2): await confirm.confirm(interaction)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0],1)
