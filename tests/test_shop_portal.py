"""새 상점 기반의 자동완성·개인 화면·백업·위치 재검사를 확인한다."""

import asyncio
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock

import test_shops as fixture
from util.shop_backup import archive_enterprise_data
from util.shop_portal import ShopPortal,FoundShopModal,FoundShopConfirm,CloseShopModal
from util.shops import found_shop


def tearDownModule():
    """가짜 서버 검증 후 임시 데이터베이스 폴더를 정리한다."""
    fixture.tearDownModule()


class ShopPortalTests(unittest.IsolatedAsyncioTestCase):
    """코드 입력·외부 접속 없이 새 상점 명세의 기초 흐름을 검사한다."""

    async def asyncSetUp(self):
        """독립 원장과 실제 UI 처리기를 공유하는 가짜 Cog를 만든다."""
        self.case=fixture.ShopTests()
        await self.case.asyncSetUp()
        self.db,self.policy=self.case.db,self.case.policy
        self.cog=SimpleNamespace(require=Mock(),citizen=AsyncMock(),lock=asyncio.Lock(),policy=self.policy,
            error=AsyncMock(),bot=SimpleNamespace(target_guild=SimpleNamespace(id=99)))
        self.portal=ShopPortal(self.cog,self.db)

    async def asyncTearDown(self):
        """각 원장 연결을 닫아 운영 파일과 분리한다."""
        await self.case.asyncTearDown()

    def interaction(self,user=101):
        """개인 응답과 모달 콜백을 확인할 가짜 상호작용이다."""
        return SimpleNamespace(user=SimpleNamespace(id=user,bot=False),guild_id=99,
            response=SimpleNamespace(send_message=AsyncMock(),send_modal=AsyncMock(),defer=AsyncMock(),edit_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))

    async def test_backup_integrity_idempotence_and_tamper_detection(self):
        """기업 자료 백업을 재사용하고 파일 손상 때 원본을 보존한다."""
        with self.db:
            self.db.execute("INSERT INTO companies(id,name,owner_id,department,balance,created_at) VALUES (1,'보관',101,1,777,1)")
        with tempfile.TemporaryDirectory() as directory:
            result=archive_enterprise_data(self.db,directory)
            self.assertEqual(result,archive_enterprise_data(self.db,directory))
            self.assertEqual(len(list(Path(directory).glob('*.sqlite3'))),1)
            copied=sqlite3.connect(result['path'])
            try:
                self.assertEqual(copied.execute('SELECT balance FROM companies').fetchone()[0],777)
                self.assertEqual(copied.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            finally:
                copied.close()
            Path(result['path']).write_bytes(b'broken')
            with self.assertRaises(ValueError):
                archive_enterprise_data(self.db,directory)
            self.assertEqual(self.db.execute('SELECT balance FROM companies').fetchone()[0],777)

    async def test_modal_confirmation_charges_once_and_is_private(self):
        """신설 양식에 ID가 없고 확인 버튼 재실행도 한 번만 결제한다."""
        interaction=self.interaction()
        await self.portal.open_found(interaction)
        modal=interaction.response.send_modal.call_args.args[0]
        self.assertIsInstance(modal,FoundShopModal)
        self.assertEqual(len(modal.children),2)
        view=FoundShopConfirm(self.portal,101,'새 베이커리','신선한 빵',1,500)
        for unused in range(2):
            await view.confirm(interaction)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM shops').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],9500)
        kwargs=interaction.followup.send.call_args.kwargs
        self.assertTrue(kwargs['ephemeral'])
        self.assertNotIn('ID',kwargs['embed'].description)
        self.assertLess(len(kwargs['embed']),6000)

    async def test_travel_and_changed_location_reject_found(self):
        """이동 중 신설과 확인 후 위치 변경은 자금을 차감하지 않는다."""
        with self.db:
            self.db.execute("INSERT INTO transport_types(name,speed) VALUES ('검사용 이동',1)")
        transport=self.db.execute('SELECT id FROM transport_types LIMIT 1').fetchone()[0]
        with self.db:
            self.db.execute('INSERT INTO travel(user_id,departure,destination,transport_id,price,started_at,arrival_at) VALUES (101,1,2,?,0,1,100)',(transport,))
        with self.assertRaises(ValueError):
            found_shop(self.db,101,'이동 중 상점',None,'moving',1,self.policy)
        with self.db:
            self.db.execute('DELETE FROM travel WHERE user_id=101')
            self.db.execute('UPDATE citizens SET department=2 WHERE user_id=101')
        with self.assertRaises(ValueError):
            await FoundShopConfirm(self.portal,101,'바뀐 위치','',1,500).confirm(self.interaction())
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],10000)

    async def test_autocomplete_prioritizes_region_and_limits_owner(self):
        """같은 지역 우선·본인 소유 한정·표시 이름/내부 값 분리를 확인한다."""
        local=self.case.shop('중앙 빵집')
        other=self.case.shop('아르덴 빵집',103)
        choices=await self.portal.autocomplete(self.interaction(),'빵집')
        self.assertEqual(choices[0].value,str(local))
        self.assertIn('|',choices[0].name)
        owned=await self.portal.autocomplete(self.interaction(),'빵집',True)
        self.assertEqual([c.value for c in owned],[str(local)])
        self.assertNotIn(str(other),[c.value for c in owned])

    async def test_dashboard_owner_privacy_and_same_message_search(self):
        """점주 외 관리 차단과 검색 페이지의 메시지 수정을 확인한다."""
        shop=self.case.shop()
        interaction=self.interaction()
        await self.portal.manage(interaction,str(shop))
        self.assertTrue(interaction.response.send_message.call_args.kwargs['ephemeral'])
        with self.assertRaises(ValueError):
            await self.portal.manage(self.interaction(102),str(shop))
        await self.portal.search(interaction,edit=True)
        interaction.response.edit_message.assert_awaited_once()
        self.assertEqual(len(CloseShopModal(self.portal,shop).children),1)
        self.assertFalse(await interaction.response.send_message.call_args.kwargs['view'].interaction_check(self.interaction(102)))

    async def test_closure_requires_exact_name_and_preserves_record(self):
        """다른 이름이면 폐점을 거부하고 정확한 이름일 때 기록을 보존한다."""
        shop=self.case.shop()
        interaction=self.interaction()
        modal=CloseShopModal(self.portal,shop)
        modal.name='잘못된 이름'
        with self.assertRaises(ValueError):
            await modal.on_submit(interaction)
        self.assertEqual(self.db.execute('SELECT status FROM shops WHERE id=?',(shop,)).fetchone()[0],'active')
        modal.name='검사 상점'
        await modal.on_submit(interaction)
        self.assertEqual(self.db.execute('SELECT status FROM shops WHERE id=?',(shop,)).fetchone()[0],'closed')
