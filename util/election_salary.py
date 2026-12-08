"""선출직의 KST 자정 급여를 당시 재직 기록에서 생성하고 신규 발행한다."""

import json

from util.economy import midnight,next_midnight,move_money,account_balance,MAX_BALANCE
from util.moderation import transaction,audit_change
from util.db_utils import add_column

SALARY_OFFICES=('president','vice_president','speaker','deputy_speaker','governor')
KIND_FOR={'president':'president','vice_president':'president','speaker':'parliament',
    'deputy_speaker':'parliament','governor':'governor'}


def salary_rates(config):
    """확정된 다섯 직책의 정수 급여만 허용하고 미확정 직책을 자동 추가하지 않는다."""
    values=config['daily_salaries']
    result={}
    for office in SALARY_OFFICES:
        value=values.get(office)
        if type(value) is not int or not 0<=value<=10**12:
            raise ValueError(f'공직자 급여 {office}는 0~1조 사이 정수 Nex여야 합니다.')
        result[office]=value
    return result


def migrate_salary(db,stamp,config):
    """재직·경제 원장을 보존하며 지급 의무·요율 이력·처리 위치를 추가한다."""
    rates=salary_rates(config)
    with transaction(db) as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_salary_rates(effective_at INTEGER PRIMARY KEY,
            rates TEXT NOT NULL,observed_at INTEGER NOT NULL)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_salary_dues(id INTEGER PRIMARY KEY AUTOINCREMENT,
            office TEXT NOT NULL,department INTEGER NOT NULL DEFAULT 0,due_at INTEGER NOT NULL,
            official_id INTEGER REFERENCES officials(id),user_id INTEGER REFERENCES citizens(user_id),
            amount INTEGER CHECK(amount>=0),status TEXT NOT NULL DEFAULT 'pending',error TEXT,
            created_at INTEGER NOT NULL,paid_at INTEGER,request_key TEXT NOT NULL UNIQUE,
            UNIQUE(office,department,due_at))''')
        cursor.execute('''CREATE UNIQUE INDEX IF NOT EXISTS election_salary_user_day
            ON election_salary_dues(user_id,due_at) WHERE status='paid' ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS election_salary_pending ON election_salary_dues(status,due_at,id)')
        add_column(cursor,'election_salary_dues','next_attempt_at','INTEGER NOT NULL DEFAULT 0')
        first=cursor.execute("SELECT 1 FROM settings WHERE key='election.salary.started_at'").fetchone()
        if first is None:
            cursor.execute("INSERT INTO settings(key,value,description) VALUES ('election.salary.started_at',?,'선출직 급여 최초 연결 시각')",(str(stamp),))
            cursor.execute('INSERT OR IGNORE INTO election_salary_rates VALUES (?,?,?)',
                (midnight(stamp),json.dumps(rates,sort_keys=True),stamp))
            cursor.execute('''INSERT OR IGNORE INTO scheduler(task_name,last_run,next_run,interval_seconds,enabled)
                VALUES ('election.salary',NULL,?,86400,1)''',(midnight(stamp),))


def observe_salary_rates(db,stamp,config):
    """설정 변경을 관측 이후의 다음 자정부터 적용하고 과거 미지급액은 재평가하지 않는다."""
    encoded=json.dumps(salary_rates(config),sort_keys=True)
    with transaction(db) as cursor:
        last=cursor.execute('SELECT * FROM election_salary_rates ORDER BY effective_at DESC LIMIT 1').fetchone()
        if last is None:
            raise ValueError('공직자 급여 요율 이력이 없습니다.')
        if last['rates']==encoded:
            return
        effective=next_midnight(stamp)
        cursor.execute('''INSERT INTO election_salary_rates VALUES (?,?,?) ON CONFLICT(effective_at)
            DO UPDATE SET rates=excluded.rates,observed_at=excluded.observed_at''',(effective,encoded,stamp))
        audit_change(cursor,0,'공직자 급여 설정 변경',f'적용 시각 {effective} / '+encoded)


