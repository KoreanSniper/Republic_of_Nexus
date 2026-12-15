"""운영 DB·토큰·서버 없이 튜토리얼 진행과 실제 경제·이동 연결을 확인한다."""

import asyncio
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from util.content import ContentService
from util.content_schema import STATEMENTS
from util.content_events import install_sources
from util.civic_runtime import migrate_civic
from util.economy import midnight
from util.moderation import transaction
from util.transport import start_trip, finish_trip
from util.tutorial import TutorialService, migrate_tutorial, BLOCKED
from util.work import WorkService, migrate_work


class TutorialTests(unittest.TestCase):
    """각 단계 실제 기록·전용 교통비·최초 보상의 원자성을 확인한다."""

    def setUp(self):
        """기존 기능과 같은 열을 가진 메모리 DB만 준비한다."""
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            CREATE TABLE citizens(user_id INTEGER PRIMARY KEY,balance INTEGER CHECK(balance>=0),is_active INTEGER,
                department INTEGER,registered_department INTEGER,registered_department_source TEXT);
            INSERT INTO citizens VALUES(1,0,1,1,1,'test'); INSERT INTO citizens VALUES(2,0,1,1,1,'test');
            CREATE TABLE departments(id INTEGER PRIMARY KEY,name TEXT,category_id INTEGER,role_id INTEGER);
            INSERT INTO departments VALUES(1,'Nexus',100,10); INSERT INTO departments VALUES(2,'Arden',200,20);
            CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT,description TEXT);
            INSERT INTO settings VALUES('finance.mode','mint_burn','');
            CREATE TABLE transactions(id INTEGER PRIMARY KEY,sender_id INTEGER,receiver_id INTEGER,amount INTEGER,tax INTEGER,
                transaction_type TEXT,description TEXT,created_at INTEGER,source_account TEXT,destination_account TEXT,
                effective_at INTEGER,request_key TEXT UNIQUE);
            CREATE TABLE economy_requests(request_key TEXT PRIMARY KEY,operation TEXT,actor_id INTEGER,signature TEXT,result TEXT,created_at INTEGER);
            CREATE TABLE transport_types(id INTEGER PRIMARY KEY,name TEXT,is_active INTEGER DEFAULT 1);
            INSERT INTO transport_types VALUES(1,'비행기',1); INSERT INTO transport_types VALUES(2,'택시',1);
            CREATE TABLE travel(user_id INTEGER PRIMARY KEY,departure INTEGER,destination INTEGER,transport_id INTEGER,
                price INTEGER,started_at INTEGER,arrival_at INTEGER);
            CREATE TABLE travel_history(id INTEGER PRIMARY KEY,user_id INTEGER,departure INTEGER,destination INTEGER,
                transport_id INTEGER,price INTEGER,started_at INTEGER,arrival_at INTEGER,status TEXT,completed_at INTEGER);
            CREATE TABLE citizen_residence_history(user_id INTEGER,effective_at INTEGER,department INTEGER,source TEXT,
                PRIMARY KEY(user_id,effective_at));
            CREATE TABLE attendance_records(user_id INTEGER,day INTEGER);
        ''')
        migrate_civic(self.db)
        migrate_work(self.db)
        migrate_tutorial(self.db)
        with self.db:
            self.db.execute('ALTER TABLE citizens ADD COLUMN joined_at INTEGER DEFAULT 0')
            for sql in STATEMENTS:
                self.db.execute(sql)
            self.db.executemany('INSERT INTO transport_services(id,departure,destination,transport_id,price,duration_seconds) VALUES (?,?,?,?,?,?)',
                [(1,1,2,1,50,5), (2,2,1,1,50,5), (3,1,2,2,30,5)])
        self.service = TutorialService(self.db)
        self.content = ContentService(self.db)
        self.content.sync_definitions()
        install_sources(self.db)
        self.now = 1800000000
        self.row = self.service.start(1, self.now)

    def tearDown(self):
        """메모리 DB만 닫는다."""
        self.db.close()

    def advance(self, action='next', now=None):
        """최신 판본의 다음·이전·종료 버튼을 요청한다."""
        row = self.service.get(1)
        return self.service.navigate(1, action, row['session_id'], row['page'], now or self.now + 100)

    def stage(self, stage):
        """해당 테스트의 진입 단계만 지정하고 실제 결과를 별도로 만든다."""
        with self.db:
            self.db.execute('UPDATE tutorial_progress SET stage=?,page=? WHERE user_id=1', (stage,stage))

    def take_quest(self):
        """기존 수락 엔진으로 개인 실습 의뢰를 선택한다."""
        self.stage(4)
        self.service.ensure_quest(1, self.now + 1)
        item = self.service.candidates(self.db.cursor(), 1, self.now + 1)[0]
        run = self.content.accept(1, item['id'], self.now + 2)
        self.advance(now=self.now + 3)
        return run

    def test_begin_resume_no_skip_and_exit_only_after_completion(self):
        """시작 연타·재시작은 이어가며 규칙 미확인 건너뛰기와 최초 종료는 차단한다."""
        self.assertEqual(TutorialService(self.db).start(1, self.now + 1)['session_id'], self.row['session_id'])
        with self.assertRaises(ValueError): self.advance()
        with self.assertRaises(ValueError): self.advance('exit')
        self.service.mark(1, 'rules_seen')
        self.assertEqual(self.advance()['stage'], 1)
        self.assertEqual(self.advance('previous')['page'], 0)
        self.assertEqual(self.advance()['page'], 1)
        self.assertEqual(self.service.get(1)['stage'], 1)

    def test_attendance_work_and_duplicate_page_click(self):
        """출석 기록과 실제 50회 일하기를 확인하고 같은 판본 연타로 두 단계 진행하지 않는다."""
        self.stage(1)
        with self.assertRaises(ValueError): self.advance()
        with self.db: self.db.execute('INSERT INTO attendance_records VALUES(1,?)', (midnight(self.now),))
        self.advance()
        with self.assertRaises(ValueError): self.advance()
        work = WorkService(self.db)
        row = work.start(1, 99, self.now)
        for index in range(50): work.click(row['id'], 1, 99, str(index), self.now + index)
        before = self.service.get(1)
        self.advance()
        duplicate = self.service.navigate(1, 'next', before['session_id'], before['page'], self.now + 100)
        self.assertEqual(duplicate['stage'], 3)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0], 100)

    def test_roundtrip_quest_and_earmarked_fare(self):
        """실제 왕복 이동 요금만 지원되고 잔액 증가 없이 퀘스트를 완료한다."""
        run = self.take_quest()
        taxi = dict(self.db.execute('SELECT s.*,t.name FROM transport_services s JOIN transport_types t ON t.id=s.transport_id WHERE s.id=3').fetchone())
        with self.assertRaisesRegex(ValueError, BLOCKED):
            start_trip(self.db, 1, taxi, 'taxi', self.now + 3)
        self.assertEqual(self.db.execute('SELECT count(*) FROM tutorial_flights').fetchone()[0], 0)
        quote = self.service.flight(self.db.cursor(), 1, 2)
        result, created = start_trip(self.db, 1, quote, 'outbound', self.now + 4)
        self.assertTrue(created)
        self.assertFalse(start_trip(self.db, 1, quote, 'outbound', self.now + 4)[1])
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0], 0)
        with self.assertRaises(ValueError): self.advance(now=self.now + 5)
        finish_trip(self.db, 1, self.now + 10)
        self.advance(now=self.now + 10)
        self.content.process_events(1)
        self.assertEqual(self.content.close_quest(1, run, 'complete', self.now + 11), 'DONE')
        self.advance(now=self.now + 12)
        back = self.service.flight(self.db.cursor(), 2, 1)
        start_trip(self.db, 1, back, 'return', self.now + 13)
        finish_trip(self.db, 1, self.now + 19)
        self.assertEqual(self.advance(now=self.now + 19)['stage'], 8)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM tutorial_flights').fetchone()[0], 2)

    def test_first_reward_and_replay_exit(self):
        """최초 100 Nex만 지급하고 재체험 완료·연타로 추가 보상을 만들지 않는다."""
        self.stage(10)
        self.advance()
        self.advance()
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0], 100)
        row = self.service.start(1, self.now + 1000)
        self.assertEqual(row['completed_count'], 1)
        self.assertFalse(self.advance('exit')['active'])
        self.service.start(1, self.now + 2000)
        self.stage(10)
        self.advance()
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0], 100)

    def test_rollback_fare_and_cannot_replace_selected_quest(self):
        """이동 저장 실패 시 지원금도 롤백하고 수락한 의뢰를 바꿔치기하지 못한다."""
        self.take_quest()
        quote = self.service.flight(self.db.cursor(), 1, 2)
        with self.db:
            self.db.execute("CREATE TRIGGER fail_travel BEFORE INSERT ON travel BEGIN SELECT RAISE(ABORT,'가짜 실패'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            start_trip(self.db, 1, quote, 'failed', self.now + 5)
        self.assertEqual(self.db.execute('SELECT count(*) FROM tutorial_flights').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0], 0)
        with self.assertRaisesRegex(ValueError, BLOCKED): self.content.accept(1, 'anything', self.now + 5)


class TutorialUITests(unittest.IsolatedAsyncioTestCase):
    """운영 모듈 초기화 없이 화면과 공통 제한을 검사한다."""

    async def asyncSetUp(self):
        """가짜 DB 모듈과 지정 서버를 연결한다."""
        self.base = TutorialTests(); self.base.setUp()
        spec = importlib.util.spec_from_file_location('tutorial_ui_fixture', Path(__file__).resolve().parents[1] / 'cogs/tutorial.py')
        self.module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {'util.db_setup': NS(db=self.base.db)}): spec.loader.exec_module(self.module)
        self.bot = NS(target_guild=NS(id=99),user=NS(id=7),public_config={
            'TUTORIAL_CHANNEL_ID':'88','COMMAND_ONLY_CHANNEL_ID':'77','RULES_CHANNEL_ID':'66',
            'STATE_SHOP_CHANNEL_1_ID':'55'},get_guild=lambda ident:None)
        self.cog = self.module.Tutorial(self.bot)

    async def asyncTearDown(self):
        """가짜 운영 연결만 닫는다."""
        self.base.tearDown()

    def interaction(self, custom_id='', kind=3, channel=88, name=''):
        """공통 제한에 전달할 가짜 상호작용을 만든다."""
        return NS(user=NS(id=1),guild_id=99,channel_id=channel,type=kind,
            data={'custom_id':custom_id,'name':name},response=NS(is_done=lambda:False,send_message=AsyncMock(),autocomplete=AsyncMock()))

    async def test_stage_guard_blocks_other_features_and_opened_modals(self):
        """규칙은 학습 단계만 허용하며 상점 결제·이벤트·과거 모달은 차단한다."""
        self.assertTrue(await self.cog.allow(self.interaction('nexus:rules:next',channel=66)))
        for ident in ('nexus:state-purchase:old','nexus:event:join','old_modal'):
            interaction = self.interaction(ident)
            self.assertFalse(await self.cog.allow(interaction))
            interaction.response.send_message.assert_awaited_once_with(BLOCKED,ephemeral=True)
        self.base.stage(1)
        self.assertTrue(await self.cog.allow(self.interaction(kind=2,channel=77,name='출석체크')))
        self.assertFalse(await self.cog.allow(self.interaction(kind=2,channel=77,name='일하기')))
        self.base.stage(3)
        self.assertTrue(await self.cog.allow(self.interaction('nexus:state-shop:1:category',channel=55)))
        self.assertFalse(await self.cog.allow(self.interaction('nexus:state-products:1:1:fixed:x',channel=55)))

    async def test_embeds_buttons_and_restart_identity(self):
        """안내 문구·단계·Discord 제한 및 최초 종료 버튼 숨김을 확인한다."""
        welcome = self.module.welcome_embed({'REPUBLIC_NUMBER':'2'})
        self.assertIn('제2 공화국', welcome.title)
        for page in range(11):
            self.base.stage(page)
            row = self.base.service.get(1)
            embed = self.cog.page_embed(row)
            self.assertLess(len(embed),6000)
            self.assertTrue(embed.footer.text.startswith(f'{page+1}/11'))
            self.assertEqual([item.item.label for item in self.cog.view(row).children],['이전','다음'])
        self.base.advance()
        completed = self.base.service.get(1)
        self.assertEqual([(item.item.label,item.item.disabled) for item in self.cog.view(completed).children],
                         [('이전',True),('다음',True),('종료',False)])
        row = self.base.service.start(1,self.base.now+1000)
        self.assertEqual([item.item.label for item in self.cog.view(row).children],['이전','다음','종료'])

    async def test_exit_deletes_completed_message_and_keeps_reward(self):
        """완료 후 종료는 화면만 삭제하고 완료 이력·보상은 그대로 보존한다."""
        self.base.stage(10)
        row = self.base.advance()
        self.base.service.bind(1,88,123)
        self.bot.get_cog=lambda name:self.cog
        interaction = self.interaction()
        interaction.client=self.bot
        interaction.response.defer=AsyncMock()
        interaction.message=NS(id=123,delete=AsyncMock())
        interaction.edit_original_response=AsyncMock()
        interaction.followup=NS(send=AsyncMock())
        button=self.module.TutorialButton(1,row['session_id'],10,'exit')
        await button.callback(interaction)
        interaction.message.delete.assert_awaited_once()
        interaction.edit_original_response.assert_not_awaited()
        state=self.base.service.get(1)
        self.assertEqual(state['completed_count'],1)
        self.assertIsNone(state['message_id'])
        self.assertEqual(self.base.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0],100)

    async def test_channel_deletes_non_start_and_ignores_other_channels(self):
        """다른 채널은 건드리지 않고 전용 채널의 시작 이외 메시지만 지운다."""
        self.cog.show = AsyncMock()
        message = NS(guild=NS(id=99),channel=NS(id=88),author=NS(id=1,bot=False),
                     webhook_id=None,content='아무 말',attachments=[],delete=AsyncMock())
        await self.cog.on_message(message)
        message.delete.assert_awaited_once()
        message.content='시작'
        await self.cog.on_message(message)
        self.cog.show.assert_awaited_once_with(message)
        message.channel.id=89
        await self.cog.on_message(message)
        self.assertEqual(message.delete.await_count,1)
