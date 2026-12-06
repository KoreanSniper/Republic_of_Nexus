"""상점 개편 전 기존 기업 자료가 들어 있는 원장을 한 번 백업한다."""

import hashlib
import json
from pathlib import Path
import sqlite3
import time
from contextlib import closing


def archive_enterprise_data(db, directory=None):
    """운영 연결의 미확정 트랜잭션 밖에서 검증된 SQLite 스냅샷을 보관한다."""
    if db.in_transaction:
        raise ValueError('기업 자료 백업은 트랜잭션 시작 전에 실행해야 합니다.')
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    candidates=[name for name in tables if name.startswith('company_') or name in ('companies','employees')]
    populated=[name for name in candidates if db.execute('SELECT 1 FROM "'+name.replace('"','""')+'" LIMIT 1').fetchone()]
    if not populated:
        return None
    marker=db.execute("SELECT value FROM settings WHERE key='shop.enterprise_backup.v1'").fetchone()
    if marker:
        result=json.loads(marker[0])
        path=Path(result['path'])
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=result['sha256']:
            raise ValueError('기존 기업 백업 파일이 없거나 손상되었습니다. 자료를 변경하지 않았습니다.')
        return result
    source=next((row[2] for row in db.execute('PRAGMA database_list') if row[1]=='main'),None)
    if directory is None:
        if not source:
            raise ValueError('메모리 원장 백업에는 별도 경로가 필요합니다.')
        directory=Path(source).parent/'backups'
    directory=Path(directory)
    directory.mkdir(parents=True,exist_ok=True)
    stamp=int(time.time())
    path=directory/f'enterprise-before-shops-{stamp}-{time.time_ns()}.sqlite3'
    with closing(sqlite3.connect(path)) as target:
        db.backup(target)
        if target.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
            raise ValueError('기업 자료 백업 무결성 검사에 실패했습니다.')
    result={'path':str(path.resolve()),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'created_at':stamp,'tables':populated}
    with db:
        db.execute("INSERT INTO settings(key,value,description) VALUES ('shop.enterprise_backup.v1',?,'상점 개편 전 기업 자료 스냅샷')",(json.dumps(result,ensure_ascii=False),))
    return result
