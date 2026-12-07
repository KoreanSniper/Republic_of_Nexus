"""국영 역할 상품의 실제 확인 콜백·원장·역할 지급 복구를 가짜 Discord로 검사한다."""

import asyncio
import json
import sqlite3
import time
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock,MagicMock,patch

import discord
import test_state_shops as fixture
from util.economy import open_account,KST
from util.state_shops import products,period_key,next_rotation
from util.state_shop_orders import create_quote,product_snapshot,order_row,charge_order,claim_delivery
from cogs.state_shops import StateShops


def tearDownModule():
    """운영 DB가 아닌 검사용 템플릿과 임시 폴더만 정리한다."""
    fixture.tearDownModule()


class RolePurchaseTests(unittest.IsolatedAsyncioTestCase):
    """국고·시민 잔액과 Discord의 비동기 지급 결과를 함께 확인한다."""

    async def asyncSetUp(self):
        """기존 국영 상점 검사에 시민 계좌와 판매 가능한 가짜 역할을 추가한다."""
        self.base=fixture.StateShopTests()
        await self.base.asyncSetUp()
        self.db,self.cog,self.config=self.base.db,self.base.cog,self.base.config
        self.now=int(time.time())
        open_account(self.db,101,1,'role-test-account',self.now)
        with self.db:
            self.db.execute('UPDATE citizens SET balance=1000 WHERE user_id=101')
        self.roles={}
        for ident in (66,9000,9100):
            role=MagicMock(spec=discord.Role)
            role.id,role.managed,role.permissions=ident,False,discord.Permissions.none()
            role.is_default.return_value=False
            role.__ge__.return_value=False
            self.roles[ident]=role
        self.guild=SimpleNamespace(id=99,get_role=self.roles.get,
            me=SimpleNamespace(top_role=10000,guild_permissions=SimpleNamespace(manage_roles=True)))
        self.member=SimpleNamespace(id=101,bot=False,roles=[self.roles[66]],guild=self.guild)
        async def grant(*roles,**kwargs):
            """Discord의 역할 부여 결과가 다음 조회에 반영되게 한다."""
            self.member.roles.extend(role for role in roles if role not in self.member.roles)
        self.grant=grant
        self.member.add_roles=AsyncMock(side_effect=grant)
        self.guild.fetch_member=AsyncMock(return_value=self.member)
        economy=SimpleNamespace(lock=asyncio.Lock(),cog_app_command_error=AsyncMock())
        self.cog.bot.get_cog=lambda name:economy
        self.cog.bot.get_guild=lambda ident:self.guild
        self.cog.bot.citizen_role_id=66
        self.cog.bot.prison_role_id=55
        self.cog.bot.travel_role_id=77
        self.config['fixed_products'][0].update(role_id='9000',price=100,name='테스트 고정 역할')
        self.config['monthly_products']['2026-12']['1'][0].update(role_id='9100',price=150,name='테스트 한정 역할')
        self.save_config()
        self.service=self.cog.purchases()

    async def asyncTearDown(self):
        """메모리 원장과 View를 정리하고 실제 서버에는 접근하지 않는다."""
        await self.base.asyncTearDown()

    def save_config(self):
        """임시 공개 설정 파일만 갱신한다."""
        self.base.path.write_text(json.dumps(self.config,ensure_ascii=False),encoding='utf-8')

    def interaction(self,user=101):
        """개인 구매 화면의 응답을 수집하는 가짜 상호작용이다."""
        return SimpleNamespace(user=SimpleNamespace(id=user,bot=False),guild_id=99,channel_id=88,
            response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()),edit_original_response=AsyncMock())

    def quote(self,category='fixed',stamp=None):
        """실제 원장 함수로 아직 결제하지 않은 주문을 만든다."""
        stamp=self.now if stamp is None else stamp
        item=products(self.config,1,category,stamp)[0]
        snapshot=product_snapshot(self.config,1,category,item['id'],stamp)
        return create_quote(self.db,101,snapshot,stamp)

    def money(self):
        """시민과 국고의 잔액을 함께 조회한다."""
        return (self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],
            self.db.execute('SELECT balance FROM treasury WHERE id=1').fetchone()[0])

    async def test_three_day_price_change_rejects_old_midnight_quote(self):
        """삼 일 주기 자정에 가격이 바뀌면 이전 견적의 결제를 거부한다."""
        from util.state_shop_prices import priced_catalog
        from util.economy import midnight, DAY
        day = midnight(self.now)
        before = priced_catalog(self.db,self.config,day,lambda maximum:0)
        product = before['fixed_products'][0]
        snapshot = product_snapshot(before,1,'fixed',product['id'],day+3*DAY-60)
        quote = create_quote(self.db,101,snapshot,day+3*DAY-60)
        after = priced_catalog(self.db,self.config,day+3*DAY,lambda maximum:0)
        current = product_snapshot(after,1,'fixed',product['id'],day+3*DAY)
        balance = self.money()
        with self.assertRaises(ValueError):
            charge_order(self.db,quote['id'],101,current,day+3*DAY)
        self.assertEqual(self.money(),balance)
        self.assertEqual(order_row(self.db,quote['id'])['status'],'quoted')

    async def test_quote_no_charge_and_confirm_once(self):
        """실제 선택·확인 콜백에서 국고 입금과 역할 지급이 각각 한 번만 일어난다."""
        interaction=self.interaction()
        await self.service.show_quote(interaction,1,'fixed','fixed-01')
        self.assertEqual(self.money(),(1000,0))
        kwargs=interaction.followup.send.call_args.kwargs
        self.assertTrue(kwargs['ephemeral'])
        self.assertTrue(kwargs['view'].is_persistent())
        self.assertIn('100 Nex',str(kwargs['embed'].to_dict()))
        await kwargs['view'].confirm(self.interaction())
        await kwargs['view'].confirm(self.interaction())
        self.assertEqual(self.money(),(900,100))
        self.assertIn(self.roles[9000],self.member.roles)
        self.member.add_roles.assert_awaited_once()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type='state_role_purchase'").fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT status FROM state_shop_orders').fetchone()[0],'delivered')

    async def test_simultaneous_confirmation_keeps_one_charge(self):
        """서로 다른 클릭의 동시 확정에서도 같은 주문을 추가 결제하지 않는다."""
        row=self.quote()
        await asyncio.gather(self.service.confirm(self.interaction(),row['id']),self.service.confirm(self.interaction(),row['id']))
        self.assertEqual(self.money(),(900,100))
        self.member.add_roles.assert_awaited_once()

    async def test_insufficient_citizenship_location_and_protected_role(self):
        """잔액·현재 시민권·지역·시스템 역할 검사가 결제 전에 실행된다."""
        with self.db:
            self.db.execute('UPDATE citizens SET balance=99 WHERE user_id=101')
        with self.assertRaisesRegex(ValueError,'부족'):
            await self.service.show_quote(self.interaction(),1,'fixed','fixed-01')
        with self.db:
            self.db.execute('UPDATE citizens SET balance=1000,department=2 WHERE user_id=101')
        with self.assertRaisesRegex(ValueError,'지역'):
            await self.service.show_quote(self.interaction(),1,'fixed','fixed-01')
        with self.db:
            self.db.execute('UPDATE citizens SET department=1 WHERE user_id=101')
        self.member.roles=[]
        with self.assertRaisesRegex(ValueError,'시민'):
            await self.service.show_quote(self.interaction(),1,'fixed','fixed-01')
        self.member.roles=[self.roles[66]]
        self.roles[9000].permissions=discord.Permissions(administrator=True)
        with self.assertRaisesRegex(ValueError,'판매할 수 없는'):
            await self.service.show_quote(self.interaction(),1,'fixed','fixed-01')
        self.assertEqual(self.money(),(1000,0))

    async def test_already_owned_role_cannot_be_charged(self):
        """구매 전부터 가진 역할과 결제 전 새로 부여된 역할은 재판매하지 않는다."""
        row=self.quote()
        self.member.roles.append(self.roles[9000])
        with self.assertRaisesRegex(ValueError,'이미 보유'):
            await self.service.confirm(self.interaction(),row['id'])
        with self.assertRaisesRegex(ValueError,'이미 보유'):
            await self.service.show_quote(self.interaction(),1,'fixed','fixed-01')
        self.assertEqual(self.money(),(1000,0))

    async def test_price_change_and_expired_quote_do_not_charge(self):
        """표시 후 가격 변경 또는 확인 만료가 있으면 재승인을 요구한다."""
        row=self.quote()
        self.config['fixed_products'][0]['price']=200
        self.save_config()
        with self.assertRaisesRegex(ValueError,'변경'):
            await self.service.confirm(self.interaction(),row['id'])
        self.config['fixed_products'][0]['price']=100
        self.save_config()
        with patch('util.state_shop_purchase.time.time',return_value=self.now+301):
            with self.assertRaisesRegex(ValueError,'만료'):
                await self.service.confirm(self.interaction(),row['id'])
        self.assertEqual(self.money(),(1000,0))

    async def test_three_month_period_and_boundary_confirmation(self):
        """12월 상품은 1·2월에도 유지하고 3월 경계의 이전 견적은 결제하지 않는다."""
        january=int(datetime(2027,1,15,tzinfo=KST).timestamp())
        boundary=int(datetime(2027,3,1,tzinfo=KST).timestamp())
        self.assertEqual(period_key(self.config,january),'2026-12')
        self.assertEqual(next_rotation(self.config,january),boundary)
        self.assertEqual(products(self.config,1,'limited',january)[0]['role_id'],'9100')
        row=self.quote('limited',boundary-1)
        with patch('util.state_shop_purchase.time.time',return_value=boundary):
            with self.assertRaises(ValueError):
                await self.service.confirm(self.interaction(),row['id'])
        self.assertEqual(self.money(),(1000,0))

    async def test_configuration_changed_during_member_fetch_is_rechecked(self):
        """Discord 응답 대기 중 가격이 바뀌어도 실제 차감 직전에 최신 설정을 읽는다."""
        row=self.quote()
        async def changed(user_id):
            """멤버 조회가 진행되는 동안 운영자가 가격을 수정한 상황을 재현한다."""
            self.config['fixed_products'][0]['price']=200
            self.save_config()
            return self.member
        self.guild.fetch_member.side_effect=changed
        with self.assertRaisesRegex(ValueError,'변경'):
            await self.service.confirm(self.interaction(),row['id'])
        self.assertEqual(self.money(),(1000,0))
        self.member.add_roles.assert_not_awaited()

    async def test_failed_ledger_write_rolls_back_charge(self):
        """거래 이력 저장이 실패해도 잔액·국고·주문 상태는 전부 원복된다."""
        row=self.quote()
        with self.db:
            self.db.execute("CREATE TRIGGER fail_role_pay BEFORE INSERT ON transactions WHEN NEW.transaction_type='state_role_purchase' BEGIN SELECT RAISE(ABORT,'test'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.service.confirm(self.interaction(),row['id'])
        self.assertEqual(self.money(),(1000,0))
        self.assertEqual(order_row(self.db,row['id'])['status'],'quoted')
        self.member.add_roles.assert_not_awaited()

    async def test_permanent_role_failure_refunds_once(self):
        """실제 지급 불가가 확인되면 국고에서 전액을 한 번만 돌려준다."""
        row=self.quote()
        self.member.add_roles.side_effect=discord.Forbidden(SimpleNamespace(status=403,reason='Forbidden'),'test')
        await self.service.confirm(self.interaction(),row['id'])
        await self.service.confirm(self.interaction(),row['id'])
        self.assertEqual(self.money(),(1000,0))
        self.assertEqual(order_row(self.db,row['id'])['status'],'refunded')
        self.assertNotIn(self.roles[9000],self.member.roles)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type='state_role_refund'").fetchone()[0],1)

    async def test_transient_failure_retries_without_another_charge(self):
        """통신 오류에는 결제를 반복하지 않고 역할 지급만 다음 작업에서 재시도한다."""
        row=self.quote()
        self.member.add_roles.side_effect=discord.HTTPException(SimpleNamespace(status=503,reason='Unavailable'),'test')
        await self.service.confirm(self.interaction(),row['id'])
        self.assertEqual(order_row(self.db,row['id'])['status'],'pending')
        self.member.add_roles.side_effect=self.grant
        with patch('util.state_shop_purchase.time.time',return_value=self.now+31):
            await self.service.recover()
        self.assertEqual(self.money(),(900,100))
        self.assertEqual(order_row(self.db,row['id'])['status'],'delivered')

    async def test_applied_role_with_lost_response_is_not_refunded(self):
        """서버가 역할을 적용한 뒤 응답이 유실돼도 재조회로 완료하며 무료 역할을 만들지 않는다."""
        row=self.quote()
        async def lost(*roles,**kwargs):
            """역할 적용 후 네트워크 응답만 유실된 상황을 재현한다."""
            await self.grant(*roles,**kwargs)
            raise TimeoutError()
        self.member.add_roles.side_effect=lost
        await self.service.confirm(self.interaction(),row['id'])
        self.assertEqual(order_row(self.db,row['id'])['status'],'pending')
        with patch('util.state_shop_purchase.time.time',return_value=self.now+31):
            await self.service.recover()
        self.member.add_roles.assert_awaited_once()
        self.assertEqual(order_row(self.db,row['id'])['status'],'delivered')
        self.assertEqual(self.money(),(900,100))

    async def test_restart_recovers_paid_order_and_persistent_confirmation(self):
        """지급 전 종료된 결제를 새 Cog가 복구하며 아직 미결제인 확인 버튼도 등록한다."""
        row=self.quote()
        charge_order(self.db,row['id'],101,json.loads(row['snapshot']),self.now)
        limited=self.quote('limited')
        restored=StateShops(self.cog.bot)
        await restored.cog_load()
        try:
            self.assertIn(row['id'],restored.purchase_views)
            self.assertIn(limited['id'],restored.purchase_views)
            await restored.purchases().recover()
            self.assertEqual(order_row(self.db,row['id'])['status'],'delivered')
            self.assertEqual(self.money(),(900,100))
            await restored.purchase_views[limited['id']].confirm(self.interaction())
            self.assertEqual(self.money(),(750,250))
            self.assertIn(self.roles[9100],self.member.roles)
        finally:
            restored.cog_unload()

    async def test_treasury_refund_shortage_keeps_retry_record(self):
        """환불 시 국고 부족은 실패를 완료로 처리하지 않고 다음에 다시 정산한다."""
        row=self.quote()
        async def denied(*roles,**kwargs):
            """국고가 다른 업무에 사용된 상황과 역할 지급 실패를 재현한다."""
            with self.db:
                self.db.execute('UPDATE treasury SET balance=0 WHERE id=1')
            raise discord.Forbidden(SimpleNamespace(status=403,reason='Forbidden'),'test')
        self.member.add_roles.side_effect=denied
        await self.service.confirm(self.interaction(),row['id'])
        self.assertEqual(order_row(self.db,row['id'])['status'],'refund_pending')
        with self.db:
            self.db.execute('UPDATE treasury SET balance=100 WHERE id=1')
        with patch('util.state_shop_purchase.time.time',return_value=self.now+31):
            await self.service.recover()
        self.assertEqual(order_row(self.db,row['id'])['status'],'refunded')
        self.assertEqual(self.money(),(1000,0))

    async def test_other_user_and_two_orders_cannot_duplicate_role_purchase(self):
        """타인의 주문과 같은 역할의 두 견적은 추가 결제나 중복 역할을 만들지 않는다."""
        first,second=self.quote(),self.quote()
        with self.assertRaises(ValueError):
            await self.service.confirm(self.interaction(102),first['id'])
        charge_order(self.db,first['id'],101,json.loads(first['snapshot']),self.now)
        with self.assertRaises(ValueError):
            charge_order(self.db,second['id'],101,json.loads(second['snapshot']),self.now)
        self.assertEqual(self.money(),(900,100))
        token=claim_delivery(self.db,first['id'],self.now)
        self.assertIsNotNone(token)
        self.assertIsNone(claim_delivery(self.db,first['id'],self.now))
        self.assertIsNotNone(claim_delivery(self.db,first['id'],self.now+181))

    async def test_old_product_menu_rebuilds_quote_after_restart(self):
        """이전 프로세스의 개인 Select도 소유자를 검사하고 최신 견적으로 연결한다."""
        interaction=self.interaction()
        interaction.data={'custom_id':'nexus:state-products:101:1:fixed:oldnonce','values':['fixed-01']}
        self.service.show_quote=AsyncMock()
        await self.cog.on_interaction(interaction)
        self.service.show_quote.assert_awaited_once_with(interaction,1,'fixed','fixed-01')
        interaction.user.id=102
        self.service.show_quote.reset_mock()
        await self.cog.on_interaction(interaction)
        self.service.show_quote.assert_not_awaited()

    async def test_paid_limited_order_survives_period_change(self):
        """교체 직전에 결제한 주문은 교체 후 재시작해도 당시 역할을 지급한다."""
        boundary=int(datetime(2027,3,1,tzinfo=KST).timestamp())
        row=self.quote('limited',boundary-1)
        charge_order(self.db,row['id'],101,json.loads(row['snapshot']),boundary-1)
        with patch('util.state_shop_purchase.time.time',return_value=boundary+1):
            await self.service.recover()
        self.assertEqual(self.money(),(850,150))
        self.assertIn(self.roles[9100],self.member.roles)
        self.assertEqual(order_row(self.db,row['id'])['status'],'delivered')

    async def test_completion_database_failure_does_not_refund_granted_role(self):
        """역할 지급 뒤 완료 기록 실패도 재조회로 복구하며 추가 과금·환불하지 않는다."""
        import util.state_shop_purchase as module
        row=self.quote()
        original=module.delivery_result
        calls=[]
        def fail_once(*args,**kwargs):
            """첫 완료 기록에만 저장 실패를 주입한다."""
            calls.append(args)
            if len(calls)==1:
                raise sqlite3.OperationalError('test')
            return original(*args,**kwargs)
        with patch('util.state_shop_purchase.delivery_result',side_effect=fail_once):
            await self.service.confirm(self.interaction(),row['id'])
        self.assertEqual(order_row(self.db,row['id'])['status'],'pending')
        with patch('util.state_shop_purchase.time.time',return_value=self.now+31):
            await self.service.recover()
        self.assertEqual(order_row(self.db,row['id'])['status'],'delivered')
        self.member.add_roles.assert_awaited_once()
        self.assertEqual(self.money(),(900,100))
