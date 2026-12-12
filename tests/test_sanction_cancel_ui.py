"""실제 Discord 없이 감형 자동완성과 한 건 취소 콜백을 확인한다."""

import asyncio
import importlib
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,Mock,patch

import test_sanction_cancel


class CancelUITests(unittest.IsolatedAsyncioTestCase):
    """운영 모듈의 DB를 메모리 DB로 대체해 콜백을 실행한다."""

    async def asyncSetUp(self):
        """관리자·대상·기존 몰수 기록과 가짜 응답을 준비한다."""
        self.fixture=test_sanction_cancel.CancelTests();self.fixture.setUp()
        self.db=self.fixture.db;self.interaction=self.fixture.interaction
        self.target=self.fixture.base.target;self.target.display_name='테스트 시민'
        self.interaction.guild.get_member=lambda ident:self.target if ident==2 else None
        self.interaction.guild.fetch_member=AsyncMock(return_value=self.target)
        self.interaction.response=SimpleNamespace(defer=AsyncMock(),is_done=lambda:True)
        self.interaction.followup=SimpleNamespace(send=AsyncMock())
        with patch.dict(sys.modules,{'util.db_setup':SimpleNamespace(db=self.db)}):
            sys.modules.pop('cogs.punishments',None)
            self.module=importlib.import_module('cogs.punishments')
            self.official=importlib.import_module('cogs.official_commands').OfficialCommands
        cogs={'Moderation':SimpleNamespace(lock=asyncio.Lock(),flush_punishment_logs=AsyncMock()),'Economy':SimpleNamespace(lock=asyncio.Lock())}
        self.bot=SimpleNamespace(target_guild=SimpleNamespace(id=11),get_cog=lambda name:cogs.get(name))
        self.cog=self.module.Punishments(self.bot)
        self.ident=self.fixture.base.execute()[0]['action_id']

    async def asyncTearDown(self):
        """테스트 모듈과 메모리 연결을 정리한다."""
        sys.modules.pop('cogs.punishments',None);self.fixture.tearDown()

    async def test_autocomplete_and_single_cancel(self):
        """기록 검색 결과를 선택하면 해당 건만 취소하고 목록에서 제외한다."""
        choices=self.cog.cancel_choices(self.interaction,'테스트 시민')
        self.assertEqual([r.value for r in choices],[str(self.ident)])
        self.assertEqual([r.value for r in self.cog.cancel_choices(self.interaction,f'#{self.ident}')],[str(self.ident)])
        self.assertEqual([r.value for r in self.cog.cancel_choices(self.interaction,f'{self.ident:06d}')],[str(self.ident)])
        await self.cog.cancel_selected(self.interaction,f'  {self.ident:06d}  ')
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],1200)
        self.assertEqual(self.cog.cancel_choices(self.interaction,''),[])
        with self.assertRaises(ValueError):await self.cog.cancel_selected(self.interaction,str(self.ident))

    async def test_hidden_without_authority_and_signature(self):
        """권한 없는 사용자에게 기록을 노출하지 않고 명령 인자가 하나인지 확인한다."""
        self.interaction.user.id=3
        self.assertEqual(self.cog.cancel_choices(self.interaction,''),[])
        self.assertEqual([p.name for p in self.official.reduce.parameters],['처벌'])
        self.assertTrue(self.official.reduce.parameters[0].autocomplete)
        with self.assertRaises(ValueError):await self.cog.cancel_selected(self.interaction,'이름만 입력')

    async def test_life_sentence_search_and_direct_id(self):
        """무기징역 검색과 앞에 0이 붙은 직접 입력으로 해당 형기를 취소한다."""
        ident=self.fixture.action('timeout',901)
        self.db.execute('UPDATE moderation_actions SET timeout_seconds=-1 WHERE id=?',(ident,))
        self.db.execute('INSERT INTO prison_sentences VALUES (?,2,1,NULL)',(ident,))
        self.db.execute('INSERT INTO prison_states VALUES (2,9999)');self.db.commit()
        prison=SimpleNamespace(apply_user=AsyncMock(),remember_error=Mock())
        getter=self.bot.get_cog
        self.bot.get_cog=lambda name:prison if name=='Prison' else getter(name)
        choices=self.cog.cancel_choices(self.interaction,'무기징역')
        self.assertEqual([r.value for r in choices],[str(ident)])
        self.assertIn('무기징역',choices[0].name)
        await self.cog.cancel_selected(self.interaction,f'{ident:06d}')
        self.assertEqual(self.db.execute('SELECT active FROM prison_sentences WHERE action_id=?',(ident,)).fetchone()[0],0)
        prison.apply_user.assert_awaited_once_with(self.interaction.guild,2)


if __name__=='__main__':
    unittest.main()
