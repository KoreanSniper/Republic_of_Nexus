"""승인된 법률의 제재표·양정·근거를 기존 처벌 원장에 연결한다."""

import json
import re
import time


def migrate_legal_policy(db):
    """기존 제재를 건드리지 않고 법률 판단·확정·이의제기 기록을 추가한다."""
    with db:
        db.execute('''CREATE TABLE IF NOT EXISTS legal_assessments (
            id INTEGER PRIMARY KEY,request_id INTEGER NOT NULL UNIQUE,guild_id INTEGER NOT NULL,
            actor_id INTEGER NOT NULL,target_id INTEGER NOT NULL,version TEXT NOT NULL,
            codes TEXT NOT NULL,decision TEXT NOT NULL,facts TEXT NOT NULL,evidence TEXT NOT NULL,
            occurred_at INTEGER NOT NULL,created_at INTEGER NOT NULL,action_id INTEGER UNIQUE,
            acknowledged_at INTEGER,finalized_at INTEGER,appeal TEXT,appealed_at INTEGER,
            review_by INTEGER,review_reason TEXT,reviewed_at INTEGER,review_outcome TEXT)''')
        db.execute('CREATE INDEX IF NOT EXISTS legal_target ON legal_assessments(guild_id,target_id,occurred_at)')
        db.execute('''CREATE TABLE IF NOT EXISTS legal_suspensions (
            case_id INTEGER PRIMARY KEY,sentence_active INTEGER,execution_status TEXT,started_at INTEGER NOT NULL,
            resumed_at INTEGER,cancelled_at INTEGER)''')
        from util.db_utils import add_column
        for name, definition in {'extended_at':'INTEGER','extension_reason':'TEXT','extension_by':'INTEGER'}.items():
            add_column(db.cursor(),'legal_assessments',name,definition)
        for name, definition in {'escaped':'INTEGER NOT NULL DEFAULT 0','remaining_seconds':'INTEGER'}.items():
            add_column(db.cursor(),'legal_suspensions',name,definition)


