"""가상 탈옥 추첨·형기 정지·시간별 재검거를 SQLite에 영구 기록한다."""

import json
import random

from util.civic_runtime import execution_pending
from util.moderation import transaction, audit_change

HOUR = 3600


def migrate_escapes(db):
    """기존 형기를 변경하지 않고 탈옥·추첨·남은 형기 보조 테이블을 추가한다."""
    with transaction(db) as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS prison_escapes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,escaped_at INTEGER NOT NULL,
            last_check_at INTEGER NOT NULL,next_check_at INTEGER NOT NULL,captured_at INTEGER,
            status TEXT NOT NULL DEFAULT 'escaped',fugitive_role_id INTEGER NOT NULL,citizen_role_id INTEGER NOT NULL,
            role_sync_pending INTEGER NOT NULL DEFAULT 1,news_status TEXT NOT NULL DEFAULT 'pending',
            news_channel_id INTEGER,message_id INTEGER,news_attempt_at INTEGER,error TEXT)''')
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS prison_one_escape ON prison_escapes(user_id) WHERE status='escaped'")
        cursor.execute('''CREATE TABLE IF NOT EXISTS prison_escape_sentences(
            escape_id INTEGER NOT NULL,action_id INTEGER NOT NULL,remaining_seconds INTEGER,
            original_ends_at INTEGER,PRIMARY KEY(escape_id,action_id))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS prison_escape_attempts(
            request_id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL,attempted_at INTEGER NOT NULL,result TEXT NOT NULL)''')
        cursor.execute('CREATE INDEX IF NOT EXISTS prison_escape_cooldown ON prison_escape_attempts(user_id,attempted_at)')
        cursor.execute('''CREATE TABLE IF NOT EXISTS prison_recapture_draws(
            escape_id INTEGER NOT NULL,due_at INTEGER NOT NULL,captured INTEGER NOT NULL,PRIMARY KEY(escape_id,due_at))''')


def active_escape(cursor, user):
    """감옥 기능을 아직 로드하지 않은 경우도 안전하게 현재 탈옥 상태를 조회한다."""
    if cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prison_escapes'").fetchone() is None:
        return None
    row = cursor.execute("SELECT * FROM prison_escapes WHERE user_id=? AND status='escaped'", (user,)).fetchone()
    return dict(row) if row else None


def attempt_escape(db, request, user, guild_id, stamp, fugitive_role, citizen_role, draw=None):
    """요청·사용자 쿨타임을 검증하고 성공 시 모든 유효 형기의 남은 시간을 저장한다."""
    draw = draw or random.SystemRandom().randrange
    with transaction(db) as cursor:
        prior = cursor.execute('SELECT user_id,result FROM prison_escape_attempts WHERE request_id=?', (request,)).fetchone()
        if prior:
            if prior['user_id'] != user:
                raise ValueError('다른 사용자의 탈옥 요청입니다.')
            return json.loads(prior['result'])
        if execution_pending(cursor, user):
            raise ValueError('예약 제재 대기 중에는 탈옥할 수 없습니다.')
        if active_escape(cursor, user):
            raise ValueError('이미 탈옥 중입니다.')
        last = cursor.execute('SELECT MAX(attempted_at) FROM prison_escape_attempts WHERE user_id=?', (user,)).fetchone()[0]
        if last is not None and stamp < last + HOUR:
            raise ValueError(f'탈옥은 1시간마다 시도할 수 있습니다. 다음 시도: <t:{last+HOUR}:R>')
        rows = cursor.execute('''SELECT p.* FROM prison_sentences p JOIN moderation_actions a ON a.id=p.action_id
            WHERE p.user_id=? AND a.guild_id=? AND p.active=1 AND (p.ends_at IS NULL OR p.ends_at>?)
            AND a.sanction_status='success' AND a.is_revoked=0 AND a.is_false_positive=0 ORDER BY p.action_id''', (user, guild_id, stamp)).fetchall()
        if not rows:
            raise ValueError('현재 복역 중인 감옥 형기가 없습니다.')
        success = draw(100) == 0
        result = dict(success=success,next_attempt_at=stamp+HOUR)
        if success:
            escape_id = cursor.execute('''INSERT INTO prison_escapes
                (user_id,escaped_at,last_check_at,next_check_at,fugitive_role_id,citizen_role_id)
                VALUES (?,?,?,?,?,?)''', (user, stamp, stamp, stamp+HOUR, fugitive_role, citizen_role)).lastrowid
            for row in rows:
                remaining = None if row['ends_at'] is None else max(0, row['ends_at']-stamp)
                cursor.execute('INSERT INTO prison_escape_sentences VALUES (?,?,?,?)', (escape_id,row['action_id'],remaining,row['ends_at']))
                cursor.execute('UPDATE prison_sentences SET ends_at=NULL WHERE action_id=?', (row['action_id'],))
                cursor.execute('UPDATE punishments SET expires_at=NULL WHERE id=(SELECT punishment_id FROM moderation_actions WHERE id=?)', (row['action_id'],))
            cursor.execute('UPDATE prison_states SET next_run=0 WHERE user_id=?', (user,))
            result['escape_id'] = escape_id
        cursor.execute('INSERT INTO prison_escape_attempts VALUES (?,?,?,?)', (request,user,stamp,json.dumps(result)))
        audit_change(cursor,user,'탈옥 성공' if success else '탈옥 실패',f'요청 {request} · 성공 확률 1%',user)
        return result


def resume_sentences(cursor, escape, stamp, status='recaptured'):
    """저장된 남은 형기를 재검거 예정 시각부터 재개하며 추가 형량을 부과하지 않는다."""
    rows = cursor.execute('''SELECT s.* FROM prison_escape_sentences s JOIN prison_sentences p ON p.action_id=s.action_id
        JOIN moderation_actions a ON a.id=p.action_id WHERE s.escape_id=? AND p.active=1
        AND a.is_revoked=0 AND a.is_false_positive=0''', (escape['id'],)).fetchall()
    for row in rows:
        end = None if row['remaining_seconds'] is None else stamp+max(0, row['remaining_seconds'])
        if end is not None and end >= 2**63:
            raise ValueError('남은 형기가 처리 가능한 범위를 초과했습니다. 관리자에게 문의해주세요.')
        cursor.execute('UPDATE prison_sentences SET ends_at=? WHERE action_id=?', (end,row['action_id']))
        cursor.execute('UPDATE punishments SET expires_at=? WHERE id=(SELECT punishment_id FROM moderation_actions WHERE id=?)', (end,row['action_id']))
    cursor.execute('UPDATE prison_escapes SET status=?,captured_at=?,role_sync_pending=1 WHERE id=?', (status,stamp,escape['id']))
    cursor.execute('UPDATE prison_states SET next_run=0 WHERE user_id=?', (escape['user_id'],))
    audit_change(cursor,escape['user_id'],'탈옥 재검거' if status=='recaptured' else '탈옥 중 제재 종료',
                 f"탈옥 #{escape['id']} · 남은 형기 재개 · 시각 {stamp} · 추가 형량 없음",escape['user_id'])


def advance_recapture(db, user, stamp, draw=None):
    """누락된 매시간 추첨을 날짜순으로 처리하고 최초 당첨 시점에만 복역을 재개한다."""
    draw = draw or random.SystemRandom().randrange
    with transaction(db) as cursor:
        escape = active_escape(cursor,user)
        if not escape:
            return None
        valid = cursor.execute('''SELECT p.action_id FROM prison_sentences p JOIN moderation_actions a ON a.id=p.action_id
            WHERE p.user_id=? AND p.active=1 AND a.is_revoked=0 AND a.is_false_positive=0''',(user,)).fetchall()
        if not valid:
            resume_sentences(cursor,escape,stamp,'closed')
        elif any(cursor.execute('SELECT 1 FROM prison_escape_sentences WHERE escape_id=? AND action_id=?',
                              (escape['id'],row[0])).fetchone() is None for row in valid):
            # 새 수감 명령은 별개 제재이며 기존 탈옥 형기만 원래 잔여 시간으로 재개한다.
            resume_sentences(cursor,escape,stamp)
        else:
            due = escape['next_check_at']
            while due <= stamp:
                captured = draw(100) == 0
                cursor.execute('INSERT INTO prison_recapture_draws VALUES (?,?,?)',(escape['id'],due,int(captured)))
                cursor.execute('UPDATE prison_escapes SET last_check_at=?,next_check_at=? WHERE id=?',(due,due+HOUR,escape['id']))
                if captured:
                    resume_sentences(cursor,escape,due)
                    break
                due += HOUR
        return dict(cursor.execute('SELECT * FROM prison_escapes WHERE id=?',(escape['id'],)).fetchone())


def paused_remaining(cursor, user, action_id):
    """관리자 감형이 유한 탈옥 형기를 무기징역으로 오해하지 않도록 원래 잔여 시간을 조회한다."""
    escape = active_escape(cursor,user)
    if not escape:
        return None
    row = cursor.execute('SELECT remaining_seconds FROM prison_escape_sentences WHERE escape_id=? AND action_id=?',
                         (escape['id'],action_id)).fetchone()
    return dict(escape_id=escape['id'],remaining=row[0]) if row else None
