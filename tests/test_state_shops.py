"""국영 역할 상점의 월별 목록·영구 메뉴·중복 패널을 임시 DB로 검증한다."""

import copy
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch

import discord
import test_basics as fixture
from util.economy import KST
from util.state_shops import default_catalog,validate_catalog,products,next_rotation,period_key,migrate_state_shops,activate_month
from cogs.state_shops import StateShops


def tearDownModule():
    """운영 자료 대신 사용한 템플릿 연결과 임시 폴더를 정리한다."""
    fixture.tearDownModule()


class StateShopTests(unittest.IsolatedAsyncioTestCase):
    """실제 Discord나 경제 변경 없이 공개 패널과 개인 상품 목록을 확인한다."""

    async def asyncSetUp(self):
        """국가 원장 복사본과 미설정 상품·채널 두 개를 준비한다."""
        self.db=sqlite3.connect(':memory:')
        self.db.row_factory=sqlite3.Row
        self.db.executescript(fixture.SCHEMA)
        self.folder=tempfile.TemporaryDirectory()
        self.path=Path(self.folder.name)/'state_shops.json'
        self.config=default_catalog('2026-12')
        self.path.write_text(json.dumps(self.config,ensure_ascii=False),encoding='utf-8')
        self.bot=SimpleNamespace(public_config={'STATE_SHOP_CONFIG_PATH':str(self.path),'STATE_SHOP_CHANNEL_1_ID':'88','STATE_SHOP_CHANNEL_2_ID':'89'},
            target_guild=SimpleNamespace(id=99),user=SimpleNamespace(id=999),add_view=Mock(),get_cog=Mock())
        self.cog=StateShops(self.bot)
        self.db_patch=patch('cogs.state_shops.db',self.db)
        self.db_patch.start()
        await self.cog.cog_load()
        self.stamp=int(datetime(2027,2,28,23,59,59,tzinfo=KST).timestamp())

    async def asyncTearDown(self):
        """테스트 작업자와 연결·설정 파일만 정리한다."""
        self.cog.cog_unload()
        self.db_patch.stop()
        self.db.close()
        self.folder.cleanup()

    async def test_nine_common_and_forty_exclusive_products(self):
        """공통 상품 아홉 개와 각 지역 네 개가 독립적으로 조회된다."""
        validate_catalog(self.config)
        fixed=products(self.config,1,'fixed',self.stamp)
        self.assertEqual(len(fixed),9)
        self.assertEqual(fixed,products(self.config,10,'fixed',self.stamp))
        all_items=[item for region in range(1,11) for item in products(self.config,region,'limited',self.stamp)]
        self.assertEqual(len(all_items),40)
        self.assertEqual(len({item['id'] for item in all_items}),40)
        self.assertEqual(len({view.children[0].custom_id for view in self.cog.views.values()}),10)
        self.assertEqual(self.bot.add_view.call_count,10)
        self.assertTrue(all(view.is_persistent() for view in self.cog.views.values()))

    async def test_catalog_validation_rejects_wrong_count_and_shared_roles(self):
        """수량 오류·지역 역할 중복·음수/소수 가격을 설정 단계에서 거부한다."""
        for mutate in ('count','shared','negative','fraction'):
            config=copy.deepcopy(self.config)
            if mutate=='count':
                config['monthly_products']['2026-12']['1'].pop()
            elif mutate=='shared':
                config['monthly_products']['2026-12']['1'][0]['role_id']='123'
                config['monthly_products']['2026-12']['2'][0]['role_id']='123'
            else:
                config['fixed_products'][0]['price']=-1 if mutate=='negative' else 1.5
            with self.assertRaises(ValueError):
                validate_catalog(config)

    async def test_three_month_rotation_and_missing_period(self):
        """한국 시간 삼 개월 경계에서 새 기간 목록으로 바뀌고 과거 상품은 이월하지 않는다."""
        boundary=self.stamp+1
        self.assertEqual(next_rotation(self.config,self.stamp),boundary)
        self.assertEqual(period_key(self.config,boundary),'2027-03')
        before=products(self.config,1,'limited',self.stamp)
        after=products(self.config,1,'limited',boundary)
        self.assertTrue(set(i['id'] for i in before).isdisjoint(i['id'] for i in after))
        self.assertEqual(len(after),4)
        self.assertTrue(all(not i['role_id'] for i in after))
        self.assertIn('등록을 기다리고',self.cog.list_embed(1,'limited',boundary).description)
        configured=default_catalog('2027-03')['monthly_products']['2027-03']
        configured['1'][0].update(name='새해 지역 상품',role_id='123',price=100)
        self.config['monthly_products']['2027-03']=configured
        validate_catalog(self.config)
        self.assertEqual(products(self.config,1,'limited',boundary)[0]['name'],'새해 지역 상품')

    async def test_month_record_is_idempotent_and_preserves_old_data(self):
        """월 교체는 한 번 기록하고 기존 시민/상점/역할 자료를 수정하지 않는다."""
        old=self.db.total_changes
        self.assertTrue(activate_month(self.db,self.stamp,self.config))
        self.assertFalse(activate_month(self.db,self.stamp,self.config))
        self.assertTrue(activate_month(self.db,self.stamp+1,self.config))
        self.assertEqual(self.db.total_changes-old,2)
        migrate_state_shops(self.db)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM state_shop_months').fetchone()[0],2)

    async def test_select_is_private_and_checks_channel(self):
        """같은 공용 패널에서 분류를 선택해도 사용자에게만 목록을 전송한다."""
        interaction=SimpleNamespace(guild_id=99,channel_id=88,user=SimpleNamespace(id=101,bot=False),data={'values':['limited']},
            response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.views[1].selected(interaction)
        kwargs=interaction.followup.send.call_args.kwargs
        self.assertTrue(kwargs['ephemeral'])
        self.assertEqual(len(kwargs['embed'].fields),4)
        self.assertIn('Nexus',kwargs['embed'].title)
        self.assertFalse(kwargs['allowed_mentions'].roles)
        interaction.channel_id=89
        with self.assertRaises(ValueError):
            await self.cog.views[1].selected(interaction)

    async def test_existing_panel_reused_after_restart_and_month_change(self):
        """기존 패널 ID를 재사용하고 현재 월로 바로 복구하며 같은 달 반복 편집을 피한다."""
        messages={}
        channels={}
        for ident in (88,89):
            channel=Mock(spec=discord.TextChannel)
            channel.guild=SimpleNamespace(id=99)
            async def history(limit=None):
                """최초 생성 전 채널에는 패널이 없음을 재현한다."""
                if False:
                    yield None
            async def send(channel_id=ident,**kwargs):
                """새 패널을 가짜 Discord 메시지 저장소에 보관한다."""
                message=SimpleNamespace(id=channel_id+1000,author=SimpleNamespace(id=999),edit=AsyncMock())
                messages[channel_id]=message
                return message
            async def fetch(message_id,channel_id=ident):
                """재시작 후 기존 패널을 ID로 조회한다."""
                return messages[channel_id]
            channel.history=history
            channel.send=AsyncMock(side_effect=send)
            channel.fetch_message=AsyncMock(side_effect=fetch)
            channels[ident]=channel
        self.bot.get_channel=channels.get
        await self.cog.refresh_panels(self.stamp)
        await self.cog.refresh_panels(self.stamp)
        for channel in channels.values():
            channel.send.assert_awaited_once()
        restored=StateShops(self.bot)
        await restored.cog_load()
        try:
            await restored.refresh_panels(self.stamp+1)
            for message in messages.values():
                message.edit.assert_awaited_once()
                self.assertIn('2027-03',message.edit.call_args.kwargs['embed'].fields[1].value)
            for channel in channels.values():
                channel.send.assert_awaited_once()
        finally:
            restored.cog_unload()

    async def test_duplicate_channel_configuration_rejected(self):
        """한 채널에 두 지역 상점을 만들도록 설정하면 기동 단계에서 거부한다."""
        self.bot.public_config['STATE_SHOP_CHANNEL_2_ID']='88'
        cog=StateShops(self.bot)
        try:
            with self.assertRaises(ValueError):
                await cog.cog_load()
        finally:
            cog.cog_unload()

    async def test_menu_labels_and_unconfigured_goods_are_honest(self):
        """요청한 두 분류와 미설정 상태를 Discord 기본 한도 안에서 표시한다."""
        embed=self.cog.panel_embed(1,self.stamp)
        self.assertLess(len(embed),6000)
        self.assertEqual([o.value for o in self.cog.views[1].children[0].options],['fixed','limited'])
        listing=self.cog.list_embed(1,'fixed',self.stamp)
        self.assertEqual(len(listing.fields),9)
        self.assertTrue(all('설정 대기' in field.value for field in listing.fields))
