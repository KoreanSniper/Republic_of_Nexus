"""실제 서버 대신 가짜 Discord 객체로 몰수 확인과 취소를 실행한다."""

import asyncio
import importlib
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,patch

import test_confiscation


class ConfirmationTests(unittest.IsolatedAsyncioTestCase):
    """제재 확인 화면의 콜백과 관리 채널 제한을 검사한다."""

    async def asyncSetUp(self):
        """운영 DB 모듈을 대체하여 실제 콜백과 메모리 원장을 연결한다."""
        self.fixture=test_confiscation.ConfiscationTests();self.fixture.setUp()
        with patch.dict(sys.modules,{'util.db_setup':SimpleNamespace(db=self.fixture.db)}):
            sys.modules.pop('cogs.fines',None)
            self.module=importlib.import_module('cogs.fines')
        self.fixture.target.send=AsyncMock()
        self.fixture.guild.fetch_member=AsyncMock(return_value=self.fixture.target)
        self.fixture.actor.bot=False
        self.interaction=self.fixture.interaction
        self.interaction.response=SimpleNamespace(defer=AsyncMock(),edit_message=AsyncMock())
        self.interaction.edit_original_response=AsyncMock()
        self.cog=SimpleNamespace(economy=SimpleNamespace(lock=asyncio.Lock(),catch_up=AsyncMock()),
            punishments=SimpleNamespace(lock=asyncio.Lock(),flush_logs=AsyncMock()),
            bot=SimpleNamespace(target_guild=SimpleNamespace(id=11),public_config={'ADMIN_COMMAND_CHANNEL_ID':'22'}))

    async def asyncTearDown(self):
        """테스트에서 만든 모듈 참조와 DB를 정리한다."""
        sys.modules.pop('cogs.fines',None);self.fixture.tearDown()

    def view(self):
        """동일한 최초 명령 번호와 확인 잔액을 가진 확인창을 만든다."""
        return self.module.ConfiscationConfirmation(self.cog,1,2,1200,'규정 위반',900)

    async def test_confirm_once_and_cancel(self):
        """취소에는 출금이 없고 중복 확인창에도 몰수와 DM은 한 번만 실행된다."""
        cancel=self.view();await cancel.cancel.callback(self.interaction)
        self.assertEqual(self.fixture.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],1200)
        first=self.view();self.assertTrue(await first.interaction_check(self.interaction))
        await first.confirm.callback(self.interaction)
        await self.view().confirm.callback(self.interaction)
        self.fixture.target.send.assert_awaited_once()
        self.assertEqual(self.fixture.db.execute('SELECT count(*) FROM transactions').fetchone()[0],1)
        with self.assertRaises(ValueError):await first.confirm.callback(self.interaction)

    async def test_management_channel_and_actor(self):
        """다른 채널의 관리자는 허용하되 남의 몰수 확인창은 조작하지 못한다."""
        view=self.view();self.interaction.channel_id=999
        self.assertTrue(await view.interaction_check(self.interaction))
        self.interaction.channel_id=22;view.actor=3
        with self.assertRaises(ValueError):await view.interaction_check(self.interaction)


if __name__=='__main__':
    unittest.main()
