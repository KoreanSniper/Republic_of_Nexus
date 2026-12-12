"""운영 DB·실제 메시지 없이 랜덤박스 집계와 선착순 지급만 확인한다."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import unittest
import importlib
import sys
from types import SimpleNamespace
from unittest.mock import Mock,patch

import discord

from util.random_boxes import RandomBoxService,configuration
import test_simple_work


class BoxTests(unittest.TestCase):
    """기존 경제의 메모리 원장을 사용해 중복과 도배 철회를 확인한다."""

    def setUp(self):
        """기존 계좌·거래 표에 랜덤박스 전용 표만 추가한다."""
        self.fixture=test_simple_work.SimpleWorkTests();self.fixture.setUp()
        self.db=self.fixture.db;self.service=RandomBoxService(self.db);self.config=configuration()

    def tearDown(self):
        """시험용 메모리 연결을 닫는다."""
        self.fixture.tearDown()

    def messages(self,start=1,count=100,channel=22,stamp=100):
        """도배 판정은 없는 것으로 주어진 메시지 ID를 대기열에 넣는다."""
        for ident in range(start,start+count):self.service.observe(ident,11,channel,stamp,21)

    def first_box(self):
        """100개를 확정한 박스를 테스트용 공개 상태로 바꾼다."""
        self.messages();self.service.settle(121,self.config)
        row=self.db.execute('SELECT * FROM random_boxes').fetchone()
        self.db.execute("UPDATE random_boxes SET status='open',message_id=555 WHERE id=?",(row['id'],));self.db.commit()
        return self.service.get(row['id'])

    def test_threshold_delay_duplicate_and_channel_scope(self):
        """채널별 100개와 감지 대기를 지키며 중복·수정을 새 메시지로 세지 않는다."""
        self.messages();self.messages(101,99,23)
        self.service.observe(1,11,22,100,21)
        self.service.observe(500,11,22,100,21,new=False)
        self.service.settle(120,self.config)
        self.assertEqual(self.db.execute('SELECT count(*) FROM random_boxes').fetchone()[0],0)
        self.service.settle(121,self.config);self.service.settle(121,self.config)
        self.assertEqual(self.db.execute('SELECT channel_id FROM random_boxes').fetchall()[0][0],22)
        self.assertEqual(self.db.execute('SELECT count(*) FROM random_boxes').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT balance FROM random_box_channels WHERE channel_id=23').fetchone()[0],99)

    def test_spam_before_credit(self):
        """도배 묶음 전체를 빼고 부족한 정상 메시지가 채워져야 박스를 만든다."""
        self.messages()
        self.service.observe(7,11,22,103,21,new=False,evidence=range(1,8))
        self.service.settle(130,self.config)
        self.assertEqual(self.db.execute('SELECT count(*) FROM random_boxes').fetchone()[0],0)
        self.messages(101,7,stamp=131);self.service.settle(152,self.config)
        self.assertEqual(self.db.execute('SELECT count(*) FROM random_boxes').fetchone()[0],1)

    def test_late_spam_cancels_unclaimed(self):
        """집계 확정 뒤 도배가 확인되면 미수령 박스를 취소하고 중복 차감을 막는다."""
        row=self.first_box()
        self.service.observe(1,11,22,150,21,new=False,evidence=[1])
        self.service.observe(1,11,22,151,21,new=False,evidence=[1])
        self.assertEqual(self.service.get(row['id'])['status'],'cancelled')
        self.assertEqual(self.db.execute('SELECT balance FROM random_box_channels').fetchone()[0],99)
        with self.assertRaises(ValueError):self.service.claim(row['id'],11,22,1,'시민',152)

    def test_claimed_reward_kept_and_next_count_deducted(self):
        """이미 지급한 돈은 유지하며 뒤늦은 도배 1개는 다음 100개에서 빠진다."""
        row=self.first_box();result=self.service.claim(row['id'],11,22,1,'Seoul2line',122)
        self.assertTrue(10<=result['amount']<=100)
        self.service.observe(1,11,22,150,21,new=False,evidence=[1])
        self.messages(101,100,stamp=151);self.service.settle(172,self.config)
        self.assertEqual(self.db.execute('SELECT count(*) FROM random_boxes').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0],1000+row['amount'])
        self.messages(201,1,stamp=173);self.service.settle(194,self.config)
        self.assertEqual(self.db.execute('SELECT count(*) FROM random_boxes').fetchone()[0],2)

    def test_concurrent_claim_pays_one_user(self):
        """독립 SQLite 연결 두 개가 동시에 받아도 수령자와 거래는 하나만 생긴다."""
        row=self.first_box();root=Path(__file__).resolve().parents[1]/'.tmp';root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as folder:
            path=Path(folder)/'boxes.sqlite3';copy=sqlite3.connect(path);self.db.backup(copy);copy.close()
            def claim(user):
                """각 스레드가 별도 연결과 거래를 사용하여 같은 박스에 요청한다."""
                connection=sqlite3.connect(path,timeout=3);connection.row_factory=sqlite3.Row
                try:
                    service=RandomBoxService(connection)
                    try:return service.claim(row['id'],11,22,user,str(user),130)['claimed_by']
                    except ValueError:return None
                finally:connection.close()
            with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(claim,[1,2]))
            self.assertEqual(sum(result is not None for result in results),1)
            check=sqlite3.connect(path)
            try:
                self.assertEqual(check.execute("SELECT count(*) FROM transactions WHERE transaction_type='random_box_reward'").fetchone()[0],1)
                self.assertEqual(check.execute('SELECT sum(balance) FROM citizens').fetchone()[0],2000+row['amount'])
            finally:check.close()

    def test_readonly_and_announcement_channels_excluded(self):
        """관리자만 말할 수 있는 채널과 공지 채널은 메시지 집계 대상이 아니다."""
        with patch.dict(sys.modules,{'util.db_setup':SimpleNamespace(db=self.db)}):
            sys.modules.pop('cogs.random_boxes',None);module=importlib.import_module('cogs.random_boxes')
        try:
            cog=object.__new__(module.RandomBoxes);cog.bot=SimpleNamespace(target_guild=SimpleNamespace(id=11),public_config={})
            cog.config=self.config;cog.channel_cache={}
            role=SimpleNamespace(id=11,managed=False,permissions=SimpleNamespace(administrator=False,manage_channels=False,manage_messages=False))
            channel=Mock(spec=discord.TextChannel);channel.id=22;channel.guild=SimpleNamespace(id=11,roles=[role]);channel.is_news.return_value=False
            channel.permissions_for.return_value=SimpleNamespace(view_channel=True,send_messages=False)
            self.assertFalse(cog.allowed(channel))
            cog.channel_cache.clear();channel.permissions_for.return_value=SimpleNamespace(view_channel=True,send_messages=True)
            self.assertTrue(cog.allowed(channel))
            channel.is_news.return_value=True;self.assertFalse(cog.allowed(channel))
        finally:sys.modules.pop('cogs.random_boxes',None)


if __name__=='__main__':
    unittest.main()
