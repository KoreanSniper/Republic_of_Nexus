"""상점 운영·관리 권한·통계·로그·재시작 UI의 통합 경계를 검사한다."""

import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch

import discord

import test_shop_sales as fixture
from util.shops import offer_shop,resolve_shop,buy_shop,found_shop
from util.shop_operations import relocate_shop,set_business_state,set_shop_image,cancel_shop_offer,expire_shop_offers
from util.shop_admin import admin_shop_action,admin_product_action,admin_catalog_update
from util.shop_products import edit_product
from util.shop_statistics import shop_statistics
from util.shop_admin_views import AdminService,AdminReasonModal
from util.shop_stats_views import StatisticsService
from util.shop_ui import handle_expired_ui
from util.shop_portal import ManageShopView,FoundShopModal
from util.moderation import transaction


def tearDownModule():
    """운영 원장 대신 사용한 템플릿과 임시 폴더를 정리한다."""
    fixture.tearDownModule()


class OperationTests(unittest.IsolatedAsyncioTestCase):
    """새 운영 기능이 기록과 원장 불변 조건을 유지하는지 확인한다."""

    async def asyncSetUp(self):
        """상품이 있는 상점과 네트워크를 사용하지 않는 관리 권한을 준비한다."""
        import cogs.shops as module
        self.base=fixture.SalesTests()
        await self.base.asyncSetUp()
        self.db,self.policy,self.shop,self.product=self.base.db,self.base.policy,self.base.shop,self.base.product
        self.portal=self.base.portal
        self.cog=self.portal.cog
        self.stamp=1700000000
        self.economy=SimpleNamespace(lock=self.cog.lock,require_guild=Mock(),require_admin=Mock(),is_economy_admin=Mock(return_value=True),cog_app_command_error=AsyncMock())
        self.member=SimpleNamespace(id=104,bot=False,roles=[])
        self.guild=SimpleNamespace(id=99,owner_id=999,fetch_member=AsyncMock(return_value=self.member),get_member=Mock(return_value=None))
        self.log_channel=Mock(spec=discord.TextChannel)
        self.log_channel.guild=self.guild
        self.log_channel.send=AsyncMock(return_value=SimpleNamespace(id=9001))
        self.notice_channel=Mock(spec=discord.TextChannel)
        self.notice_channel.guild=self.guild
        self.notice_channel.send=AsyncMock(return_value=SimpleNamespace(id=9002))
        self.bot=SimpleNamespace(target_guild=SimpleNamespace(id=99),public_config={'SHOP_LOG_CHANNEL_ID':'88','SHOP_NOTIFICATION_CHANNEL_ID':'89','SHOP_ADMIN_ROLE_ID':''},
            command_log_channel_id=88,get_cog=lambda _:self.economy,get_guild=lambda _:self.guild,get_channel=lambda ident:self.log_channel if ident==88 else self.notice_channel,
            fetch_channel=AsyncMock(),add_view=Mock(),http=SimpleNamespace(token='unit-test-token'))
        self.cog.bot=self.bot
        self.real_cog=module.Shops(self.bot)
        self.real_cog.policy=self.policy
        self.module=module

    async def asyncTearDown(self):
        """테스트 메모리 연결을 닫는다."""
        await self.base.asyncTearDown()

    def interaction(self,user=101):
        """응답 상태·역할 정보를 가진 가짜 상호작용을 만든다."""
        value=self.base.interaction(user)
        value.user.roles=[]
        value.guild=self.guild
        value.id=123456
        value.response.is_done=Mock(return_value=False)
        return value

    def total(self):
        """시민·국고·보관 계좌의 Nex 합계를 읽는다."""
        return sum(self.db.execute('SELECT COALESCE(SUM(balance),0) FROM '+name).fetchone()[0] for name in ('citizens','treasury','companies'))

    async def test_relocation_cost_replay_and_inventory_preservation(self):
        """이전비만 국고로 이전하고 상품/ID/거래 지역 스냅샷을 보존한다."""
        buy_shop(self.db,self.shop,102,self.product,1,10,'before-move',self.stamp,self.policy)
        before=self.total()
        result=relocate_shop(self.db,101,self.shop,2,'move',self.stamp,self.policy,100)
        self.assertEqual(result,relocate_shop(self.db,101,self.shop,2,'move',self.stamp,self.policy,100))
        self.assertEqual(self.db.execute('SELECT department FROM shops WHERE id=?',(self.shop,)).fetchone()[0],2)
        product=self.db.execute('SELECT quantity,department FROM products WHERE id=?',(self.product,)).fetchone()
        self.assertEqual(tuple(product),(4,2))
        self.assertEqual(self.db.execute('SELECT department FROM purchases').fetchone()[0],1)
        self.assertEqual(self.total(),before)
        self.assertEqual(self.db.execute("SELECT SUM(amount) FROM shop_expenses WHERE kind='relocation'").fetchone()[0],100)

    async def test_relocation_insufficient_funds_rolls_back_state(self):
        """이전 대금 부족이면 이전 중 상태·지역·재고를 전부 복원한다."""
        with self.db:
            self.db.execute('UPDATE citizens SET balance=1 WHERE user_id=101')
        with self.assertRaises(ValueError):
            relocate_shop(self.db,101,self.shop,2,'no-funds',self.stamp,self.policy,100)
        self.assertEqual(tuple(self.db.execute('SELECT department,business_state FROM shops').fetchone()),(1,'open'))

    async def test_transfer_expiration_cancel_and_accept_preserve_money(self):
        """양도 만료/취소는 소유권을 유지하고 정상 수락도 기존 수익을 이전하지 않는다."""
        before=self.total()
        first=offer_shop(self.db,self.shop,101,102,'offer-1',self.stamp,self.policy)['offer_id']
        self.assertEqual(resolve_shop(self.db,first,102,True,self.stamp+601,self.policy),'expired')
        second=offer_shop(self.db,self.shop,101,102,'offer-2',self.stamp,self.policy)['offer_id']
        self.assertEqual(cancel_shop_offer(self.db,101,second,self.stamp+1),'cancelled')
        self.assertEqual(resolve_shop(self.db,second,102,True,self.stamp+2,self.policy),'cancelled')
        third=offer_shop(self.db,self.shop,101,102,'offer-3',self.stamp,self.policy)['offer_id']
        self.assertEqual(resolve_shop(self.db,third,102,True,self.stamp+2,self.policy),'accepted')
        self.assertEqual(self.db.execute('SELECT owner_id FROM shops').fetchone()[0],102)
        self.assertEqual(self.db.execute('SELECT quantity FROM products').fetchone()[0],5)
        self.assertEqual(self.total(),before)
        self.assertEqual(expire_shop_offers(self.db,self.stamp+1000),0)

    async def test_suspension_product_restriction_and_forced_close(self):
        """점주가 관리자 정지/판매 제한을 해제하지 못하고 강제 폐점은 재고를 반환한다."""
        admin_shop_action(self.db,104,self.shop,'suspend','규칙 위반 검토','suspend',self.stamp)
        with self.assertRaises(ValueError):
            set_business_state(self.db,101,self.shop,'open','owner-open',self.stamp,self.policy)
        admin_shop_action(self.db,104,self.shop,'resume','검토 종료','resume',self.stamp)
        admin_product_action(self.db,104,self.shop,self.product,True,'판매 제한','restrict',self.stamp)
        with self.assertRaises(ValueError):
            edit_product(self.db,101,self.shop,self.product,{'is_active':1},'bypass',self.stamp,self.policy)
        admin_product_action(self.db,104,self.shop,self.product,False,'제한 해제','release',self.stamp)
        self.assertEqual(self.db.execute('SELECT is_active FROM products').fetchone()[0],1)
        before=self.total()
        admin_shop_action(self.db,104,self.shop,'close','법률 위반 확정','close',self.stamp)
        self.assertEqual(self.db.execute('SELECT status FROM shops').fetchone()[0],'closed')
        self.assertEqual(self.db.execute('SELECT quantity FROM citizen_inventory WHERE user_id=101').fetchone()[0],5)
        self.assertEqual(self.total(),before)
        row=self.db.execute("SELECT actor_id,payload FROM shop_events WHERE event='상점 강제 폐점'").fetchone()
        self.assertEqual(row['actor_id'],104)
        self.assertEqual(json.loads(row['payload'])['reason'],'법률 위반 확정')

    async def test_admin_catalog_reason_replay_and_restart(self):
        """관리 사유가 없으면 거부하고 카탈로그 이름·단가·ID를 재시작에도 유지한다."""
        with self.assertRaises(ValueError):
            admin_catalog_update(self.db,104,None,'새 표준 상품','식품',3,True,True,'','missing-reason',self.stamp)
        result=admin_catalog_update(self.db,104,None,'새 표준 상품','식품',3,True,True,'상품 추가','catalog-add',self.stamp)
        self.assertEqual(result,admin_catalog_update(self.db,104,None,'새 표준 상품','식품',3,True,True,'상품 추가','catalog-add',self.stamp))
        admin_catalog_update(self.db,104,'bread','새 표준 빵','식품',4,True,False,'입고 정책 변경','catalog-edit',self.stamp)
        from util.shop_schema import migrate_shops
        with transaction(self.db) as cursor:
            migrate_shops(cursor)
        row=self.db.execute("SELECT * FROM goods_catalog WHERE id='bread'").fetchone()
        self.assertEqual((row['name'],row['supply_price'],row['is_active']),('새 표준 빵',4,0))

    async def test_statistics_separates_net_revenue_and_business_profit(self):
        """거래세 차감 순매출과 입고/신설/이전비 차감 손익을 구분한다."""
        buy_shop(self.db,self.shop,102,self.product,4,10,'sale',self.stamp,self.policy)
        relocate_shop(self.db,101,self.shop,2,'move',self.stamp,self.policy,100)
        data=shop_statistics(self.db,self.shop,self.stamp+86400,7)
        self.assertEqual((data['gross'],data['tax'],data['net']),(40,2,38))
        self.assertEqual((data['supply_cost'],data['other_cost'],data['profit']),(10,600,-572))
        self.assertEqual(sum(p['profit'] for p in data['points']),-572)
        late=shop_statistics(self.db,self.shop,self.stamp+1000*86400,'all')
        self.assertLessEqual(len(late['points']),366)
        self.assertEqual(sum(p['net'] for p in late['points']),38)
        self.assertEqual(shop_statistics(self.db,self.shop,self.stamp+8*86400,7)['gross'],0)

    async def test_images_accept_only_https_and_preserve_identifier(self):
        """이미지 주소는 외부 접속 없이 저장하고 위험한 스킴은 차단한다."""
        with self.assertRaises(ValueError):
            set_shop_image(self.db,101,self.shop,'file:///private.png','bad',self.stamp)
        set_shop_image(self.db,101,self.shop,'https://example.invalid/shop.png','image',self.stamp)
        self.assertEqual(self.db.execute('SELECT image_url FROM shops WHERE id=?',(self.shop,)).fetchone()[0],'https://example.invalid/shop.png')
        set_shop_image(self.db,101,self.shop,'','remove-image',self.stamp)
        self.assertIsNone(self.db.execute('SELECT image_url FROM shops').fetchone()[0])

    async def test_expired_and_restart_ui_replies_once_without_mutation(self):
        """만료/이전 프로세스 UI와 모달을 안내하고 중복 응답하지 않는다."""
        interaction=self.interaction()
        view=ManageShopView(self.portal,101,self.shop)
        other=ManageShopView(self.portal,101,self.shop)
        self.assertNotEqual(view.children[0].custom_id,other.children[0].custom_id)
        interaction.data={'custom_id':view.children[0].custom_id}
        self.cog.ui_session='new-process'
        await handle_expired_ui(self.cog,interaction)
        self.assertFalse(await view.interaction_check(interaction))
        interaction.response.send_message.assert_awaited_once()
        self.assertIn('다시 실행',interaction.response.send_message.call_args.args[0])
        modal=FoundShopModal(self.portal)
        second=self.interaction();second.id=123457
        second.data={'custom_id':modal.custom_id}
        self.cog.ui_deadlines[modal.custom_id]=0
        await handle_expired_ui(self.cog,second)
        second.response.send_message.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM shops').fetchone()[0],1)

    async def test_admin_ui_rechecks_lost_real_member_permission(self):
        """단순 버튼 표시가 아닌 현재 서버 역할·경제 관리 권한을 검사한다."""
        service=AdminService(self.portal)
        interaction=self.interaction(104)
        self.economy.require_admin.side_effect=discord.app_commands.CheckFailure('권한 없음')
        with self.assertRaises(discord.app_commands.CheckFailure):
            await service.listing(interaction)
        self.economy.require_admin.side_effect=None
        self.economy.is_economy_admin.return_value=False
        with self.assertRaises(discord.app_commands.CheckFailure):
            await service.recheck(interaction)
        self.bot.public_config['SHOP_ADMIN_ROLE_ID']='55'
        self.member.roles=[SimpleNamespace(id=55)]
        await service.recheck(interaction)
        self.member.roles=[]
        with self.assertRaises(discord.app_commands.CheckFailure):
            await service.recheck(interaction)

    async def test_admin_and_stats_views_are_private(self):
        """관리자 조회·집계·강제 폐점 양식도 공개 메시지를 만들지 않는다."""
        interaction=self.interaction(104)
        service=AdminService(self.portal)
        await service.listing(interaction)
        self.assertTrue(interaction.response.send_message.call_args.kwargs['ephemeral'])
        await service.detail(interaction,self.shop)
        self.assertLess(len(interaction.response.send_message.call_args.kwargs['embed']),6000)
        modal=AdminReasonModal(service,self.shop,'close',self.product)
        self.assertEqual(len(modal.children),2)
        stats=StatisticsService(self.portal,service)
        await stats.show(interaction,self.shop)
        await stats.transactions(interaction,self.shop)
        self.assertTrue(interaction.response.send_message.call_args.kwargs['ephemeral'])

    async def test_log_failure_does_not_undo_trade_and_retries(self):
        """로그 전송 실패는 거래를 유지하고 재시도 시 같은 기록만 전송한다."""
        with self.db:
            self.db.execute('UPDATE shop_events SET delivered_at=1')
        buy_shop(self.db,self.shop,102,self.product,1,10,'logged-sale',self.stamp,self.policy)
        before=self.total()
        error=discord.HTTPException(SimpleNamespace(status=500,reason='검사용 오류'),'실패')
        self.log_channel.send.side_effect=error
        with patch.object(self.module,'db',self.db),patch.object(self.module.time,'time',return_value=self.stamp):
            await self.real_cog.deliver_events()
            await self.real_cog.deliver_events()
        self.assertEqual(self.log_channel.send.await_count,1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0],1)
        self.assertEqual(self.total(),before)
        self.log_channel.send.side_effect=None
        with patch.object(self.module,'db',self.db),patch.object(self.module.time,'time',return_value=self.stamp+61):
            await self.real_cog.deliver_events()
        self.assertEqual(self.log_channel.send.await_count,2)
        self.assertEqual(self.log_channel.send.call_args.kwargs['embed'].title,'🛒 상점 거래 로그')
        fields={field.name for field in self.log_channel.send.call_args.kwargs['embed'].fields}
        self.assertTrue({'구매자','판매자','거래세','판매자 수익'}<=fields)

    async def test_notices_only_new_opted_in_creation_not_purchases(self):
        """일반 거래·이전 비활성 기간 소식을 나중에 공개하지 않는다."""
        self.policy['notifications']={'creation':True,'closure':True}
        with self.db:
            self.db.execute("INSERT INTO settings(key,value) VALUES ('shop.notifications',?)",(json.dumps(self.policy['notifications']),))
        found_shop(self.db,101,'새 공지 상점',None,'public-shop',self.stamp,self.policy)
        with patch.object(self.module,'db',self.db):
            await self.real_cog.deliver_notices()
        self.assertEqual(self.notice_channel.send.await_count,1)
        buy_shop(self.db,self.shop,102,self.product,1,10,'no-public-sale',self.stamp,self.policy)
        with patch.object(self.module,'db',self.db):
            await self.real_cog.deliver_notices()
        self.assertEqual(self.notice_channel.send.await_count,1)
        self.assertIn('새 공지 상점',self.notice_channel.send.call_args.kwargs['embed'].description)