def salary_barrier(cursor,office,region,due):
    """급여일의 당선·취임이 미확정이면 공석으로 단정하지 않고 해당 직책만 보류한다."""
    rows=cursor.execute('''SELECT e.*,t.status AS transition_status FROM elections e
        LEFT JOIN election_office_transitions t ON t.election_id=e.id
        WHERE e.election_type=? AND COALESCE(e.department,0)=? AND e.term_start<=? AND e.term_end>?
        AND e.status NOT IN ('void','cancelled') ORDER BY e.term_start DESC,e.id DESC''',
        (KIND_FOR[office],region,due,due)).fetchall()
    for election in rows:
        if election['status']=='runoff':
            continue
        if election['status']!='finalized' or election['transition_status']!='done':
            return '급여일의 개표·취임 또는 중단 검토 처리 대기'
    return None


def prepare_salary_day(db,until,processed_at):
    """다음 예정 자정의 열네 직책 지급 의무와 처리 위치를 한 트랜잭션으로 저장한다."""
    with transaction(db) as cursor:
        job=cursor.execute("SELECT * FROM scheduler WHERE task_name='election.salary'").fetchone()
        if not job or not job['enabled'] or job['next_run'] is None or job['next_run']>until:
            return False
        due=job['next_run']
        for office in SALARY_OFFICES:
            for region in (range(1,11) if office=='governor' else [0]):
                key=f'election-salary:{office}:{region}:{due}'
                cursor.execute('''INSERT OR IGNORE INTO election_salary_dues(office,department,due_at,
                    created_at,request_key) VALUES (?,?,?,?,?)''',(office,region,due,processed_at,key))
        cursor.execute("UPDATE scheduler SET last_run=?,next_run=? WHERE task_name='election.salary'",(due,next_midnight(due)))
        return True


def resolve_salary_due(cursor,due,stamp):
    """당시 재직자 한 명과 당시 요율을 고정하며 공석·중복 재직·미확정을 구분한다."""
    barrier=salary_barrier(cursor,due['office'],due['department'],due['due_at'])
    if barrier:
        cursor.execute('UPDATE election_salary_dues SET error=? WHERE id=?',(barrier,due['id']))
        return False
    rows=cursor.execute('''SELECT * FROM officials WHERE election_office=? AND COALESCE(department,0)=?
        AND term_start<=? AND (term_end IS NULL OR term_end>?)
        AND (ended_at IS NULL OR ended_at>?) AND (is_active=1 OR ended_at IS NOT NULL)''',
        (due['office'],due['department'],due['due_at'],due['due_at'],due['due_at'])).fetchall()
    if len(rows)>1:
        cursor.execute('UPDATE election_salary_dues SET error=? WHERE id=?',('동일 시각의 직책 재직 이력 중복 · 운영자 확인 필요',due['id']))
        return False
    if not rows:
        cursor.execute("UPDATE election_salary_dues SET status='vacant',amount=0,error=NULL WHERE id=?",(due['id'],))
        return False
    official=rows[0]
    # 현재 퇴장 상태여도 지급일 당시 재적했다면 보존된 개인 계좌로 미지급액을 지급한다.
    registered=cursor.execute('''SELECT 1 FROM economy_account_periods WHERE user_id=? AND starts_at<=?
        AND (ends_at IS NULL OR ends_at>?)''',(official['user_id'],due['due_at'],due['due_at'])).fetchone()
    if not registered:
        cursor.execute("UPDATE election_salary_dues SET status='ineligible',amount=0,error=? WHERE id=?",('급여일 당시 시민 재적 기간 아님',due['id']))
        return False
    concurrent=cursor.execute('''SELECT 1 FROM officials WHERE user_id=? AND id!=? AND election_office IS NOT NULL
        AND term_start<=? AND (term_end IS NULL OR term_end>?) AND (ended_at IS NULL OR ended_at>?)
        AND (is_active=1 OR ended_at IS NOT NULL)''',
        (official['user_id'],official['id'],due['due_at'],due['due_at'],due['due_at'])).fetchone()
    if concurrent:
        cursor.execute('UPDATE election_salary_dues SET error=? WHERE id=?',('동일 시민의 선출직 겸임 이력 충돌 · 중복 지급 보류',due['id']))
        return False
    rate=cursor.execute('SELECT rates FROM election_salary_rates WHERE effective_at<=? ORDER BY effective_at DESC LIMIT 1',(due['due_at'],)).fetchone()
    if rate is None:
        cursor.execute('UPDATE election_salary_dues SET error=? WHERE id=?',('급여일의 요율 이력 없음',due['id']))
        return False
    amount=json.loads(rate[0])[due['office']]
    cursor.execute('UPDATE election_salary_dues SET official_id=?,user_id=?,amount=?,error=NULL WHERE id=?',
        (official['id'],official['user_id'],amount,due['id']))
    return True


