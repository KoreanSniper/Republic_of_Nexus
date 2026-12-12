"""실제 화폐 원장 형태의 임시 DB로 클릭·기한·쿨타임·중복 지급을 검사한다."""

import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile

from util.work import WorkService,migrate_work,COOLDOWN


class SimpleWorkTests(unittest.TestCase):
    """운영 DB·봇·토큰 없이 새 일하기 경제 처리만 확인한다."""

    def setUp(self):
        """기존 계좌와 거래 테이블을 메모리에 준비한다."""
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        self.db.executescript('''CREATE TABLE citizens(user_id INTEGER PRIMARY KEY,balance INTEGER CHECK(balance>=0),is_active INTEGER);
            INSERT INTO citizens VALUES (1,1000,1);INSERT INTO citizens VALUES (2,1000,1);
            CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE transactions(id INTEGER PRIMARY KEY,sender_id INTEGER,receiver_id INTEGER,amount INTEGER,tax INTEGER,
                transaction_type TEXT,description TEXT,created_at INTEGER,source_account TEXT,destination_account TEXT,effective_at INTEGER,request_key TEXT UNIQUE);''')
        migrate_work(self.db);self.service=WorkService(self.db)

    def tearDown(self):
        """임시 DB를 닫는다."""
        self.db.close()

    def finish(self,start=100):
        """기한 안에 서로 다른 요청으로 50번 누른다."""
        row=self.service.start(1,11,start)
        for i in range(50):row=self.service.click(row['id'],1,11,str(i),start+i)
        return row

    def test_exactly_fifty_and_single_reward(self):
        """50번째에 100 Nex를 한 번만 지급하고 추가 클릭은 무시한다."""
        row=self.finish()
        self.assertEqual((row['clicks'],row['status']),(50,'COMPLETED'))
        self.service.click(row['id'],1,11,'again',150)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0],1100)
        self.assertEqual(self.db.execute('SELECT count(*) FROM transactions').fetchone()[0],1)

    def test_first_click_starts_timer_and_reuses_session(self):
        """명령 실행만으로 기한을 시작하지 않고 같은 작업을 재사용한다."""
        row=self.service.start(1,11,100)
        self.assertIsNone(row['deadline'])
        self.assertEqual(self.service.start(1,11,10000)['id'],row['id'])
        row=self.service.click(row['id'],1,11,'first',20000)
        self.assertEqual((row['clicks'],row['started_at'],row['deadline']),(1,20000,20600))

    def test_expired_boundary_and_retry(self):
        """첫 클릭 600초 뒤의 입력은 거부하고 실패 보상을 지급하지 않는다."""
        row=self.service.start(1,11,100)
        for i in range(49):row=self.service.click(row['id'],1,11,str(i),100+i)
        row=self.service.click(row['id'],1,11,'late',700)
        self.assertEqual((row['status'],row['clicks']),('EXPIRED',49))
        self.assertEqual(self.db.execute('SELECT count(*) FROM transactions').fetchone()[0],0)
        self.assertNotEqual(self.service.start(1,11,701)['id'],row['id'])

    def test_cooldown_boundary(self):
        """완료 이후 6시간 미만은 차단하고 정각에는 허용한다."""
        row=self.finish()
        with self.assertRaises(ValueError):self.service.start(1,11,row['completed_at']+COOLDOWN-1)
        self.assertEqual(self.service.start(1,11,row['completed_at']+COOLDOWN)['status'],'READY')

    def test_duplicate_and_owner_checks(self):
        """같은 요청과 다른 시민·서버의 클릭으로 횟수가 늘지 않는다."""
        row=self.service.start(1,11,100)
        self.service.click(row['id'],1,11,'one',101)
        self.assertEqual(self.service.click(row['id'],1,11,'one',102)['clicks'],1)
        for user,guild in [(2,11),(1,12)]:
            with self.assertRaises(ValueError):self.service.click(row['id'],user,guild,'wrong',102)
        self.assertEqual(self.service.get(row['id'])['clicks'],1)

    def test_recovery_expires_offline_work(self):
        """복원한 연결에서도 기한 지난 작업을 자동 종료한다."""
        row=self.service.start(1,11,100);self.service.click(row['id'],1,11,'first',100)
        self.service.bind(row['id'],22,33)
        restored=sqlite3.connect(':memory:');restored.row_factory=sqlite3.Row
        try:
            self.db.backup(restored);service=WorkService(restored)
            pending=service.pending(11,700)
            self.assertEqual((pending[0]['status'],pending[0]['message_id']),('EXPIRED',33))
        finally:restored.close()

    def test_concurrent_final_click_is_paid_once(self):
        """서로 다른 DB 연결에서 마지막 버튼이 동시에 도착해도 한 번만 지급한다."""
        row=self.service.start(1,11,100)
        for i in range(49):self.service.click(row['id'],1,11,str(i),100+i)
        root=Path('.tmp').resolve();root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as folder:
            self.assertTrue(Path(folder).resolve().is_relative_to(root))
            path=Path(folder)/'work.sqlite3';copy=sqlite3.connect(path)
            self.db.backup(copy);copy.close()
            def click(request):
                """독립 연결에서 같은 작업의 마지막 클릭을 처리한다."""
                connection=sqlite3.connect(path);connection.row_factory=sqlite3.Row
                try:return WorkService(connection).click(row['id'],1,11,request,150)
                finally:connection.close()
            with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(click,['a','b']))
            check=sqlite3.connect(path)
            try:self.assertEqual(check.execute('SELECT count(*) FROM transactions').fetchone()[0],1)
            finally:check.close()


if __name__=='__main__':
    unittest.main()
