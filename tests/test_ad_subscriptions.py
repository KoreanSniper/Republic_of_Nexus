"""실제 서버·계좌를 변경하지 않고 광고 일일 결제와 삭제 권한을 확인한다."""

from datetime import datetime
import importlib.util
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import discord

from cogs.advertising_ui import AdvertisementView,InquiryView,inquiry_embed
from util.ad_subscriptions import AdSubscriptions,migrate_advertising
from util.economy import next_midnight


def fixture():
    """자금 이동과 감사 로그에 필요한 원장만 메모리에 만든다."""
    db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
    db.executescript('''CREATE TABLE citizens(user_id INTEGER PRIMARY KEY,balance INTEGER,is_active INTEGER);
        INSERT INTO citizens VALUES (1,300,1),(2,300,1);
        CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE transactions(id INTEGER PRIMARY KEY,sender_id,receiver_id,amount,tax,transaction_type,description,
            created_at,source_account,destination_account,effective_at,request_key TEXT UNIQUE);
        CREATE TABLE admin_logs(id INTEGER PRIMARY KEY,admin_id,target_id,action,details,created_at);''')
    migrate_advertising(db)
    return db


class AdvertisingPaymentsTests(unittest.TestCase):
    """요금제 최초 결제·오프라인 정산·중복 방지를 확인한다."""

    def setUp(self):
        """KST 오후의 신청 시각과 독립 원장을 준비한다."""
        self.db=fixture();self.service=AdSubscriptions(self.db)
        self.now=int(datetime(2026,12,16,15,tzinfo=ZoneInfo('Asia/Seoul')).timestamp())

    def tearDown(self):
        """시험 원장만 닫는다."""
        self.db.close()

    def purchase(self):
        """고정된 가상 광고를 하루 50 Nex로 신청한다."""
        return self.service.purchase('sample',1,'게임 홍보 https://example.org',50,self.now)

    def test_purchase_repeat_and_activation(self):
        """버튼 연타에도 최초 한 번만 결제하고 게시 완료 후 갱신을 예약한다."""
        self.purchase();self.purchase()
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0],250)
        self.assertIsNone(self.service.get('sample')['next_due'])
        row=self.service.activate('sample',10,20,self.now)
        self.assertEqual(row['next_due'],next_midnight(self.now))
        self.assertEqual(self.db.execute('SELECT count(*) FROM advertising_payments').fetchone()[0],1)

    def test_insufficient_and_stale_quote_rollback(self):
        """부족한 잔액·변경된 가격에는 계약·결제를 남기지 않는다."""
        with self.assertRaises(ValueError):self.service.purchase('old',1,'광고',49,self.now)
        self.db.execute('UPDATE citizens SET balance=20 WHERE user_id=1');self.db.commit()
        with self.assertRaises(ValueError):self.purchase()
        self.assertEqual(self.db.execute('SELECT count(*) FROM advertising_subscriptions').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM transactions').fetchone()[0],0)

    def test_offline_settlement_once_and_exhaustion(self):
        """오프라인 자정을 소급 결제하며 부족한 첫 날짜에서 멈추고 중복 청구하지 않는다."""
        self.purchase();self.service.activate('sample',10,20,self.now)
        first=next_midnight(self.now)
        self.service.settle(first+10*86400)
        self.service.settle(first+10*86400)
        self.assertEqual(self.service.get('sample')['state'],'STOPPED')
        self.assertEqual(self.service.get('sample')['reason'],'잔액 부족')
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM advertising_payments').fetchone()[0],6)

    def test_cancel_owner_or_admin_and_no_later_charge(self):
        """타인 삭제는 거부하고 신청자·관리자의 삭제 후에는 일일 요금을 청구하지 않는다."""
        self.purchase();self.service.activate('sample',10,20,self.now)
        with self.assertRaises(ValueError):self.service.cancel('sample',2,self.now)
        self.service.cancel('sample',2,self.now,admin=True)
        self.service.settle(self.now+3*86400)
        self.assertEqual(self.service.get('sample')['state'],'STOPPED')
        self.assertEqual(self.db.execute('SELECT count(*) FROM transactions').fetchone()[0],1)

    def test_migration_and_unpublished_wait(self):
        """반복 마이그레이션과 게시 지연은 기존 잔액이나 추가 요금을 바꾸지 않는다."""
        self.purchase();migrate_advertising(self.db)
        self.service.settle(self.now+30*86400)
        self.assertEqual(self.db.execute('SELECT count(*) FROM transactions').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],300)


