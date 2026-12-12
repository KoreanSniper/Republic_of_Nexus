"""출석·복구·중단 보상을 정수 원장과 소수 보상 적립으로 처리한다."""

import json
import uuid
from util.config_values import nex_value

from util.economy import DAY, midnight, active_account, move_money
from util.moderation import transaction

HEARTBEAT_SECONDS = 30


def migrate_attendance(db):
    """기존 시민 재산을 보존하고 출석·잔여 보상·복구·중단 처리 테이블을 만든다."""
    with transaction(db) as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS attendance_records(
            user_id INTEGER NOT NULL REFERENCES citizens(user_id),day INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('normal','recovered','offline')),
            streak INTEGER NOT NULL,reward_streak INTEGER NOT NULL,reward_tenths INTEGER NOT NULL,
            paid_nex INTEGER NOT NULL,created_at INTEGER NOT NULL,PRIMARY KEY(user_id,day))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS attendance_fractions(
            user_id INTEGER PRIMARY KEY REFERENCES citizens(user_id),tenths INTEGER NOT NULL CHECK(tenths BETWEEN 0 AND 9))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS attendance_repairs(
            id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,days TEXT NOT NULL,cost INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,status TEXT NOT NULL,result TEXT)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS attendance_runtime(
            id INTEGER PRIMARY KEY CHECK(id=1),last_healthy_at INTEGER NOT NULL)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS attendance_offline_days(
            day INTEGER PRIMARY KEY,status TEXT NOT NULL DEFAULT 'pending',last_user_id INTEGER NOT NULL DEFAULT 0)''')


def tenths_text(value):
    """부동소수점 없이 십분의 일 Nex 정수를 정확한 표시 문자열로 바꾼다."""
    return f'{value // 10:,}.{value % 10}'


def recompute_streaks(cursor, user):
    """복구로 연결된 과거 출석의 연속 일수만 재계산하고 지급 보상은 바꾸지 않는다."""
    previous, streak = None, 0
    for row in cursor.execute('SELECT day FROM attendance_records WHERE user_id=? ORDER BY day', (user,)).fetchall():
        day = row[0]
        streak = streak + 1 if previous is not None and day == previous + DAY else 1
        cursor.execute('UPDATE attendance_records SET streak=? WHERE user_id=? AND day=?', (streak, user, day))
        previous = day


def record_attendance(cursor, user, day, kind, stamp):
    """날짜별 기록·정수 지급·소수분 적립을 호출자의 트랜잭션 안에서 한 번만 처리한다."""
    existing = cursor.execute('SELECT * FROM attendance_records WHERE user_id=? AND day=?', (user, day)).fetchone()
    if existing:
        return False
    previous = cursor.execute('SELECT streak FROM attendance_records WHERE user_id=? AND day=?', (user, day-DAY)).fetchone()
    streak = previous[0] + 1 if previous else 1
    from util.national_calendar import calendar_day
    reward = 0 if kind == 'recovered' else calendar_day(cursor, day)['attendance_base'] * 10 + streak*nex_value('attendance.streak_bonus_tenths')
    paid = 0
    if reward:
        cursor.execute('INSERT OR IGNORE INTO attendance_fractions VALUES (?,0)', (user,))
        fraction = cursor.execute('SELECT tenths FROM attendance_fractions WHERE user_id=?', (user,)).fetchone()[0]
        paid, residual = divmod(reward + fraction, 10)
        move_money(cursor, 'mint', f'user:{user}', paid, 'attendance_reward', f'attendance:{user}:{day}',
                   stamp, f'출석 {streak}일차 ({kind}) · 보상 {tenths_text(reward)} Nex', effective_at=day)
        cursor.execute('UPDATE attendance_fractions SET tenths=? WHERE user_id=?', (residual, user))
    cursor.execute('INSERT INTO attendance_records VALUES (?,?,?,?,?,?,?,?)',
                   (user, day, kind, streak, streak, reward, paid, stamp))
    if kind=='normal':
        from util.xp import award_activity
        award_activity(cursor,user,'attendance',f'xp:attendance:{user}:{day}',stamp)
    recompute_streaks(cursor, user)
    return True


def attendance_result(cursor, user, day):
    """출석 결과와 현재 적립 소수분을 함께 조회한다."""
    row = dict(cursor.execute('SELECT * FROM attendance_records WHERE user_id=? AND day=?', (user, day)).fetchone())
    fraction = cursor.execute('SELECT tenths FROM attendance_fractions WHERE user_id=?', (user,)).fetchone()
    row['fraction_tenths'] = fraction[0] if fraction else 0
    return row


def check_in(db, user, stamp):
    """활성 시민의 오늘 출석을 원자적으로 처리하고 중복 요청은 기존 결과로 돌려준다."""
    with transaction(db) as cursor:
        active_account(cursor, user)
        day = midnight(stamp)
        created = record_attendance(cursor, user, day, 'normal', stamp)
        return dict(attendance_result(cursor, user, day), created=created)


def registered_on(cursor, user, day):
    """유료 복구 날짜에 시민 등록 기간이 일부라도 겹쳤는지 확인한다."""
    return cursor.execute('''SELECT 1 FROM economy_account_periods WHERE user_id=?
        AND starts_at<? AND (ends_at IS NULL OR ends_at>?) LIMIT 1''', (user, day+DAY, day)).fetchone() is not None


def repair_days(cursor, user, stamp):
    """최근 칠 일에서 가장 최근의 연속 미출석을 최대 삼 일까지 선택한다."""
    today = midnight(stamp)
    days = []
    for day in range(today-DAY, today-8*DAY, -DAY):
        present = cursor.execute('SELECT 1 FROM attendance_records WHERE user_id=? AND day=?', (user, day)).fetchone()
        eligible = registered_on(cursor, user, day)
        if present or not eligible:
            if days:
                break
            continue
        days.append(day)
        if len(days) == 3:
            break
    if not days:
        raise ValueError('최근 7일 이내에 복구할 미출석 날짜가 없습니다.')
    # 확인을 반복해서 눌러 연속 복구 제한을 우회하지 못하게 기존 복구일도 합친다.
    existing = {row[0] for row in cursor.execute('''SELECT day FROM attendance_records
        WHERE user_id=? AND kind='recovered' AND day BETWEEN ? AND ?''',
        (user, min(days)-3*DAY, max(days)+3*DAY))}
    previous, run = None, 0
    for day in sorted(existing | set(days)):
        run = run+1 if previous is not None and previous+DAY == day else 1
        if run > 3:
            raise ValueError('복구된 날짜까지 합쳐 연속 3일까지만 복구할 수 있습니다.')
        previous = day
    return sorted(days)


def quote_repair(db, user, stamp):
    """선택한 날짜·비용을 오 분간 보관하고 아직 계좌에서 차감하지 않는다."""
    with transaction(db) as cursor:
        active_account(cursor, user)
        days = repair_days(cursor, user, stamp)
        ident = uuid.uuid4().hex
        cost = len(days)*nex_value('attendance.repair_cost_per_day')
        cursor.execute("INSERT INTO attendance_repairs VALUES (?,?,?,?,?,'quoted',NULL)",
                       (ident, user, json.dumps(days), cost, stamp+300))
        return dict(id=ident, days=days, cost=cost)


def confirm_repair(db, user, ident, stamp):
    """확인한 날짜가 여전히 같을 때만 복구비 국고 이전과 출석 기록을 함께 확정한다."""
    with transaction(db) as cursor:
        active_account(cursor, user)
        row = cursor.execute('SELECT * FROM attendance_repairs WHERE id=? AND user_id=?', (ident, user)).fetchone()
        if row is None:
            raise ValueError('본인의 출석 복구 확인창을 사용해주세요.')
        if row['status'] == 'done':
            return json.loads(row['result'])
        if row['expires_at'] <= stamp:
            raise ValueError('복구 확인 시간이 만료됐습니다. /출석복구를 다시 실행하세요.')
        days = json.loads(row['days'])
        if repair_days(cursor, user, stamp) != days:
            raise ValueError('미출석 날짜가 변경됐습니다. /출석복구를 다시 실행하세요.')
        move_money(cursor, f'user:{user}', 'treasury', row['cost'], 'attendance_repair',
                   f'attendance-repair:{ident}', stamp, '미출석 복구 · 보상 없음')
        for day in days:
            record_attendance(cursor, user, day, 'recovered', stamp)
        current = cursor.execute('SELECT streak FROM attendance_records WHERE user_id=? AND day IN (?,?) ORDER BY day DESC LIMIT 1',
                                 (user, midnight(stamp), midnight(stamp)-DAY)).fetchone()
        result = dict(days=days, cost=row['cost'], streak=current[0] if current else 0)
        cursor.execute("UPDATE attendance_repairs SET status='done',result=? WHERE id=?", (json.dumps(result), ident))
        return result


def resume_attendance(db, stamp):
    """마지막 정상 시각 뒤 완전히 중단된 날짜만 재시작 보상 대기열에 등록한다."""
    with transaction(db) as cursor:
        row = cursor.execute('SELECT last_healthy_at FROM attendance_runtime WHERE id=1').fetchone()
        if row:
            # 마지막 하트비트 직후에도 작동했을 가능성이 있는 삼십 초는 보수적으로 제외한다.
            first = midnight(row[0]+HEARTBEAT_SECONDS)+DAY
            for day in range(first, midnight(stamp), DAY):
                cursor.execute('INSERT OR IGNORE INTO attendance_offline_days(day) VALUES (?)', (day,))
        cursor.execute('''INSERT INTO attendance_runtime VALUES (1,?)
            ON CONFLICT(id) DO UPDATE SET last_healthy_at=MAX(last_healthy_at,excluded.last_healthy_at)''', (stamp,))


def save_heartbeat(db, stamp):
    """정상 연결 상태에서만 마지막 확인 시각을 단조 증가시켜 저장한다."""
    with transaction(db) as cursor:
        cursor.execute('UPDATE attendance_runtime SET last_healthy_at=MAX(last_healthy_at,?) WHERE id=1', (stamp,))


def process_offline_batch(db, stamp, limit=50):
    """가장 이른 중단 날짜의 당시 시민을 나눠 처리하고 진행 위치를 영구 저장한다."""
    with transaction(db) as cursor:
        job = cursor.execute("SELECT * FROM attendance_offline_days WHERE status='pending' ORDER BY day LIMIT 1").fetchone()
        if job is None:
            return False
        day = job['day']
        # 하루 전체에 걸쳐 등록 상태였던 시민만 대상이며 현재 재적 여부와 무관하다.
        users = cursor.execute('''SELECT DISTINCT c.user_id FROM citizens c JOIN economy_account_periods p ON p.user_id=c.user_id
            WHERE c.user_id>? AND c.joined_at<=? AND p.starts_at<=? AND (p.ends_at IS NULL OR p.ends_at>=?)
            ORDER BY c.user_id LIMIT ?''', (job['last_user_id'], day, day, day+DAY, limit)).fetchall()
        for user in users:
            record_attendance(cursor, user[0], day, 'offline', stamp)
        if users:
            cursor.execute('UPDATE attendance_offline_days SET last_user_id=? WHERE day=?', (users[-1][0], day))
        if len(users) < limit:
            cursor.execute("UPDATE attendance_offline_days SET status='done' WHERE day=?", (day,))
        return True
