"""운영 자료와 분리하여 개편 준비 도구의 백업·보존·실패 차단을 확인한다."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from util.reform_preparation import backup_database, fingerprint, rehearse_baseline, transition_holds
from util.reform_schema import migrate_reform_schema,MIGRATIONS


class ReformPreparationTests(unittest.TestCase):
    """임시 SQLite 데이터만 사용하여 전환 준비의 보존 조건을 검증한다."""

    def test_wal_backup_includes_committed_rows(self):
        """열려 있는 WAL의 확정 거래까지 백업하고 원본 내용은 바꾸지 않는다."""
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / 'source.db', Path(folder) / 'backup.db'
            with closing(sqlite3.connect(source)) as db:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('CREATE TABLE citizens(user_id INTEGER PRIMARY KEY,balance INTEGER)')
                db.execute('INSERT INTO citizens VALUES (7,12345)')
                db.commit()
                before = fingerprint(db)
                self.assertEqual(backup_database(source, target), 'wal')
                with closing(sqlite3.connect(target)) as copied:
                    self.assertEqual(fingerprint(copied), before)
                self.assertEqual(fingerprint(db), before)

    def test_rehearsal_preserves_every_legacy_table(self):
        """계좌·주식·출석을 포함한 임의의 기존 테이블을 전부 동일하게 보존한다."""
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript('''CREATE TABLE citizens(id PRIMARY KEY,balance);
                CREATE TABLE market_holdings(user_id,symbol,quantity);
                CREATE TABLE attendance(user_id,day);
                INSERT INTO citizens VALUES(1,555);
                INSERT INTO market_holdings VALUES(1,'Nexus',8);
                INSERT INTO attendance VALUES(1,'2026-12-10');''')
            original = fingerprint(db)
            self.assertEqual(rehearse_baseline(db, 42), original)
            after = fingerprint(db)
            for name in original:
                self.assertEqual(after[name], original[name])
            self.assertEqual(db.execute('SELECT mode FROM nexus_reform_migrations').fetchone()[0], 'rehearsal')

    def test_reserved_name_collision_stops_without_changes(self):
        """개편 원장 이름이 충돌하면 기존 원장까지 덮어쓰지 않고 중단한다."""
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE nexus_reform_migrations(legacy TEXT)')
            before = fingerprint(db)
            with self.assertRaises(ValueError):
                rehearse_baseline(db, 42)
            self.assertEqual(fingerprint(db), before)

    def test_backup_refuses_overwrite_and_missing_source(self):
        """기존 백업 덮어쓰기와 잘못된 원본 경로의 빈 DB 생성은 차단한다."""
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / 'missing.db', Path(folder) / 'exists.db'
            target.write_text('원본 백업', encoding='utf-8')
            with self.assertRaises(ValueError):
                backup_database(source, target)
            self.assertFalse(source.exists())
            self.assertEqual(target.read_text(encoding='utf-8'), '원본 백업')

    def test_money_holds_are_reported_without_settlement(self):
        """정당 자금과 미반환 등록금은 집계만 하고 소각·환불하지 않는다."""
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript('''CREATE TABLE parties(id,balance);
                INSERT INTO parties VALUES(1,1000);
                CREATE TABLE candidate_fee_payments(candidate_id,amount,refunded_at);
                INSERT INTO candidate_fee_payments VALUES(1,500,NULL);''')
            before = fingerprint(db)
            self.assertEqual(len(transition_holds(db)), 2)
            self.assertEqual(fingerprint(db), before)

    def test_schema_reapplication_keeps_existing_data(self):
        """새 스키마를 두 번 적용해도 기존 시민의 재산과 신규 버전 기록이 유지된다."""
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript('CREATE TABLE citizens(user_id INTEGER PRIMARY KEY,balance); INSERT INTO citizens VALUES(1,777);')
            before = fingerprint(db)
            migrate_reform_schema(db, 42)
            first = fingerprint(db)
            migrate_reform_schema(db, 99)
            self.assertEqual(first, fingerprint(db))
            self.assertEqual(first['citizens'], before['citizens'])
            self.assertEqual(db.execute('SELECT count(*) FROM nexus_reform_schema_versions').fetchone()[0], len(MIGRATIONS))

    def test_schema_collision_rolls_back_all_versions(self):
        """후반 스키마 이름 충돌도 앞에서 생성한 정치 스키마까지 전부 되돌린다."""
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript('CREATE TABLE citizens(user_id INTEGER PRIMARY KEY); CREATE TABLE nexus_farm_plots(existing TEXT);')
            before = fingerprint(db)
            with self.assertRaises(sqlite3.OperationalError):
                migrate_reform_schema(db, 42)
            self.assertEqual(fingerprint(db), before)

    def test_crop_growth_and_owner_constraints(self):
        """7일 초과 성장과 다른 시민의 농장 슬롯에 파종하는 요청을 DB에서 차단한다."""
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript('CREATE TABLE citizens(user_id INTEGER PRIMARY KEY); INSERT INTO citizens VALUES(1); INSERT INTO citizens VALUES(2);')
            migrate_reform_schema(db, 42)
            db.execute("INSERT INTO nexus_farm_plots VALUES('plot',1,0,42)")
            sql = '''INSERT INTO nexus_farm_crops VALUES
                ('crop',?,'plot','wheat','seed',0,?,?,1,1,1,'normal',0,'{}','GROWING',NULL)'''
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(sql, (1, 604801, 604801))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(sql, (2, 300, 300))

    def test_election_revolution_database_mutex(self):
        """서비스를 우회한 직접 요청에도 선거와 혁명의 동시 활성화를 DB가 차단한다."""
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript('CREATE TABLE citizens(user_id INTEGER PRIMARY KEY); INSERT INTO citizens VALUES(1);')
            migrate_reform_schema(db, 42)
            election = '''INSERT INTO nexus_president_elections
                (id,phase,starts_at,ends_at,schedule_json,policy_json,active,created_at)
                VALUES (?,'REGISTRATION',0,100,'{}','{}',?,0)'''
            db.execute(election, ('past', 0))
            db.execute("INSERT INTO nexus_president_terms VALUES('term',1,'past',0,1000,1,NULL,NULL)")
            db.execute(election, ('current', 1))
            revolution = '''INSERT INTO nexus_game_revolutions
                (id,creator_id,president_term_id,name,description,state,created_at,ends_at,policy_json)
                VALUES ('rev',1,'term','test','test','RECRUITING',0,100,'{}')'''
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(revolution)
            db.execute("UPDATE nexus_president_elections SET active=0 WHERE id='current'")
            db.execute(revolution)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(election, ('other', 1))
            self.assertEqual(db.execute('SELECT election_id,revolution_id FROM nexus_political_slot').fetchone(), (None, 'rev'))


if __name__ == '__main__':
    unittest.main()