def enabled(cursor):
    """법률 문서가 실제 설치된 DB에서만 새 집행 근거 검사를 활성화한다."""
    return bool(cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='legal_assessments'").fetchone())


def penalty(text):
    """공포 문안의 정수 Nex·분·시간·일 제재를 내부 종류와 수량으로 읽는다."""
    if text == '경고':
        return 'warn', 0
    match = re.fullmatch(r'(벌금|징역) ([\d,]+)\s*(Nex|분|시간|일)', text)
    if not match:
        raise ValueError('법률 제재표의 형식을 확인하세요: ' + text)
    kind, value, unit = match.groups()
    return ('fine' if kind == '벌금' else 'prison'), int(value.replace(',', '')) * {'Nex': 1, '분': 60, '시간': 3600, '일': 86400}[unit]


def catalog(cursor):
    """별도 금액 설정으로 법률을 우회하지 못하도록 설치된 형법 표를 직접 읽는다."""
    row = cursor.execute("SELECT content,version FROM legal_documents WHERE key='criminal'").fetchone()
    result = {}
    for line in row[0].splitlines():
        if re.match(r'^\| C\d{2} \|', line):
            code, grade, label, *steps = [part.strip() for part in line.strip('|').split('|')]
            result[code] = dict(grade=int(grade), label=label, steps=[penalty(step) for step in steps])
    if len(result) != 21:
        raise ValueError('형법 제재표 21개 항목이 필요합니다.')
    return result, row[1]


def evaluate(cursor, guild_id, target_id, codes, facts, occurred_at):
    """확정 전력과 확인된 사실로 단계를 계산하고 같은 행위의 가장 높은 코드 하나를 고른다."""
    table, version = catalog(cursor)
    choices = []
    for code in codes:
        if code not in table:
            raise ValueError('알 수 없는 일반 위반 코드입니다: ' + code)
        prior = cursor.execute('''SELECT l.codes FROM legal_assessments l JOIN moderation_actions a ON a.id=l.action_id
            WHERE l.guild_id=? AND l.target_id=? AND l.occurred_at>=? AND l.occurred_at<?
            AND l.finalized_at IS NOT NULL AND l.finalized_at<=? AND (l.appealed_at IS NULL OR l.review_outcome='uphold')
            AND a.is_revoked=0 AND a.is_false_positive=0 AND a.punishment_type!='confiscate' ''',
            (guild_id, target_id, occurred_at - 30 * 86400, occurred_at, occurred_at)).fetchall()
        repeats = sum(code in json.loads(row[0]) for row in prior)
        loss = facts['loss']
        stage = max(0, min(3, 1 + min(2, repeats) + int(facts['victims'] >= 3)
                    + (2 if loss >= 50000 else 1 if loss >= 10000 else 0)
                    + int(facts['directed'] >= 2) - int(facts['self_report'] or facts['restored'])))
        rule = table[code]
        kind, value = rule['steps'][max(1, stage) - 1]
        if stage == 0:
            if kind == 'warn':
                kind = 'finding'
            else:
                value //= 2
        if facts['attempt']:
            if code not in {'C13', 'C14', 'C15', 'C16', 'C18', 'C21'}:
                raise ValueError(code + '에는 미수 감경을 적용할 수 없습니다.')
            if stage > 0:
                value //= 2
        choices.append(dict(code=code, grade=rule['grade'], label=rule['label'], stage=stage,
                            kind=kind, value=value, repeats=repeats, version=version))
    if not choices:
        raise ValueError('최소 한 개의 적용 코드가 필요합니다.')
    priority = {'finding': 0, 'warn': 1, 'fine': 2, 'prison': 4}
    result = max(choices, key=lambda item: (item['grade'], priority[item['kind']], item['value']))
    # 재범은 주된 위반으로 확정된 코드만 계산한다.
    result['examined_codes'] = codes
    return result


def require_legal_basis(cursor, interaction, target_id, kind, value, reason, now=None):
    """같은 집행자·대상·종류·수량의 최근 승인 판단만 기존 집행기로 전달한다."""
    if not enabled(cursor):
        return None
    match = re.match(r'^\[법률#(\d+)\]', reason)
    if not match:
        raise ValueError('법률 근거와 증거를 확인해야 합니다. /제재 명령의 법률 판단서를 작성하세요.')
    row = cursor.execute('SELECT * FROM legal_assessments WHERE id=?', (int(match[1]),)).fetchone()
    now = int(time.time()) if now is None else now
    if not row or row['guild_id'] != interaction.guild_id or row['actor_id'] != interaction.user.id or row['target_id'] != target_id:
        raise ValueError('해당 대상과 집행자의 법률 판단서가 아닙니다.')
    if row['action_id'] is not None:
        existing = cursor.execute('SELECT message_id FROM moderation_actions WHERE id=?', (row['action_id'],)).fetchone()
        if not existing or existing[0] != interaction.id:
            raise ValueError('이미 집행한 판단서입니다. 같은 사건을 중복 집행할 수 없습니다.')
    elif now - row['created_at'] > 600:
        raise ValueError('판단서의 집행 유효시간 10분이 지났습니다. 다시 확인하세요.')
    decision = json.loads(row['decision'])
    actual = 'prison' if kind == 'timeout' else kind
    if actual != decision['kind'] or value != decision['value']:
        raise ValueError('법률 판단과 집행 종류·수량이 일치하지 않습니다.')
    if (kind in {'ban', 'confiscate'} or value == -1) and interaction.user.id != interaction.guild.owner_id:
        raise ValueError('재산몰수·무기징역·영구 차단은 국왕이 확인해야 합니다.')
    return row


def bind_action(cursor, reason, action_id):
    """판단서와 실제 제재 번호를 같은 거래에서 일대일 연결한다."""
    if not enabled(cursor):
        return
    match = re.match(r'^\[법률#(\d+)\]', reason)
    if not match:
        raise ValueError('수동 제재에 법률 판단서가 없습니다.')
    changed = cursor.execute('UPDATE legal_assessments SET action_id=? WHERE id=? AND action_id IS NULL',
                             (action_id, int(match[1]))).rowcount
    if changed != 1:
        raise ValueError('이미 집행한 판단서입니다.')


def suspend_legal_action(db, ident, now):
    """이의제기 사건의 추가 징수·수감을 정지하고 복원할 원래 상태를 보존한다."""
    with db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM legal_assessments WHERE id=?', (ident,)).fetchone()
        if not row or not row['appealed_at']:
            raise ValueError('이의제기 사건이 아닙니다.')
        if db.execute('SELECT 1 FROM legal_suspensions WHERE case_id=?',(ident,)).fetchone():
            return
        action_id = row['action_id']
        sentence = db.execute('SELECT active FROM prison_sentences WHERE action_id=?',(action_id,)).fetchone()
        execution = db.execute('SELECT status FROM scheduled_executions WHERE action_id=?',(action_id,)).fetchone()
        db.execute('INSERT INTO legal_suspensions(case_id,sentence_active,execution_status,started_at) VALUES (?,?,?,?)',
                   (ident,sentence[0] if sentence else None,execution[0] if execution else None,now))
        if sentence and sentence[0]:
            escape=db.execute('''SELECT s.remaining_seconds FROM prison_escape_sentences s
                JOIN prison_escapes e ON e.id=s.escape_id WHERE s.action_id=? AND e.status='escaped' ''',(action_id,)).fetchone()
            if escape:
                db.execute('UPDATE legal_suspensions SET escaped=1,remaining_seconds=? WHERE case_id=?',(escape[0],ident))
        db.execute('UPDATE prison_sentences SET active=0 WHERE action_id=?',(action_id,))
        db.execute('UPDATE prison_states SET next_run=0 WHERE user_id=?',(row['target_id'],))
        if execution and execution[0] in {'scheduled','preparing'}:
            db.execute("UPDATE scheduled_executions SET status='restoring',next_run=0 WHERE action_id=?",(action_id,))


def resume_legal_action(db, ident, now):
    """독립 유지 결정의 집행을 재개하며 정지 기간만큼 형기를 새로 늘리지 않는다."""
    with db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM legal_assessments WHERE id=?',(ident,)).fetchone()
        suspension = db.execute('SELECT * FROM legal_suspensions WHERE case_id=?',(ident,)).fetchone()
        if not row or row['review_outcome'] != 'uphold' or not suspension or suspension['resumed_at'] or suspension['cancelled_at']:
            return
        if suspension['sentence_active']:
            if suspension['escaped']:
                escaped=db.execute("SELECT 1 FROM prison_escapes WHERE user_id=? AND status='escaped'",(row['target_id'],)).fetchone()
                if not escaped:
                    end=None if suspension['remaining_seconds'] is None else suspension['started_at']+suspension['remaining_seconds']
                    db.execute('UPDATE prison_sentences SET ends_at=? WHERE action_id=?',(end,row['action_id']))
            db.execute('UPDATE prison_sentences SET active=CASE WHEN ends_at IS NULL OR ends_at>? THEN 1 ELSE 0 END WHERE action_id=?',(now,row['action_id']))
            db.execute('UPDATE prison_states SET next_run=0 WHERE user_id=?',(row['target_id'],))
        if suspension['execution_status'] in {'scheduled','preparing'}:
            # 실제 22시 집행은 수신 확인과 최종 확정을 별도로 검사한다.
            db.execute("UPDATE scheduled_executions SET status='preparing',next_run=0 WHERE action_id=?",(row['action_id'],))
        db.execute('UPDATE legal_suspensions SET resumed_at=? WHERE case_id=?',(now,ident))


def cancel_legal_action(db, ident, now):
    """독립 취소 결정 또는 심사 기한 만료만 금융·형기 원장에서 한 번 취소한다."""
    from util.db_utils import insert_data
    from util.economy import change_balance, MAX_BALANCE
    from util.moderation import log_result, audit_change
    with db:
        db.execute('BEGIN IMMEDIATE')
        case = db.execute('SELECT * FROM legal_assessments WHERE id=?',(ident,)).fetchone()
        if not case or not case['appealed_at'] or not (case['review_outcome']=='cancel' or
                (case['review_outcome'] is None and now>=case['appealed_at']+604800*(2 if case['extended_at'] else 1))):
            raise ValueError('독립 취소 결정 또는 심사 기한 만료가 필요합니다.')
        action = db.execute('SELECT * FROM moderation_actions WHERE id=?',(case['action_id'],)).fetchone()
        if not action or action['is_revoked']:
            return
        refund = 0
        if action['punishment_type']=='fine':
            fine = db.execute('SELECT * FROM financial_fines WHERE action_id=?',(action['id'],)).fetchone()
            refund = fine['paid']-fine['refunded']
        elif action['punishment_type']=='confiscate':
            refund = action['confiscated_amount']
        if refund:
            balance = db.execute('SELECT balance FROM citizens WHERE user_id=?',(action['user_id'],)).fetchone()
            if not balance or balance[0]>MAX_BALANCE-refund:
                raise ValueError('환불 계좌 또는 잔액 한도를 확인해야 합니다.')
            change_balance(db.cursor(),f'user:{action["user_id"]}',refund,now)
            insert_data(db.cursor(),'transactions',dict(sender_id=None,receiver_id=action['user_id'],amount=refund,tax=0,
                transaction_type='refund',description=f'독립 심사 취소 #{action["id"]}',created_at=now,
                source_account='mint',destination_account=f'user:{action["user_id"]}',effective_at=now,
                request_key=f'legal-cancel:{ident}'))
        if action['punishment_type']=='fine':
            db.execute('UPDATE financial_fines SET reduced=assessed,refunded=paid,updated_at=? WHERE action_id=?',(now,action['id']))
            db.execute('UPDATE moderation_actions SET fine_amount=0,fine_paid=0,fine_due=0,fine_refunded=(SELECT paid FROM financial_fines WHERE action_id=?) WHERE id=?',(action['id'],action['id']))
        actor = case['review_by'] or 0
        reason = case['review_reason'] or '독립 심사 결정 기한 경과'
        db.execute('UPDATE moderation_actions SET is_revoked=1,revoked_by=?,revoked_at=?,revoke_reason=? WHERE id=?',(actor,now,reason,action['id']))
        if action['punishment_id']:
            db.execute('UPDATE punishments SET is_revoked=1,revoked_by=?,revoked_at=?,revoke_reason=? WHERE id=?',(actor,now,reason,action['punishment_id']))
        db.execute('UPDATE prison_sentences SET active=0 WHERE action_id=?',(action['id'],))
        db.execute('UPDATE prison_escape_sentences SET remaining_seconds=0 WHERE action_id=?',(action['id'],))
        db.execute('UPDATE prison_states SET next_run=0 WHERE user_id=?',(action['user_id'],))
        db.execute("UPDATE scheduled_executions SET status='restoring',next_run=0 WHERE action_id=? AND status IN ('preparing','scheduled','cancelled')",(action['id'],))
        db.execute("UPDATE legal_assessments SET review_outcome='cancel',review_reason=COALESCE(review_reason,?),reviewed_at=COALESCE(reviewed_at,?),finalized_at=NULL WHERE id=?",(reason,now,ident))
        db.execute('UPDATE legal_suspensions SET cancelled_at=? WHERE case_id=?',(now,ident))
        log_result(db.cursor(),'독립 심사 취소','success',f'{reason} · 환불 {refund} Nex',action['id'],actor)
        audit_change(db.cursor(),actor,'독립 심사 취소',reason,action['user_id'])
