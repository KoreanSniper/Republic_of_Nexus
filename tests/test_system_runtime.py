"""공통 DB·마이그레이션·작업자·백업 복원을 임시 DB로 검사한다."""

import asyncio
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from util.database_runtime import open_database,migrate_namespace
from util.system_runtime import migrate_system,Scheduler,set_maintenance,read_state
from util.system_backup import make_backup,validate_backup,restore_backup,prune_backups,list_backups
from util.bot_instance_lock import NexusInstanceLock

TEMP=Path(__file__).resolve().parents[1]/'.tmp';TEMP.mkdir(exist_ok=True)


class DatabaseTests(unittest.TestCase):
    """운영 데이터와 분리된 연결로 동시 거래와 보존형 변경을 확인한다."""

    def setUp(self):
        """임시 프로젝트와 필요한 공개 설정만 만든다."""
        self.temp=tempfile.TemporaryDirectory(dir=TEMP);self.root=Path(self.temp.name)
        (self.root/'config').mkdir();(self.root/'data').mkdir()
        (self.root/'config.json').write_text('{}',encoding='utf-8')
        (self.root/'config/system.json').write_text(json.dumps(dict(backup_interval_seconds=86400,backup_keep=1,scheduler_poll_seconds=10)),encoding='utf-8')
        self.path=self.root/'data/nexus.db';self.db=open_database(self.path)
        with self.db:self.db.execute('CREATE TABLE wallet(id INTEGER PRIMARY KEY,balance INTEGER)');self.db.execute('INSERT INTO wallet VALUES (1,42)')

    def tearDown(self):
        """임시 연결과 폴더만 정리한다."""
        self.db.close();self.temp.cleanup()

    def test_thread_transactions_and_wal_reader(self):
        """독립 연결의 동시 갱신은 유실되지 않고 WAL 조회는 계속 가능하다."""
        errors=[]

        def write():
            """스레드 전용 연결로 짧은 거래 30건을 실행한다."""
            connection=open_database(self.path)
            try:
                for _ in range(30):
                    with connection:
                        connection.execute('BEGIN IMMEDIATE');connection.execute('UPDATE wallet SET balance=balance+1')
            except Exception as error:errors.append(error)
            finally:connection.close()

        threads=[threading.Thread(target=write) for _ in range(3)]
        for worker in threads:worker.start()
        for worker in threads:worker.join(10);self.assertFalse(worker.is_alive())
        self.assertEqual(errors,[])
        self.assertEqual(self.db.execute('SELECT balance FROM wallet').fetchone()[0],132)
        other=open_database(self.path)
        with self.db:
            self.db.execute('UPDATE wallet SET balance=500')
            self.assertEqual(other.execute('SELECT balance FROM wallet').fetchone()[0],132)
        other.close()

    def test_migration_rollback_and_checksum(self):
        """스키마와 버전은 함께 롤백되며 이미 적용한 SQL의 변경을 거부한다."""
        first=[(1,'첫 스키마',['CREATE TABLE preserved(id INTEGER)'])]
        migrate_namespace(self.db,'demo',first);migrate_namespace(self.db,'demo',first)
        with self.assertRaises(sqlite3.OperationalError):migrate_namespace(self.db,'demo',first+[(2,'실패',['CREATE TABLE rollback_me(id)','INVALID SQL'])])
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='rollback_me'").fetchone())
        with self.assertRaises(ValueError):migrate_namespace(self.db,'demo',[(1,'변경',['CREATE TABLE changed(id)'])])
        self.assertEqual(self.db.execute('SELECT balance FROM wallet').fetchone()[0],42)

    def test_wal_backup_and_selected_restore(self):
        """체크포인트 전 거래를 백업하고 현재 안전 백업을 남긴 뒤 선택 시점을 복원한다."""
        ident=make_backup(self.root,key='point-1')
        with self.db:self.db.execute('UPDATE wallet SET balance=99')
        self.db.close()
        safety=restore_backup(ident,self.root)
        self.db=open_database(self.path)
        self.assertEqual(self.db.execute('SELECT balance FROM wallet').fetchone()[0],42)
        manifest,directory=validate_backup(safety,self.root)
        saved=sqlite3.connect(directory/'nexus.sqlite3')
        self.assertEqual(saved.execute('SELECT balance FROM wallet').fetchone()[0],99);saved.close()
        self.assertTrue(read_state(self.root)['maintenance'])
        self.assertTrue((self.root/'data/runtime/restore-history.jsonl').exists())

    def test_restore_blocks_live_bots_and_corruption(self):
        """봇 잠금 또는 손상된 파일이 있으면 운영 DB를 바꾸지 않는다."""
        ident=make_backup(self.root,key='point-1')
        for bot in ('nexus','orbit'):
            with NexusInstanceLock(self.root/f'data/runtime/{bot}.gateway.lock'):
                with self.assertRaises(RuntimeError):restore_backup(ident,self.root)
        path=self.root/'backup/system/point-1/nexus.sqlite3'
        with path.open('ab') as stream:stream.write(b'corrupt')
        with self.assertRaises(ValueError):restore_backup(ident,self.root)
        with self.assertRaises(ValueError):validate_backup('../nexus',self.root)
        self.assertEqual(self.db.execute('SELECT balance FROM wallet').fetchone()[0],42)

    def test_retention_protects_restore_selection(self):
        """보관 개수를 초과해도 선택한 복원 백업은 삭제하지 않는다."""
        for ident in ('point-1','point-2','point-3'):make_backup(self.root,key=ident)
        set_maintenance(True,'복원 준비',1,self.root,restore='point-1')
        prune_backups(self.root)
        self.assertEqual({r['id'] for r in list_backups(self.root)},{'point-1','point-3'})

    def test_restore_failure_returns_current_state(self):
        """복원 도중 실패해도 안전 백업으로 현재 재산을 되돌린다."""
        import util.system_backup as backup_module
        ident=make_backup(self.root,key='old-state')
        with self.db:self.db.execute('UPDATE wallet SET balance=99')
        self.db.close();original=backup_module.copy_into;count=0

        def fail_after_copy(source,target):
            """첫 파일을 덮어쓴 직후만 실패시켜 롤백 경로를 실행한다."""
            nonlocal count
            count+=1;original(source,target)
            if count==1:raise RuntimeError('복원 중 가짜 오류')

        with patch.object(backup_module,'copy_into',side_effect=fail_after_copy):
            with self.assertRaises(RuntimeError):restore_backup(ident,self.root)
        self.db=open_database(self.path)
        self.assertEqual(self.db.execute('SELECT balance FROM wallet').fetchone()[0],99)


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    """메모리 DB로 재시도·재시작·중복 작업 임대를 확인한다."""

    async def asyncSetUp(self):
        """공통 운영 스키마를 임시 연결에 적용한다."""
        self.db=open_database(':memory:');migrate_system(self.db)

    async def asyncTearDown(self):
        """테스트 DB를 닫는다."""
        self.db.close()

    async def test_retry_restarts_without_double_run(self):
        """실패한 예정 건은 유지하고 재등록해도 처리한 건을 다시 실행하지 않는다."""
        calls=[]

        async def handler(due):
            """첫 실행만 실패하는 작업을 표현한다."""
            calls.append(due)
            if len(calls)==1:raise RuntimeError('테스트 실패')

        scheduler=Scheduler(self.db);scheduler.register('sample',10,handler,now=100)
        with self.assertLogs('util.system_runtime',level='ERROR'):await scheduler.tick(100)
        self.assertEqual(self.db.execute('SELECT next_due FROM system_jobs').fetchone()[0],100)
        restarted=Scheduler(self.db);restarted.register('sample',10,handler,now=110)
        await restarted.tick(110);self.assertEqual(calls,[100])
        await restarted.tick(130);await restarted.tick(130)
        self.assertEqual(calls,[100,100])
        self.assertEqual(self.db.execute('SELECT next_due FROM system_jobs').fetchone()[0],140)

    async def test_two_workers_share_lease(self):
        """다른 작업자가 같은 예정 건을 동시에 실행하지 못한다."""
        calls=[]

        async def handler(due):
            """다른 작업자에게 실행 기회를 넘기면서 처리 횟수를 기록한다."""
            calls.append(due);await asyncio.sleep(0)

        first=Scheduler(self.db);second=Scheduler(self.db)
        first.register('sample',10,handler,now=100);second.register('sample',10,handler,now=100)
        await asyncio.gather(first.tick(100),second.tick(100))
        self.assertEqual(calls,[100])


if __name__=='__main__':
    unittest.main()
