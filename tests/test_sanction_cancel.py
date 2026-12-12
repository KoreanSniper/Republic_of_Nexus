"""자동완성으로 선택한 한 건의 금융·감옥 제재 취소를 검사한다."""

import sqlite3
import unittest
from types import SimpleNamespace
from util.db_utils import add_column
from util.fines import migrate_fines,levy_fine
from util.sanction_cancel import cancel_financial,cancel_sentence,require_cancel
import test_confiscation


class CancelTests(unittest.TestCase):
    """기존 제재 원장·경제 유틸리티를 메모리 DB로 재사용한다."""

    def setUp(self):
        """선택 취소에 필요한 과거·신규 제재 테이블을 준비한다."""
        self.base=test_confiscation.ConfiscationTests();self.base.setUp();self.db=self.base.db
        self.interaction=self.base.interaction
        with self.db:
            for name,definition in [('is_revoked','INTEGER DEFAULT 0'),('revoked_by','INTEGER'),('revoked_at','INTEGER'),('revoke_reason','TEXT'),('fine','INTEGER DEFAULT 0')]:
                add_column(self.db.cursor(),'punishments',name,definition)
            for name in ('can_revoke','can_warn','can_timeout','can_fine','can_ban','max_fine','max_timeout'):
                add_column(self.db.cursor(),'admin_permissions',name,'INTEGER DEFAULT 0')
        migrate_fines(self.db)
        self.db.executescript('''CREATE TABLE scheduled_executions(action_id INTEGER PRIMARY KEY,user_id,status);
            CREATE TABLE prison_sentences(action_id INTEGER PRIMARY KEY,user_id,active INTEGER,ends_at INTEGER);
            CREATE TABLE prison_escape_sentences(escape_id,action_id,remaining_seconds INTEGER);
            CREATE TABLE prison_states(user_id INTEGER PRIMARY KEY,next_run INTEGER);''')
        self.db.execute("INSERT INTO settings VALUES ('finance.mode','mint_burn','기존 공공 원장')");self.db.commit()

    def tearDown(self):
        """운영 데이터에 접근하지 않고 테스트 연결을 닫는다."""
        self.base.tearDown()

    def action(self,kind,request):
        """서로 다른 제재를 테스트용 기존 원장에 추가한다."""
        cursor=self.db.execute('''INSERT INTO moderation_actions(message_id,guild_id,channel_id,user_id,rule_ids,punishment_type,reason,
            created_at,status,sanction_status,source,executor_id,executor_level,target_level) VALUES (?,11,22,2,'[]',?,'사유',1000,'success','success','manual',1,0,4)''',(request,kind))
        self.db.commit();return cursor.lastrowid

    def test_confiscation_refund_once(self):
        """선택한 몰수액만 반환하고 중복 취소는 추가 환불하지 않는다."""
        result,_=self.base.execute();ident=result['action_id']
        other=self.action('warn',901)
        self.assertEqual(cancel_financial(self.db,self.interaction,11,ident,2000),1200)
        with self.assertRaises(ValueError):cancel_financial(self.db,self.interaction,11,ident,2001)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],1200)
        self.assertEqual(self.db.execute('SELECT is_revoked FROM moderation_actions WHERE id=?',(other,)).fetchone()[0],0)

    def test_selected_fine_partial_refund(self):
        """미납을 없애고 실제 납부액만 환불하며 같은 시민의 다른 벌금은 유지한다."""
        self.db.execute('UPDATE citizens SET balance=40 WHERE user_id=2');self.db.commit()
        first,_=levy_fine(self.db,self.interaction,self.base.target,100,'첫 벌금',1000,11)
        self.interaction.id=901
        second,_=levy_fine(self.db,self.interaction,self.base.target,50,'둘째 벌금',1001,11)
        self.assertEqual(cancel_financial(self.db,self.interaction,11,first['action_id'],2000),40)
        self.assertEqual(self.db.execute('SELECT fine_due FROM moderation_actions WHERE id=?',(first['action_id'],)).fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT fine_due FROM moderation_actions WHERE id=?',(second['action_id'],)).fetchone()[0],50)

    def test_one_paused_sentence(self):
        """탈옥 중 선택한 형기만 해제하고 다른 무기징역 형기는 보존한다."""
        first=self.action('timeout',900);second=self.action('timeout',901)
        self.db.executemany('INSERT INTO prison_sentences VALUES (?,2,1,NULL)',[(first,),(second,)])
        self.db.executemany('INSERT INTO prison_escape_sentences VALUES (1,?,?)',[(first,100),(second,None)])
        self.db.execute('INSERT INTO prison_states VALUES (2,9999)');self.db.commit()
        cancel_sentence(self.db,self.interaction,11,first,2000)
        self.assertEqual([r[0] for r in self.db.execute('SELECT active FROM prison_sentences ORDER BY action_id')],[0,1])
        self.assertEqual([r[0] for r in self.db.execute('SELECT remaining_seconds FROM prison_escape_sentences ORDER BY action_id')],[0,None])

    def test_refund_failure_rollback(self):
        """환불 거래 저장 실패 시 잔액과 처벌 취소를 함께 되돌린다."""
        result,_=self.base.execute()
        self.db.execute("CREATE TRIGGER reject_refund BEFORE INSERT ON transactions WHEN NEW.transaction_type='refund' BEGIN SELECT RAISE(ABORT,'실패'); END")
        with self.assertRaises(sqlite3.IntegrityError):cancel_financial(self.db,self.interaction,11,result['action_id'],2000)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT is_revoked FROM moderation_actions').fetchone()[0],0)

    def test_pending_execution_can_cancel(self):
        """아직 집행 전인 예약 처형도 취소 대상으로 인정한다."""
        ident=self.action('ban',900)
        self.db.execute("UPDATE moderation_actions SET status='pending',sanction_status='pending' WHERE id=?",(ident,))
        self.db.execute("INSERT INTO scheduled_executions VALUES (?,2,'scheduled')",(ident,));self.db.commit()
        action=dict(self.db.execute('SELECT * FROM moderation_actions').fetchone())
        require_cancel(self.db.cursor(),self.interaction,11,action)
        self.interaction.guild_id=12
        with self.assertRaises(Exception):require_cancel(self.db.cursor(),self.interaction,11,action)


if __name__=='__main__':
    unittest.main()
