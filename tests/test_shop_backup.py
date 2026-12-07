"""OS·서버 이전 후 백업 복구를 실제 운영 원장 없이 검사한다."""

import json
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from util.shop_backup import archive_enterprise_data


class BackupTests(unittest.TestCase):
    """임시 원장과 백업으로 해시·자료 보존·재실행을 검증한다."""

    def setUp(self):
        """기업·시민 재산과 백업 연결이 있는 별도 테스트 파일을 만든다."""
        self.folder=tempfile.TemporaryDirectory()
        self.root=Path(self.folder.name)
        self.db=sqlite3.connect(self.root/'nexus.db')
        self.db.executescript('''CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT,description TEXT);
            CREATE TABLE companies(id INTEGER PRIMARY KEY,balance INTEGER);
            INSERT INTO companies VALUES(1,777);
            CREATE TABLE citizens(id INTEGER PRIMARY KEY,balance INTEGER);
            INSERT INTO citizens VALUES(1,1000);''')

    def tearDown(self):
        """테스트 원장과 임시 파일만 정리한다."""
        self.db.close()
        self.folder.cleanup()

    def mark(self,value):
        """운영 연결을 건드리지 않고 테스트 백업 기록만 지정한다."""
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('shop.enterprise_backup.v1',?,'검사')",(json.dumps(value),))

    def test_missing_windows_backup_creates_verified_snapshot_once(self):
        """없는 Windows 경로 대신 새 백업을 검증하고 이전 정보·잔액을 보존한다."""
        old=dict(path=r'C:\OldNexus\data\backups\old.sqlite3',sha256='not-present',created_at=1)
        self.mark(old)
        result=archive_enterprise_data(self.db)
        self.assertEqual(result['previous_backup'],old)
        self.assertEqual(result['recovery_reason'],'missing_previous_backup')
        self.assertEqual(result,archive_enterprise_data(self.db))
        self.assertEqual(len(list((self.root/'backups').glob('*.sqlite3'))),1)
        with closing(sqlite3.connect(result['path'])) as copied:
            self.assertEqual(copied.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(copied.execute('SELECT balance FROM companies').fetchone()[0],777)
            self.assertEqual(copied.execute('SELECT balance FROM citizens').fetchone()[0],1000)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens').fetchone()[0],1000)

    def test_moved_matching_backup_relinked_without_new_snapshot(self):
        """동일 파일명·해시의 이전된 백업을 재사용한다."""
        first=archive_enterprise_data(self.db)
        old=dict(first,path='C:/OldNexus/backups/'+Path(first['path']).name)
        self.mark(old)
        result=archive_enterprise_data(self.db)
        self.assertEqual(result['path'],first['path'])
        self.assertEqual(result['sha256'],first['sha256'])
        self.assertEqual(result['previous_path'],old['path'])
        self.assertEqual(len(list((self.root/'backups').glob('*.sqlite3'))),1)

    def test_existing_corrupt_backup_still_rejected(self):
        """현재 위치에 실재하지만 손상된 백업을 정상으로 덮어쓰지 않는다."""
        first=archive_enterprise_data(self.db)
        Path(first['path']).write_bytes(b'broken')
        with self.assertRaises(ValueError):
            archive_enterprise_data(self.db)
        self.assertEqual(self.db.execute('SELECT balance FROM companies').fetchone()[0],777)

    def test_failed_recovery_keeps_previous_marker(self):
        """새 스냅샷 저장 실패 시 이전 연결과 원본 데이터를 변경하지 않는다."""
        old=dict(path='/missing/old.sqlite3',sha256='missing')
        self.mark(old)
        with patch('util.shop_backup.sqlite3.connect',side_effect=sqlite3.OperationalError('읽기 전용')):
            with self.assertRaises(sqlite3.OperationalError):
                archive_enterprise_data(self.db)
        marker=self.db.execute("SELECT value FROM settings WHERE key='shop.enterprise_backup.v1'").fetchone()[0]
        self.assertEqual(json.loads(marker),old)

    def test_empty_enterprise_tables_need_no_archive(self):
        """새 서버의 빈 기업 자료는 백업 없이 시작 가능하다."""
        with self.db:
            self.db.execute('DELETE FROM companies')
        self.assertIsNone(archive_enterprise_data(self.db))


if __name__=='__main__':
    unittest.main()
