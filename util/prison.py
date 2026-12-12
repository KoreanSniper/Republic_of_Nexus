"""감옥 버튼의 형기 차감을 트랜잭션과 고유 요청 번호로 처리한다."""

import json

from util.civic_runtime import execution_pending
from util.moderation import transaction, audit_change
from util.prison_escape import active_escape


def shorten_sentence(db, request_id, user_id, guild_id, now):
    """본인의 유효한 모든 유한 형기를 5초 앞당기며 중복 요청은 재차 차감하지 않는다."""
    with transaction(db) as cursor:
        previous = cursor.execute('SELECT * FROM prison_button_requests WHERE request_id=?', (request_id,)).fetchone()
        if previous:
            if previous['user_id'] != user_id:
                raise ValueError('다른 사용자의 감옥 요청입니다.')
            return json.loads(previous['result'])
        if execution_pending(cursor, user_id):
            raise ValueError('예약 제재 대기 중에는 형기를 줄일 수 없습니다.')
        if active_escape(cursor, user_id):
            raise ValueError('탈옥 중에는 형기가 정지되어 형기 단축 버튼을 사용할 수 없습니다.')
        rows = cursor.execute("SELECT p.* FROM prison_sentences p JOIN moderation_actions a ON a.id=p.action_id WHERE p.user_id=? AND a.guild_id=? AND p.active=1 AND (p.ends_at IS NULL OR p.ends_at>?) AND a.sanction_status='success' AND a.is_revoked=0 AND a.is_false_positive=0 ORDER BY p.started_at,p.action_id", (user_id, guild_id, now)).fetchall()
        if not rows:
            raise ValueError('줄일 수 있는 감옥 형기가 없습니다.')
        if any(row['ends_at'] is None for row in rows):
            raise ValueError('무기징역은 5초 차감할 수 없습니다. 관리자의 전체 해제가 필요합니다.')
        old_end = max(row['ends_at'] for row in rows)
        for row in rows:
            end = max(now, row['ends_at'] - 5)
            cursor.execute('UPDATE prison_sentences SET ends_at=?,active=? WHERE action_id=?', (end, int(end > now), row['action_id']))
            cursor.execute('UPDATE moderation_actions SET timeout_seconds=? WHERE id=?', (max(0, end - row['started_at']), row['action_id']))
            cursor.execute('UPDATE punishments SET duration=?,expires_at=? WHERE id=(SELECT punishment_id FROM moderation_actions WHERE id=?)', (max(0, end - row['started_at']), end, row['action_id']))
        result = {'reduced': min(5, old_end - now), 'ends_at': max(now, old_end - 5)}
        cursor.execute('UPDATE prison_states SET next_run=0 WHERE user_id=?', (user_id,))
        cursor.execute('INSERT INTO prison_button_requests VALUES (?,?,?,?)', (request_id, user_id, json.dumps(result), now))
        audit_change(cursor, user_id, '감옥 버튼 형기 단축', f"요청 {request_id} · {result['reduced']}초 · 종료 {result['ends_at']}", user_id)
        return result
