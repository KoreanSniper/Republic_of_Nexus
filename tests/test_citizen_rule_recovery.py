"""임시 DB와 가짜 Discord로 시민 복구 및 규칙 클릭 오류를 확인한다."""

import asyncio
import importlib
import sqlite3
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    """실제 봇·계좌·환경 파일에 접근하지 않고 변경한 콜백만 실행한다."""

    async def asyncSetUp(self):
        """최소 시민·거주지 테이블과 가짜 봇을 만든다."""
        self.db=sqlite3.connect(':memory:')
        self.db.row_factory=sqlite3.Row
        self.db.executescript('''CREATE TABLE citizens(user_id INTEGER PRIMARY KEY,department INTEGER,balance INTEGER);
            CREATE TABLE residence_registrations(user_id INTEGER PRIMARY KEY,department INTEGER);
            CREATE TABLE travel(user_id INTEGER PRIMARY KEY);''')
        self.module_names=('cogs.citizens','util.rule')
        self.old_modules={name:sys.modules.get(name) for name in self.module_names}
        with patch.dict(sys.modules,{'util.db_setup':SimpleNamespace(db=self.db,cursor=self.db.cursor())}):
            for name in self.module_names:
                sys.modules.pop(name,None)
            self.citizens=importlib.import_module('cogs.citizens')
            self.rules=importlib.import_module('util.rule')
        self.guild=SimpleNamespace(id=1)
        self.member=SimpleNamespace(id=2,bot=False,guild=self.guild,roles=[SimpleNamespace(id=10)])
        self.guild.fetch_member=AsyncMock(return_value=self.member)
        self.civic=SimpleNamespace(lock=asyncio.Lock(),grant=AsyncMock())
        cogs={'Economy':SimpleNamespace(lock=asyncio.Lock()),'CivicServices':self.civic}
        self.bot=SimpleNamespace(target_guild=SimpleNamespace(id=1),citizen_role_id=10,get_cog=cogs.get)

    async def asyncTearDown(self):
        """임시 DB와 모듈 대체를 정리한다."""
        self.db.close()
        for name,old in self.old_modules.items():
            if old is None:
                sys.modules.pop(name,None)
            else:
                sys.modules[name]=old

    async def test_role_without_registration_does_not_retry_grant(self):
        """시민 역할만 가진 미등록 이용자는 오류 없이 거주지 등록을 기다린다."""
        cog=self.citizens.Citizens(self.bot)
        await cog.synchronize(self.member)
        await cog.synchronize(self.member)
        self.civic.grant.assert_not_awaited()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM citizens').fetchone()[0],0)

    async def test_registered_region_allows_recovery(self):
        """거주지를 먼저 등록했다면 기존 시민권 처리기로 연결한다."""
        self.db.execute('INSERT INTO residence_registrations VALUES (2,4)')
        self.db.commit()
        with patch.object(self.citizens,'execution_pending',return_value=False),patch.object(self.citizens,'has_active_prison_sentence',return_value=False):
            await self.citizens.Citizens(self.bot).synchronize(self.member)
        self.civic.grant.assert_awaited_once_with(self.member)

    async def test_existing_citizen_does_not_require_registration_again(self):
        """기존 시민은 별도 최초 거주지 기록이 없어도 원래 계좌로 복구한다."""
        self.db.execute('INSERT INTO citizens VALUES (2,4,777)')
        self.db.commit()
        with patch.object(self.citizens,'execution_pending',return_value=False),patch.object(self.citizens,'has_active_prison_sentence',return_value=False):
            await self.citizens.Citizens(self.bot).synchronize(self.member)
        self.civic.grant.assert_awaited_once()
        self.assertEqual(tuple(self.db.execute('SELECT department,balance FROM citizens').fetchone()),(4,777))

    def interaction(self):
        """응답과 원본 메시지 수정을 분리한 버튼 클릭을 만든다."""
        return SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()),
            edit_original_response=AsyncMock(),message=SimpleNamespace(embeds=[SimpleNamespace(footer=SimpleNamespace(text='Nexus | 1/2'))],
            attachments=[SimpleNamespace(filename='leader.png')]))

    async def test_rules_acknowledge_before_lookup_and_reuse_image(self):
        """조회 전에 응답하고 기존 이미지를 다시 업로드하지 않는다."""
        click=self.interaction()
        file=Mock()
        def pages(cursor):
            """DB 조회에 들어오기 전에 클릭이 확인됐는지 검사한다."""
            click.response.defer.assert_awaited_once()
            return [('첫 페이지','본문'),('마지막 페이지','본문')]
        with patch.object(self.rules,'rules_pages',side_effect=pages),patch.object(self.rules,'create_rules_embed',return_value=(discord.Embed(title='다음'),file)):
            await self.rules.RulesView(self.db.cursor()).change_page(click,1)
        click.edit_original_response.assert_awaited_once()
        self.assertNotIn('attachments',click.edit_original_response.call_args.kwargs)
        file.close.assert_called_once()

    async def test_expired_interaction_stops_before_lookup(self):
        """10062 만료 요청은 DB·파일 처리나 재응답을 반복하지 않는다."""
        click=self.interaction()
        click.response.defer.side_effect=discord.NotFound(SimpleNamespace(status=404,reason='Not Found'),{'code':10062,'message':'Unknown interaction'})
        with patch.object(self.rules,'rules_pages') as pages:
            await self.rules.RulesView(self.db.cursor()).change_page(click,-1)
        pages.assert_not_called()
        click.edit_original_response.assert_not_awaited()


if __name__=='__main__':
    unittest.main()
