"""기존 국가 역사 원장과 기념일·확정 사건의 중복 없는 공개 대기를 관리한다."""

from datetime import datetime, timedelta
import json

from util.moderation import transaction
from util.national_calendar import KST, calendar_day, table_exists


def migrate_history(db, stamp):
    """기존 역사를 유지하고 출처 고유키·전송 상태·기념일 처리 위치만 추가한다."""
    with transaction(db) as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS national_history_sources(
            source_key TEXT PRIMARY KEY,history_id INTEGER NOT NULL UNIQUE REFERENCES history(id))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS national_publications(
            id INTEGER PRIMARY KEY AUTOINCREMENT,source_key TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL,history_id INTEGER REFERENCES history(id),payload TEXT NOT NULL,
            due_at INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',
            channel_id INTEGER,message_id INTEGER,attempt_at INTEGER,
            next_run INTEGER NOT NULL DEFAULT 0,error TEXT)''')
        day = datetime.fromtimestamp(stamp, KST).strftime('%Y-%m-%d')
        cursor.execute("INSERT OR IGNORE INTO settings(key,value,description) VALUES ('national.calendar.last_day',?,'기념일 마지막 처리 날짜')", (day,))


def record_history(cursor, source, kind, title, description, stamp, republic=None, department=None, related=None):
    """확정 사건의 역사 기록을 출처당 한 번만 저장하고 과거 공화국 자료를 보존한다."""
    previous = cursor.execute('SELECT history_id FROM national_history_sources WHERE source_key=?', (source,)).fetchone()
    if previous:
        return previous[0]
    if republic is None:
        row = cursor.execute('''SELECT id FROM republics WHERE established_at<=? AND
            (ended_at IS NULL OR ended_at>?) ORDER BY established_at DESC LIMIT 1''', (stamp, stamp)).fetchone()
        republic = row[0] if row else None
    cursor.execute('''INSERT INTO history(republic_id,event_type,title,description,department,related_id,created_at)
        VALUES (?,?,?,?,?,?,?)''', (republic, kind, title, description, department, related, stamp))
    ident = cursor.lastrowid
    cursor.execute('INSERT INTO national_history_sources VALUES (?,?)', (source, ident))
    return ident


def collect_confirmed_events(db):
    """과거 기관 원장은 재처리하지 않고 신규 사건 발행자의 명시적 기록을 사용한다."""
    return


def collect_anniversaries(db, stamp):
    """최종 처리 날짜부터 기념 축사와 정오 역사 기록을 날짜순으로 복구한다."""
    with transaction(db) as cursor:
        last = cursor.execute("SELECT value FROM settings WHERE key='national.calendar.last_day'").fetchone()
        current = datetime.strptime(last[0], '%Y-%m-%d').replace(tzinfo=KST)
        today = datetime.fromtimestamp(stamp, KST).replace(hour=0, minute=0, second=0, microsecond=0)
        processed = 0
        while current <= today and processed < 31:
            midnight = int(current.timestamp())
            value = calendar_day(cursor, midnight)
            for item in value['holidays']:
                key = f'greeting:{value["day"]}:{item["id"]}'
                payload = dict(title='🎉 ' + item['name'], description=item['greeting'] +
                    '\n\n공휴일 혜택: 일일 지원금 200 Nex · 출석 기본 보상 20 Nex\n'
                    f'상점은 당일 변동 가격 기준 최고 {value["discount_percent"]}% 할인입니다.\n'
                    '겹치는 공휴일의 지원금·출석 혜택은 중복되지 않습니다.')
                cursor.execute('''INSERT OR IGNORE INTO national_publications
                    (source_key,kind,payload,due_at) VALUES (?,'greeting',?,?)''', (key, json.dumps(payload, ensure_ascii=False), midnight))
            noon = midnight + 12 * 3600
            if noon <= stamp:
                from util.national_calendar import holidays_on
                for item in holidays_on(cursor, noon):
                    if item['id'] in ('founding', 'republic'):
                        republic = cursor.execute('''SELECT * FROM republics WHERE established_at<=?
                            AND (ended_at IS NULL OR ended_at>?) ORDER BY established_at DESC LIMIT 1''', (noon, noon)).fetchone()
                        record_history(cursor, f'anniversary:{item["id"]}:{value["day"]}:{republic["id"] if republic else 0}',
                            'anniversary', item['name'], item['greeting'] +
                            (f'\n{republic["name"]}의 기념일을 기록합니다.' if republic else ''), noon,
                            republic['id'] if republic else None)
            cursor.execute("UPDATE settings SET value=? WHERE key='national.calendar.last_day'", (current.strftime('%Y-%m-%d'),))
            current += timedelta(days=1)
            processed += 1


def queue_history(db):
    """기존·신규 역사 모두 동일한 불변 기록 번호로 공개 전송을 한 번만 예약한다."""
    with transaction(db) as cursor:
        rows = cursor.execute('''SELECT h.* FROM history h WHERE NOT EXISTS(
            SELECT 1 FROM national_publications p WHERE p.history_id=h.id) ORDER BY h.created_at,h.id LIMIT 100''').fetchall()
        for row in rows:
            day = datetime.fromtimestamp(row['created_at'], KST).strftime('%Y/%m/%d')
            payload = dict(title=f'{day}, {row["title"]}'[:256],
                           description='국가 역사에 기록되었습니다. 아래 버튼으로 자세한 설명을 확인하세요.')
            cursor.execute('''INSERT OR IGNORE INTO national_publications
                (source_key,kind,history_id,payload,due_at) VALUES (?,'history',?,?,?)''',
                (f'history:{row["id"]}', row['id'], json.dumps(payload, ensure_ascii=False), row['created_at']))
