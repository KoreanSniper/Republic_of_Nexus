"""외부 접속 없이 명령어 채널 예외·시행 시각·중복 벌금·미납을 확인한다."""

import json
import time
import sqlite3
import tempfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import unittest
import importlib
import sys
from unittest.mock import patch
from types import SimpleNamespace
from datetime import datetime,timezone

import discord

from util.command_channels import (classification,interaction_event,public_command_event,
    migrate_command_channels,observe,levy_command_fine)
from util.legal_documents import migrate_legal_documents
from util.legal_policy import migrate_legal_policy


class CommandChannelTests(unittest.TestCase):
    """기존 금융 테스트 스키마와 메모리 DB만 사용한다."""

    def setUp(self):
        """정상 시민 계좌와 가상의 공고 기준을 구성한다."""
        import test_sanction_cancel
        self.fixture=test_sanction_cancel.CancelTests()
        self.fixture.setUp()
        self.db=self.fixture.db
        self.db.executescript('CREATE TABLE rules(id INTEGER PRIMARY KEY,page INTEGER UNIQUE,title TEXT,content TEXT,updated_at INTEGER);')
        migrate_legal_documents(self.db,now=1)
        migrate_legal_policy(self.db)
        migrate_command_channels(self.db)
        self.policy=dict(guild_id=11,channel_id=22,bump_channel_id=23,bump_command_ids=[5,6],fine=50)
        self.db.execute('INSERT INTO command_channel_policies VALUES (?,?,?,?,?)',('p',json.dumps(self.policy),0,100,1))
        self.db.commit()
        self.event=dict(interaction_id=900,guild_id=11,channel_id=24,user_id=2,application_id=99,command_id=7,
            command_name='example',occurred_at=200,is_administrator=False,source='direct')

    def tearDown(self):
        """임시 연결을 닫는다."""
        self.fixture.tearDown()

    def test_allowed_channels_and_admin(self):
        """정상 채널·관리자와 등록된 개별 홍보 명령만 면제한다."""
        self.assertEqual(classification(dict(self.event,channel_id=22),self.policy),'allowed')
        self.assertEqual(classification(dict(self.event,is_administrator=True),self.policy),'administrator')
        self.assertEqual(classification(dict(self.event,channel_id=23,command_id=5),self.policy),'allowed_bump')
        self.assertEqual(classification(dict(self.event,channel_id=23,command_id=7),self.policy),'violation')
        self.assertEqual(classification(dict(self.event,channel_id=24,command_id=5),self.policy),'violation')

    def test_unknown_exception_is_not_a_violation(self):
        """공개 응답에 명령 ID가 없으면 홍보 채널에서는 부과하지 않는다."""
        event=dict(self.event,channel_id=23,command_id=None,source='public_response')
        self.assertEqual(observe(self.db,event),'unknown_bump_exception')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM command_channel_observations').fetchone()[0],0)

    def test_not_retroactive(self):
        """사전 공고의 시행 시각 이전 실행에는 기록·벌금을 생성하지 않는다."""
        self.assertEqual(observe(self.db,dict(self.event,occurred_at=99)),'not_effective')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM command_channel_observations').fetchone()[0],0)

    def test_same_interaction_charges_once(self):
        """직접 수신·공개 후속 응답·반복 정산이 한 번만 징수한다."""
        observe(self.db,self.event)
        observe(self.db,dict(self.event,command_id=None,source='public_response',evidence_message_id=123))
        action,created=levy_command_fine(self.db,900,999,300)
        self.assertTrue(created)
        self.assertEqual(levy_command_fine(self.db,900,999,301),(action,False))
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],1150)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM financial_fines').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM legal_assessments').fetchone()[0],1)

    def test_partial_balance_becomes_due(self):
        """잔액 부족은 음수 계좌 대신 나머지 미납으로 저장한다."""
        self.db.execute('UPDATE citizens SET balance=20 WHERE user_id=2')
        self.db.commit()
        observe(self.db,self.event)
        action,_=levy_command_fine(self.db,900,999,300)
        row=self.db.execute('SELECT fine_paid,fine_due FROM moderation_actions WHERE id=?',(action,)).fetchone()
        self.assertEqual(tuple(row),(20,30))
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],0)

    def test_no_account_is_preserved_as_pending(self):
        """시민 계좌를 자동 생성하지 않고 실제 등록 후 한 번만 처리한다."""
        self.db.execute('DELETE FROM citizens WHERE user_id=2')
        self.db.commit()
        observe(self.db,self.event)
        self.assertEqual(levy_command_fine(self.db,900,999,300),(None,False))
        self.assertEqual(self.db.execute('SELECT status FROM command_channel_observations').fetchone()[0],'waiting_account')
        self.db.execute('INSERT INTO citizens VALUES (2,100,1,1,0)')
        self.db.commit()
        _,created=levy_command_fine(self.db,900,999,600)
        self.assertTrue(created)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],50)

    def test_failure_rolls_back_balance_and_claim(self):
        """금융 원장 오류가 발생하면 잔액·제재·대기 상태를 함께 복구한다."""
        observe(self.db,self.event)
        self.db.execute("CREATE TRIGGER fail_transaction BEFORE INSERT ON transactions BEGIN SELECT RAISE(ABORT,'가상 실패'); END")
        with self.assertRaises(Exception):levy_command_fine(self.db,900,999,300)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],1200)
        self.assertEqual(self.db.execute('SELECT status FROM command_channel_observations').fetchone()[0],'pending')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM financial_fines').fetchone()[0],0)

    def test_concurrent_workers_charge_once(self):
        """독립 SQLite 연결 두 개가 동시에 정산해도 한 건만 징수한다."""
        observe(self.db,self.event)
        test_root=Path(__file__).resolve().parents[1]/'.tmp'
        test_root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=test_root,prefix='command-tests-') as folder:
            path=Path(folder)/'commands.db'
            with closing(sqlite3.connect(path)) as target:
                self.db.backup(target)
            def run():
                """독립 연결에서 같은 실행의 벌금을 확정한다."""
                connection=sqlite3.connect(path,timeout=5)
                connection.row_factory=sqlite3.Row
                try:
                    return levy_command_fine(connection,900,999,300)
                finally:
                    connection.close()
            with ThreadPoolExecutor(max_workers=2) as executor:
                result=list(executor.map(lambda _:run(),range(2)))
            self.assertEqual(sum(created for _,created in result),1)
            with closing(sqlite3.connect(path)) as check:
                self.assertEqual(check.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],1150)
                self.assertEqual(check.execute('SELECT COUNT(*) FROM financial_fines').fetchone()[0],1)

    def test_direct_components_are_not_commands(self):
        """버튼·모달에는 벌금을 생성하지 않고 실제 명령 ID만 전달한다."""
        member=SimpleNamespace(id=2,bot=False,guild_permissions=SimpleNamespace(administrator=False))
        interaction=SimpleNamespace(id=900,type=3,user=member,guild=SimpleNamespace(id=11,owner_id=1),guild_id=11,
            channel_id=24,application_id=99,data={'id':'7','name':'example'},created_at=datetime.now(timezone.utc))
        self.assertIsNone(interaction_event(interaction))
        interaction.type=2
        self.assertEqual(interaction_event(interaction)['command_id'],7)

    def test_public_metadata_never_uses_mentions_as_author(self):
        """일반 봇 메시지·버튼 응답을 제외하고 메타데이터의 실행자만 읽는다."""
        message=SimpleNamespace(id=123,guild=SimpleNamespace(id=11),channel=SimpleNamespace(id=24),
            application_id=99,author=SimpleNamespace(bot=True),interaction_metadata=None)
        self.assertIsNone(public_command_event(message))
        message.interaction_metadata=SimpleNamespace(type=2,id=discord.utils.time_snowflake(datetime.now(timezone.utc)),user=SimpleNamespace(id=2,bot=False))
        event=public_command_event(message)
        self.assertEqual(event['user_id'],2)
        self.assertIsNone(event['command_id'])
        message.interaction_metadata.type=3
        self.assertIsNone(public_command_event(message))

    def test_cog_and_orbit_module_loading(self):
        """운영 DB를 대체하고 관측 Cog와 ORBIT 명령 트리를 로드한다."""
        with patch.dict(sys.modules,{'util.db_setup':SimpleNamespace(db=self.db,cursor=self.db.cursor())}):
            old=sys.modules.pop('cogs.command_channels',None)
            try:
                self.assertTrue(callable(importlib.import_module('cogs.command_channels').setup))
                self.assertTrue(callable(importlib.import_module('orbit.bot').OrbitTree.interaction_check))
            finally:
                sys.modules.pop('cogs.command_channels',None)
                if old is not None:sys.modules['cogs.command_channels']=old


if __name__=='__main__':
    unittest.main()
