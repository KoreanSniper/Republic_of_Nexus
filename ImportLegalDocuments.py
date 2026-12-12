"""토큰·봇 실행 없이 헌법 DB를 백업한 뒤 승인 문안을 설치한다."""

import sqlite3
import argparse
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from util.bot_instance_lock import NexusInstanceLock
from util.legal_documents import migrate_legal_documents
from util.legal_policy import migrate_legal_policy


def main():
    """실행 중인 Nexus와 충돌하지 않게 원문과 법률 절차 스키마만 갱신한다."""
    root = Path(__file__).resolve().parent
    parser=argparse.ArgumentParser(description='헌법 문서만 백업·설치합니다. 봇에 접속하지 않습니다.')
    parser.add_argument('--online',action='store_true',help='실행 중인 봇을 종료하지 않고 SQLite 백업·짧은 문서 거래만 수행합니다.')
    args=parser.parse_args()
    path = root / 'data/nexus.db'
    if not path.is_file():
        raise ValueError('기존 data/nexus.db가 없습니다. 봇 최초 실행 때 문안을 자동 설치합니다.')
    with (nullcontext() if args.online else NexusInstanceLock()):
        db = sqlite3.connect(path,timeout=30)
        db.row_factory = sqlite3.Row
        try:
            folder = root / 'data/backups'
            folder.mkdir(parents=True,exist_ok=True)
            backup = folder / ('before-legal-' + datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.db')
            with sqlite3.connect(backup) as target:
                db.backup(target)
            changed = migrate_legal_documents(db)
            migrate_legal_policy(db)
            print('헌법 DB 반영 완료' if changed else '기존 문안 버전을 유지하고 헌법·법률 표시 페이지를 동기화했습니다.')
            print('기존 DB 백업: ' + str(backup))
        finally:
            db.close()


if __name__ == '__main__':
    main()