class AdvertisingUITests(unittest.IsolatedAsyncioTestCase):
    """텍스트 채널 재사용·영구 버튼·삭제 권한을 가짜 Discord로 확인한다."""

    async def asyncSetUp(self):
        """운영 DB 모듈 대신 메모리 DB를 주입해 광고 Cog를 가져온다."""
        self.db=fixture()
        path=Path(__file__).resolve().parents[1]/'cogs/advertising.py'
        spec=importlib.util.spec_from_file_location('advertising_test_module',path)
        module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{'util.db_setup':NS(db=self.db)}):spec.loader.exec_module(module)
        self.module=module
        self.bot=NS(target_guild=NS(id=99),user=NS(id=9),public_config={'ELECTION_ADVERTISING_CATEGORY_ID':'8'},
                    get_cog=lambda name:NS(lock=__import__('asyncio').Lock()),add_view=MagicMock())
        self.cog=module.Advertising(self.bot)
        self.row=self.cog.subscriptions.purchase('sample',1,'테스트 광고',50,100)
        self.cog.subscriptions.activate('sample',10,20,100)
        member=NS(id=2,guild_permissions=NS(administrator=False))
        self.guild=NS(id=99,owner_id=5,fetch_member=AsyncMock(return_value=member))
        self.interaction=NS(user=NS(id=2),guild=self.guild,guild_id=99,channel_id=10,
            response=NS(defer=AsyncMock()),followup=NS(send=AsyncMock()))

    async def asyncTearDown(self):
        """가짜 광고 원장만 닫는다."""
        self.db.close()

    async def test_delete_rechecks_current_admin(self):
        """삭제 시 최신 관리자 권한을 다시 확인하며 일반 타인은 거부한다."""
        view=AdvertisementView(self.cog,'sample')
        with self.assertRaises(ValueError):await view.delete(self.interaction)
        self.assertEqual(self.cog.subscriptions.get('sample')['state'],'ACTIVE')
        self.guild.fetch_member.return_value.guild_permissions.administrator=True
        self.cog.remove_subscription_channel=AsyncMock()
        await view.delete(self.interaction)
        self.assertEqual(self.cog.subscriptions.get('sample')['state'],'STOPPED')
        self.cog.remove_subscription_channel.assert_awaited_once()
        self.assertTrue(view.is_persistent())

    async def test_owner_delete_without_admin(self):
        """신청자는 관리자 권한이 없어도 자신의 광고를 삭제한다."""
        self.guild.fetch_member.return_value.id=1;self.interaction.user.id=1
        self.cog.remove_subscription_channel=AsyncMock()
        await AdvertisementView(self.cog,'sample').delete(self.interaction)
        self.cog.remove_subscription_channel.assert_awaited_once()

    async def test_existing_text_board_reused(self):
        """기존 텍스트 광고는 채널이나 메시지를 새로 생성하지 않는다."""
        category=MagicMock(spec=discord.CategoryChannel);category.id=8
        channel=MagicMock(spec=discord.TextChannel);channel.id=10;channel.category_id=8
        channel.overwrites_for.return_value=discord.PermissionOverwrite(view_channel=True,send_messages=False,create_public_threads=False,create_private_threads=False)
        channel.send=AsyncMock();channel.set_permissions=AsyncMock()
        message=NS(edit=AsyncMock())
        self.guild.get_channel=lambda ident:category if ident==8 else channel
        self.guild.default_role=object();self.guild.create_text_channel=AsyncMock()
        with patch.object(self.module,'find_existing_message',AsyncMock(return_value=message)):
            result=await self.cog.text_board(self.guild,'subscription:sample','광고',inquiry_embed(),10)
        self.assertIs(result[0],channel)
        self.guild.create_text_channel.assert_not_awaited();channel.send.assert_not_awaited()
        message.edit.assert_awaited_once()

    async def test_panel_view_and_embed(self):
        """일일 금액·금지 광고 안내·영구 신청 버튼이 구성된다."""
        embed=inquiry_embed()
        self.assertIn('50',embed.fields[0].value)
        self.assertIn('로벅스',embed.description)
        self.assertTrue(embed.description.startswith('# ⛔ 절대 채팅 금지'))
        self.assertIn('즉시 처형(서버 차단)',embed.description)
        self.assertIn('버튼·모달 이용은 제재 대상이 아닙니다.',embed.description)
        self.assertEqual(embed.colour.value,0xED4245)
        self.assertTrue(InquiryView(self.cog).is_persistent())

    async def test_offline_deleted_channel_not_charged(self):
        """오프라인 중 삭제된 광고는 밀린 일일 요금을 청구하지 않는다."""
        self.guild.get_channel=lambda ident:None
        self.guild.fetch_channel=AsyncMock(side_effect=discord.NotFound(NS(status=404,reason='없음'),'없음'))
        await self.cog.subscription_boards(self.guild,100+10*86400)
        self.assertEqual(self.cog.subscriptions.get('sample')['state'],'STOPPED')
        self.assertEqual(self.db.execute('SELECT count(*) FROM transactions').fetchone()[0],1)
