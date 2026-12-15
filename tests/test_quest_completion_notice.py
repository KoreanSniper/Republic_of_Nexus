"""완료 직후에만 나타나는 퀘스트 보상 안내를 가짜 상호작용으로 확인한다."""

import json
import sqlite3
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock

from cogs.content import PersonalContent


class QuestCompletionNoticeTests(unittest.IsolatedAsyncioTestCase):
    """실제 재산과 서버를 변경하지 않고 한 번 표시되는 결과만 확인한다."""

    async def asyncSetUp(self):
        """완료 결과와 지급 원장만 있는 메모리 DB를 준비한다."""
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        self.db.executescript('''CREATE TABLE content_rewards(request_key TEXT,user_id INTEGER,reward TEXT);
            CREATE TABLE citizen_quests(id TEXT,user_id INTEGER,quest_id TEXT,status TEXT,accepted_at INTEGER);
            CREATE TABLE regional_quests(id TEXT,definition TEXT,deadline INTEGER);''')
        self.service=NS(db=self.db,process_events=Mock(),close_quest=Mock(return_value='DONE'))
        self.cog=NS(service=self.service,bot=NS(get_cog=lambda name:None),require=Mock())
        self.panel=PersonalContent(self.cog,1,'active')
        self.panel.entries=[dict(key='run-1',name='우체국의 부탁')];self.panel.selected=0
        self.interaction=NS(user=NS(id=1),response=NS(defer=AsyncMock()),edit_original_response=AsyncMock())

    async def asyncTearDown(self):
        """개인 화면과 임시 DB만 정리한다."""
        self.panel.stop();self.db.close()

    async def test_notice_once_then_refresh_and_reopen_clear_it(self):
        """보상 지급 안내가 완료 직후에만 있고 새로고침·재열람에는 남지 않는다."""
        self.db.execute('INSERT INTO content_rewards VALUES (?,?,?)',('quest:run-1',1,json.dumps({'nex':30})))
        self.db.commit()
        await self.panel.perform(self.interaction,'complete')
        first=self.interaction.edit_original_response.call_args.kwargs['embed']
        self.assertEqual(first.title,'내 퀘스트')
        self.assertIn('30 Nex',first.fields[0].value)
        self.assertIn('지급했습니다',first.fields[0].value)
        await self.panel.perform(self.interaction,'refresh')
        self.assertFalse(self.interaction.edit_original_response.call_args.kwargs['embed'].fields)
        reopened=PersonalContent(self.cog,1,'active')
        self.assertFalse(reopened.render().fields)
        reopened.stop()
        self.service.close_quest.assert_called_once()

    async def test_expired_quest_does_not_claim_reward_was_paid(self):
        """기한 종료 결과에는 보상 지급 완료 문구를 표시하지 않는다."""
        self.service.close_quest.return_value='EXPIRED'
        await self.panel.perform(self.interaction,'complete')
        self.assertFalse(self.interaction.edit_original_response.call_args.kwargs['embed'].fields)

    async def test_quest_without_reward_does_not_claim_payment(self):
        """별도 보상이 없는 의뢰는 완료 사실과 보상 없음만 안내한다."""
        await self.panel.perform(self.interaction,'complete')
        embed=self.interaction.edit_original_response.call_args.kwargs['embed']
        self.assertIn('별도 지급 보상은 없습니다',embed.fields[0].value)
        self.assertNotIn('지급했습니다',embed.fields[0].value)