def pay_salary_dues(db,until,processed_at,limit=140):
    """지급일 순으로 재직과 금액을 확정하고 급여 발행·거래·완료를 원자 처리한다."""
    paid=0
    with transaction(db) as cursor:
        rows=cursor.execute("SELECT * FROM election_salary_dues WHERE status='pending' AND due_at<=? AND next_attempt_at<=? ORDER BY due_at,id LIMIT ?",(until,processed_at,limit)).fetchall()
        for original in rows:
            cursor.execute('UPDATE election_salary_dues SET next_attempt_at=? WHERE id=?',(processed_at+120,original['id']))
            if original['user_id'] is None and not resolve_salary_due(cursor,original,processed_at):
                continue
            due=cursor.execute('SELECT * FROM election_salary_dues WHERE id=?',(original['id'],)).fetchone()
            if cursor.execute("SELECT 1 FROM election_salary_dues WHERE user_id=? AND due_at=? AND status='paid'",(due['user_id'],due['due_at'])).fetchone():
                cursor.execute('UPDATE election_salary_dues SET error=? WHERE id=?',('동일 시민·날짜 급여가 이미 지급되어 중복 지급 보류',due['id']))
                continue
            if account_balance(cursor,f'user:{due["user_id"]}')>MAX_BALANCE-due['amount']:
                cursor.execute('UPDATE election_salary_dues SET error=? WHERE id=?',('계좌 최대 잔액 초과 · 지급 대기',due['id']))
                continue
            move_money(cursor,'mint',f'user:{due["user_id"]}',due['amount'],'salary',due['request_key'],processed_at,
                f'공직 급여 · {due["office"]} · 지역 {due["department"]} · 기본 지원금 별도',effective_at=due['due_at'])
            cursor.execute("UPDATE election_salary_dues SET status='paid',paid_at=?,error=NULL WHERE id=?",(processed_at,due['id']))
            cursor.execute('UPDATE officials SET last_salary=MAX(COALESCE(last_salary,0),?) WHERE id=?',(due['due_at'],due['official_id']))
            audit_change(cursor,0,'공직자 급여 신규 발행',f'급여 #{due["id"]} / 사용자 {due["user_id"]} / {due["amount"]} Nex / 지급일 {due["due_at"]}')
            paid+=1
    return paid


def catch_up_salaries(db,stamp,config,max_days=7):
    """지급 위치와 미지급 원장을 사용하여 짧은 묶음으로 오프라인 급여를 복구한다."""
    if not config['enabled']:
        return dict(days=0,paid=0,pending=0)
    observe_salary_rates(db,stamp,config)
    days=0
    while days<max_days and prepare_salary_day(db,stamp,stamp):
        days+=1
    paid=pay_salary_dues(db,stamp,stamp)
    pending=db.execute("SELECT COUNT(*) FROM election_salary_dues WHERE status='pending' AND due_at<=?",(stamp,)).fetchone()[0]
    return dict(days=days,paid=paid,pending=pending)
