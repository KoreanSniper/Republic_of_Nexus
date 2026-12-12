"""운영 데이터 없이 몰수의 원자성·권한·중복 방지와 조세 폐지를 확인한다."""

import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import discord
from discord import app_commands
from util.confiscation import confiscate,confiscation_quote,migrate_confiscation
from util.economy import transfer
from util.moderation import migrate_moderation


class ConfiscationTests(unittest.TestCase):
    """실제 공통 유틸리티를 메모리 DB와 가짜 서버 멤버에 적용한다."""

    def setUp(self):
        """기존 스키마의 필요한 열과 실제 제재 마이그레이션을 준비한다."""
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        self.db.executescript('''CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT,description TEXT);
            CREATE TABLE citizens(user_id INTEGER PRIMARY KEY,balance INTEGER,is_active INTEGER,department INTEGER,total_tax INTEGER DEFAULT 0);
            INSERT INTO citizens VALUES (1,0,1,1,0),(2,1200,1,1,0);
            CREATE TABLE departments(id INTEGER PRIMARY KEY,role_id INTEGER); INSERT INTO departments VALUES (1,50);
            CREATE TABLE admin_permissions(role_id INTEGER PRIMARY KEY,level INTEGER,can_confiscate INTEGER);
            CREATE TABLE admin_logs(id INTEGER PRIMARY KEY,admin_id,target_id,action,details,created_at);
            CREATE TABLE punishments(id INTEGER PRIMARY KEY,user_id,admin_id,punishment_type,reason,confiscated_amount,created_at,is_automatic);
            CREATE TABLE economy_requests(request_key TEXT PRIMARY KEY,operation,actor_id,signature,result,created_at);
            CREATE TABLE transactions(id INTEGER PRIMARY KEY,sender_id,receiver_id,amount,tax,transaction_type,description,
                created_at,source_account,destination_account,effective_at,request_key TEXT UNIQUE);
            CREATE TABLE tax_history(id INTEGER PRIMARY KEY,user_id,tax_type,taxable_amount,tax_rate,amount,collected_at,request_key);''')
        migrate_moderation(self.db);migrate_confiscation(self.db)
        self.guild=SimpleNamespace(id=11,owner_id=1,me=SimpleNamespace())
        self.actor=Mock(spec=discord.Member);self.actor.id=1;self.actor.guild=self.guild;self.actor.roles=[];self.actor.top_role=10
        self.target=Mock(spec=discord.Member);self.target.id=2;self.target.guild=self.guild;self.target.roles=[];self.target.bot=False
        self.target.top_role=1;self.target.guild_permissions=SimpleNamespace(administrator=False)
        self.interaction=SimpleNamespace(id=900,guild_id=11,guild=self.guild,user=self.actor,channel_id=22)

    def tearDown(self):
        """메모리 DB를 닫는다."""
        self.db.close()

    def execute(self,amount=1200,key=900):
        """동일한 집행 조건으로 몰수 서비스를 호출한다."""
        return confiscate(self.db,self.interaction,self.target,'규정 위반',amount,key,1000,11)

    def test_once_and_notifications(self):
        """전액 회수·처벌·거래·익명 뉴스와 로그를 남기고 재시도는 추가 회수하지 않는다."""
        first,created=self.execute();self.assertTrue(created)
        self.db.execute('UPDATE citizens SET balance=50 WHERE user_id=2');self.db.commit()
        repeated,created=self.execute();self.assertFalse(created);self.assertEqual(first,repeated)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],50)
        self.assertEqual(self.db.execute('SELECT count(*) FROM transactions').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT confiscated_amount FROM punishments').fetchone()[0],1200)
        payload=json.loads(self.db.execute('SELECT payload FROM regional_punishment_news').fetchone()[0])
        self.assertEqual(payload['kind'],'confiscate');self.assertNotIn('user_id',payload)
        self.assertEqual(self.db.execute('SELECT count(*) FROM moderation_notifications').fetchone()[0],1)

    def test_changed_balance_and_empty(self):
        """확인 후 잔액 변동이나 잔액 없음은 회수·기록 없이 거부한다."""
        with self.assertRaises(ValueError):self.execute(1000)
        self.db.execute('UPDATE citizens SET balance=0 WHERE user_id=2');self.db.commit()
        with self.assertRaises(ValueError):confiscation_quote(self.db.cursor(),self.interaction,self.target,11)
        self.assertEqual(self.db.execute('SELECT count(*) FROM punishments').fetchone()[0],0)

    def test_full_rollback(self):
        """회수 이후 원장 저장이 실패해도 잔액과 처벌을 모두 되돌린다."""
        self.db.execute("CREATE TRIGGER reject_transaction BEFORE INSERT ON transactions BEGIN SELECT RAISE(ABORT,'테스트 실패'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.execute()
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],1200)
        self.assertEqual(self.db.execute('SELECT count(*) FROM moderation_actions').fetchone()[0],0)

    def test_authority_and_target_protection(self):
        """몰수 권한 없음·상급 역할·본인·봇·다른 서버의 집행을 차단한다."""
        self.actor.id=3;self.actor.guild_permissions=SimpleNamespace(administrator=True)
        with self.assertRaises(app_commands.CheckFailure):self.execute()
        self.db.execute('INSERT INTO admin_permissions VALUES (40,3,1)');self.db.commit()
        self.actor.roles=[SimpleNamespace(id=40)]
        self.target.top_role=10
        with self.assertRaises(app_commands.CheckFailure):self.execute()
        self.actor.id=1;self.target.id=1
        with self.assertRaises(ValueError):self.execute()
        self.target.id=2;self.target.bot=True
        with self.assertRaises(ValueError):self.execute()
        self.target.bot=False;self.interaction.guild_id=12
        with self.assertRaises(app_commands.CheckFailure):self.execute()

    def test_large_balance(self):
        """일반 송금 상한을 넘는 합법적 보유 잔액도 전액 몰수하고 정확히 기록한다."""
        amount=10**12+1
        self.db.execute('UPDATE citizens SET balance=? WHERE user_id=2',(amount,));self.db.commit()
        result,_=self.execute(amount)
        self.assertEqual(result['amount'],amount)
        self.assertEqual(self.db.execute('SELECT amount FROM transactions').fetchone()[0],amount)

    def test_transfer_without_tax_preserves_history(self):
        """폐지 전 정책이 남아 있어도 송금세를 징수하지 않고 과거 납세 기록을 보존한다."""
        self.db.execute('INSERT INTO settings VALUES (?,?,?)',('economy.policy',json.dumps(dict(transfer_tax_bps=200)),'과거 정책'))
        self.db.execute("INSERT INTO tax_history VALUES (1,2,'transfer',1000,0.02,20,1,'old')");self.db.commit()
        result=transfer(self.db,2,1,1000,'new-transfer',1000)
        self.assertEqual((result['tax'],result['total'],result['balance']),(0,1000,200))
        self.assertEqual(self.db.execute('SELECT count(*) FROM tax_history').fetchone()[0],1)


if __name__=='__main__':
    unittest.main()
