"""SQLite 연결·동시 실행 제어·원자적 버전 마이그레이션을 공통화한다."""

import hashlib
from pathlib import Path
import sqlite3
import threading
import time

_LOCKS={}
_REGISTRY=threading.Lock()


def database_lock(path):
    """같은 파일을 사용하는 프로세스 내 연결들이 하나의 쓰기 잠금을 공유한다."""
    key=str(Path(path).resolve()) if str(path)!=':memory:' else object()
    with _REGISTRY:return _LOCKS.setdefault(key,threading.RLock())


class LockedCursor(sqlite3.Cursor):
    """공유 연결의 커서 호출을 짧은 동기 잠금으로 보호한다."""

    def execute(self,sql,parameters=()):
        """다른 스레드의 연결 작업과 SQL 실행이 겹치지 않게 한다."""
        with self.connection.operation_lock:return super().execute(sql,parameters)

    def executemany(self,sql,parameters):
        """일괄 SQL을 같은 잠금 안에서 실행한다."""
        with self.connection.operation_lock:return super().executemany(sql,parameters)


class LockedConnection(sqlite3.Connection):
    """기존 sqlite3 인터페이스를 보존하고 전체 트랜잭션의 잠금을 제공한다."""

    def cursor(self,factory=LockedCursor):
        """기존 코드에도 잠금 커서를 반환한다."""
        return super().cursor(factory)

    def execute(self,sql,parameters=()):
        """연결 직접 실행도 커서와 동일한 잠금을 사용한다."""
        with self.operation_lock:return super().execute(sql,parameters)

    def executemany(self,sql,parameters):
        """연결 직접 일괄 실행을 보호한다."""
        with self.operation_lock:return super().executemany(sql,parameters)

    def executescript(self,sql):
        """기존 스크립트의 sqlite3 커밋 동작을 유지하며 실행을 보호한다."""
        with self.operation_lock:return super().executescript(sql)

    def __enter__(self):
        """거래 종료까지 같은 DB 파일의 프로세스 내 잠금을 유지한다."""
        if not self.write_lock.acquire(timeout=3):raise sqlite3.OperationalError('DB가 사용 중입니다. 잠시 후 다시 시도하세요.')
        return super().__enter__()

    def __exit__(self,kind,value,traceback):
        """기존 자동 커밋·롤백 후 반드시 잠금을 해제한다."""
        try:return super().__exit__(kind,value,traceback)
        finally:self.write_lock.release()

    def commit(self):
        """직접 커밋도 공유 잠금으로 직렬화한다."""
        with self.operation_lock:return super().commit()

    def rollback(self):
        """직접 롤백도 공유 잠금으로 직렬화한다."""
        with self.operation_lock:return super().rollback()

    def close(self):
        """다른 스레드의 커서 실행이 끝난 뒤 연결을 닫는다."""
        with self.operation_lock:return super().close()


def open_database(path,busy_ms=3000):
    """WAL·외래 키·대기 제한과 파일별 잠금을 갖춘 독립 연결을 연다."""
    if str(path)!=':memory:':Path(path).parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(path,timeout=busy_ms/1000,factory=LockedConnection,check_same_thread=False)
    db.write_lock=database_lock(path)
    db.operation_lock=threading.RLock()
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.execute(f'PRAGMA busy_timeout={int(busy_ms)}')
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=NORMAL')
    return db


def migrate_namespace(db,namespace,migrations):
    """순서·SQL 지문을 검증하고 변경과 버전 기록을 같은 거래로 확정한다."""
    if db.in_transaction:raise ValueError('마이그레이션은 기존 거래 종료 후 실행하세요.')
    versions=[v for v,_,_ in migrations]
    if versions!=list(range(1,len(versions)+1)):raise ValueError('마이그레이션 버전은 1부터 순서대로 지정하세요.')
    definitions={v:hashlib.sha256('\n'.join(sql).encode()).hexdigest() for v,_,sql in migrations}
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('''CREATE TABLE IF NOT EXISTS system_migrations(namespace TEXT NOT NULL,version INTEGER NOT NULL,
            name TEXT NOT NULL,checksum TEXT NOT NULL,applied_at INTEGER NOT NULL,PRIMARY KEY(namespace,version))''')
        previous={r['version']:r['checksum'] for r in db.execute('SELECT * FROM system_migrations WHERE namespace=?',(namespace,))}
        if sorted(previous)!=list(range(1,len(previous)+1)) or any(definitions.get(v)!=digest for v,digest in previous.items()):
            raise ValueError('이미 적용된 마이그레이션이 변경되었거나 알 수 없는 버전입니다.')
        for version,name,statements in migrations:
            if version in previous:continue
            for sql in statements:db.execute(sql)
            db.execute('INSERT INTO system_migrations VALUES (?,?,?,?,?)',(namespace,version,name,definitions[version],int(time.time())))
