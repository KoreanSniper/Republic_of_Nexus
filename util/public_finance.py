"""국고 폐지 이후 공공 수입 소각·지출 신규 발행 정책을 연결한다."""

import json

from util.moderation import transaction


def treasury_retired(cursor):
    """전환된 운영 원장과 전환 이전 보관 원장의 자금 처리를 구별한다."""
    row = cursor.execute("SELECT value FROM settings WHERE key='finance.mode'").fetchone()
    return row is not None and row[0] == 'mint_burn'


def retire_treasury(db, stamp):
    """기존 국고 잔액·장부를 보관하고 이후 공공 자금 흐름만 발행·소각으로 전환한다."""
    with transaction(db) as cursor:
        if cursor.execute("SELECT 1 FROM settings WHERE key='finance.treasury_archive'").fetchone() is None:
            row = cursor.execute('SELECT * FROM treasury WHERE id=1').fetchone()
            archive = dict(row) if row else {}
            archive['retired_at'] = stamp
            cursor.execute("INSERT INTO settings VALUES ('finance.treasury_archive',?,'폐지 시 국고 보관 기록')",
                           (json.dumps(archive,ensure_ascii=False),))
        cursor.execute("""INSERT INTO settings VALUES ('finance.mode','mint_burn','공공 수입 소각·지출 신규 발행')
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""")
        row = cursor.execute("SELECT value FROM settings WHERE key='economy.policy'").fetchone()
        if row:
            policy = json.loads(row[0])
            policy['funding'] = 'mint'
            cursor.execute("UPDATE settings SET value=? WHERE key='economy.policy'",(json.dumps(policy),))


def public_accounts(cursor, source, destination):
    """기존 공공 거래 호출을 신규 발행 출처·소각 목적지로 바꿔 기록까지 일치시킨다."""
    if treasury_retired(cursor):
        source = 'mint' if source == 'treasury' else source
        destination = 'sink' if destination == 'treasury' else destination
    return source, destination
