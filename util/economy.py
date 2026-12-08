"""기존 시민·국고·거래 테이블로 정수 Nex와 날짜별 지원금을 처리한다."""

import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from util.db_utils import add_column, create_table, insert_data, select_one, update_data
from util.moderation import audit_change, transaction
from util.public_finance import treasury_retired, public_accounts
from util.election_residence import migrate_residences,record_residence

KST = ZoneInfo("Asia/Seoul")
DAY = 86400
MAX_AMOUNT = 10**12
MAX_BALANCE = 2**63 - 1
POLICY_KEY = "economy.policy"
DEFAULT_POLICY = {
    "daily_amount": 100, "initial_balance": 0, "transfer_tax_bps": 200,
    "rounding": "ceil", "funding": "mint",
}


def midnight(stamp):
    """주어진 시각이 속한 한국 날짜의 자정 타임스탬프를 반환한다."""
    return int(datetime.fromtimestamp(stamp, KST).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def next_midnight(stamp):
    """한국 시간 기준 다음 날짜의 자정을 반환한다."""
    return int((datetime.fromtimestamp(midnight(stamp), KST) + timedelta(days=1)).timestamp())


def date_text(stamp):
    """지원금 지급일을 한국 기준 날짜 문자열로 변환한다."""
    return datetime.fromtimestamp(stamp, KST).strftime("%Y-%m-%d")


def nex(value):
    """정수 금액을 서버 가상 화폐 Nex로 표시한다."""
    return f"{value:,} Nex"


def validate_amount(value, allow_zero=False):
    """음수·소수·논리값과 상한을 넘는 거래 금액을 거부한다."""
    if type(value) is not int or value < (0 if allow_zero else 1) or value > MAX_AMOUNT:
        raise ValueError(f"금액은 {'0' if allow_zero else '1'}~{MAX_AMOUNT:,} 사이의 정수 Nex여야 합니다.")
    return value


def policy(cursor):
    """기존 설정을 읽고 누락된 경제 정책에만 기본값을 적용한다."""
    row = select_one(cursor, "settings", {"key": POLICY_KEY})
    stored = json.loads(row["value"]) if row else {}
    if not isinstance(stored, dict):
        raise ValueError("경제 정책 설정 형식이 올바르지 않습니다.")
    result = {**DEFAULT_POLICY, **stored}
    if treasury_retired(cursor):
        result['funding'] = 'mint'
    validate_amount(result["daily_amount"], allow_zero=True)
    validate_amount(result["initial_balance"], allow_zero=True)
    if type(result["transfer_tax_bps"]) is not int or not 0 <= result["transfer_tax_bps"] <= 10000:
        raise ValueError("송금세율은 0~10000 기준점이어야 합니다. 200은 2%입니다.")
    if result["rounding"] not in ("ceil", "floor", "half_up") or result["funding"] not in ("mint", "treasury"):
        raise ValueError("경제 반올림 또는 지원금 재원 설정이 올바르지 않습니다.")
    return result


def migrate_economy(db):
    """기존 재산을 보존하며 거래 출처·중복 요청·가입 기간·지원금 정산 기반을 추가한다."""
    stamp = int(time.time())
    with transaction(db) as cursor:
        create_table(cursor, "economy_migrations", {"version": "INTEGER PRIMARY KEY", "applied_at": "INTEGER NOT NULL"})
        create_table(cursor, "economy_requests", {
            "request_key": "TEXT PRIMARY KEY", "operation": "TEXT NOT NULL", "actor_id": "INTEGER NOT NULL",
            "signature": "TEXT NOT NULL", "result": "TEXT NOT NULL", "created_at": "INTEGER NOT NULL",
        })
        create_table(cursor, "economy_account_periods", {
            "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "user_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
            "starts_at": "INTEGER NOT NULL", "ends_at": "INTEGER",
        })
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS economy_one_active_period ON economy_account_periods(user_id) WHERE ends_at IS NULL")
        create_table(cursor, "economy_allowance_dues", {
            "id": "INTEGER PRIMARY KEY AUTOINCREMENT", "user_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
            "due_at": "INTEGER NOT NULL", "amount": "INTEGER NOT NULL CHECK(amount>=0)",
            "funding": "TEXT NOT NULL CHECK(funding IN ('mint','treasury'))", "paid": "INTEGER NOT NULL DEFAULT 0",
            "paid_at": "INTEGER", "error": "TEXT",
        })
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS economy_allowance_due_once ON economy_allowance_dues(user_id,due_at)")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS unique_allowance ON allowance_history(user_id,payment_date)")
        for name, definition in {
            "source_account": "TEXT", "destination_account": "TEXT", "effective_at": "INTEGER", "request_key": "TEXT",
        }.items():
            add_column(cursor, "transactions", name, definition)
        add_column(cursor, "tax_history", "request_key", "TEXT")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS economy_tax_once ON tax_history(user_id,tax_type,request_key) WHERE request_key IS NOT NULL")
        if not select_one(cursor, "settings", {"key": POLICY_KEY}):
            insert_data(cursor, "settings", {"key": POLICY_KEY, "value": json.dumps(DEFAULT_POLICY), "description": "정수 Nex 및 지원금 정책"})
        started = select_one(cursor, "settings", {"key": "economy.started_at"})
        if not started:
            insert_data(cursor, "settings", {"key": "economy.started_at", "value": str(stamp), "description": "Nex 정산 최초 시작 시각"})
        started_at = int(started["value"]) if started else stamp
        cursor.execute(
            "INSERT INTO economy_account_periods(user_id,starts_at) "
            "SELECT c.user_id,MAX(c.joined_at,?) FROM citizens c WHERE c.is_active=1 "
            "AND NOT EXISTS (SELECT 1 FROM economy_account_periods p WHERE p.user_id=c.user_id)", (started_at,),
        )
        cursor.execute(
            "INSERT OR IGNORE INTO scheduler(task_name,last_run,next_run,interval_seconds,enabled) VALUES ('economy.daily',NULL,?,?,1)",
            (next_midnight(started_at), DAY),
        )
        if not select_one(cursor, "settings", {"key": "economy.presence_next_at"}):
            insert_data(cursor, "settings", {"key": "economy.presence_next_at", "value": "0", "description": "경제 계좌의 다음 서버 재적 확인 시각"})
        cursor.execute("INSERT OR IGNORE INTO economy_migrations VALUES (1,?)", (stamp,))
        add_column(cursor, "citizens", "wealth_public", "INTEGER NOT NULL DEFAULT 0 CHECK(wealth_public IN (0,1))")
        cursor.execute("CREATE INDEX IF NOT EXISTS economy_transactions_sender ON transactions(sender_id,id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS economy_transactions_receiver ON transactions(receiver_id,id)")
        cursor.execute("INSERT OR IGNORE INTO economy_migrations VALUES (2,?)", (stamp,))
        migrate_residences(cursor)


def active_account(cursor, user_id):
    """활성 시민 계좌만 허용하고 계좌 개설이 필요한 경우 명확히 안내한다."""
    account = select_one(cursor, "citizens", {"user_id": user_id})
    if not account or not account["is_active"]:
        raise ValueError("활성 시민 계좌가 없습니다. 시민 등록 상태를 관리자에게 확인하세요.")
    return account


def account_balance(cursor, account):
    """시민 또는 국고의 현재 잔액을 기존 테이블에서 읽는다."""
    if account == "treasury":
        return cursor.execute("SELECT balance FROM treasury WHERE id=1").fetchone()[0]
    if account.startswith("user:"):
        row = select_one(cursor, "citizens", {"user_id": int(account.split(":", 1)[1])})
        if row:
            return row["balance"]
    if account.startswith('company:'):
        row = select_one(cursor, 'companies', {'id': int(account.split(':', 1)[1])})
        if row:
            return row['balance']
    if account.startswith('party:'):
        row = cursor.execute('SELECT balance FROM parties WHERE id=? AND is_active=1',(int(account.split(':',1)[1]),)).fetchone()
        if row:
            return row['balance']
    raise ValueError("존재하지 않는 경제 계좌입니다.")


def change_balance(cursor, account, delta, stamp):
    """잔액 조건부 갱신으로 음수 잔액과 SQLite 정수 범위 초과를 막는다."""
    if account == "treasury":
        if delta >= 0:
            changed = cursor.execute("UPDATE treasury SET balance=balance+?,total_income=total_income+?,updated_at=? WHERE id=1 AND balance<=? AND total_income<=?", (delta, delta, stamp, MAX_BALANCE - delta, MAX_BALANCE - delta)).rowcount
        else:
            changed = cursor.execute("UPDATE treasury SET balance=balance-?,total_expense=total_expense+?,updated_at=? WHERE id=1 AND balance>=? AND total_expense<=?", (-delta, -delta, stamp, -delta, MAX_BALANCE + delta)).rowcount
    elif account.startswith("user:"):
        user_id = int(account.split(":", 1)[1])
        if delta >= 0:
            changed = cursor.execute("UPDATE citizens SET balance=balance+? WHERE user_id=? AND balance<=?", (delta, user_id, MAX_BALANCE - delta)).rowcount
        else:
            changed = cursor.execute("UPDATE citizens SET balance=balance-? WHERE user_id=? AND balance>=?", (-delta, user_id, -delta)).rowcount
    elif account.startswith('company:'):
        company_id = int(account.split(':', 1)[1])
        if delta >= 0:
            changed = cursor.execute("UPDATE companies SET balance=balance+? WHERE id=? AND is_active=1 AND balance<=?", (delta, company_id, MAX_BALANCE - delta)).rowcount
        else:
            changed = cursor.execute("UPDATE companies SET balance=balance-? WHERE id=? AND is_active=1 AND balance>=?", (-delta, company_id, -delta)).rowcount
    elif account.startswith('party:'):
        party_id=int(account.split(':',1)[1])
        if delta>=0:
            changed=cursor.execute('UPDATE parties SET balance=balance+? WHERE id=? AND is_active=1 AND balance<=?',(delta,party_id,MAX_BALANCE-delta)).rowcount
        else:
            changed=cursor.execute('UPDATE parties SET balance=balance-? WHERE id=? AND is_active=1 AND balance>=?',(-delta,party_id,-delta)).rowcount
    else:
        raise ValueError("잘못된 계좌 종류입니다.")
    if changed != 1:
        raise ValueError("잔액이 부족하거나 계좌 최대 잔액을 초과했습니다.")


def move_money(cursor, source, destination, amount, kind, request_key, stamp, note="", effective_at=None, tax=0):
    """자금 이동과 기존 거래 기록을 호출자의 단일 트랜잭션 안에서 처리한다."""
    if amount == 0:
        return
    validate_amount(amount)
    if source == destination or source == "sink" or destination == "mint":
        raise ValueError("잘못된 자금 이동입니다.")
    source, destination = public_accounts(cursor,source,destination)
    if source == 'mint' and destination == 'sink':
        raise ValueError('국고 기능은 폐지되었습니다. 공공 지급·징수만 사용할 수 있습니다.')
    if source != "mint":
        change_balance(cursor, source, -amount, stamp)
    if destination != "sink":
        change_balance(cursor, destination, amount, stamp)
    transaction_id = insert_data(cursor, "transactions", {
        "sender_id": int(source.split(":", 1)[1]) if source.startswith("user:") else None,
        "receiver_id": int(destination.split(":", 1)[1]) if destination.startswith("user:") else None,
        "amount": amount, "tax": tax, "transaction_type": kind, "description": note[:300],
        "created_at": stamp, "source_account": source, "destination_account": destination,
        "effective_at": effective_at if effective_at is not None else stamp, "request_key": request_key,
    })


def prior_request(cursor, request_key, operation, actor_id, parameters):
    """같은 요청의 기존 결과를 반환하고 다른 내용으로 요청 키를 재사용하면 거부한다."""
    signature = json.dumps(parameters, sort_keys=True, ensure_ascii=False)
    row = select_one(cursor, "economy_requests", {"request_key": request_key})
    if row:
        if row["operation"] != operation or row["actor_id"] != actor_id or row["signature"] != signature:
            raise ValueError("같은 요청 ID가 다른 거래에 사용되었습니다.")
        return json.loads(row["result"])
    return None


def save_request(cursor, request_key, operation, actor_id, parameters, result, stamp):
    """경제 변경과 같은 트랜잭션에 요청 결과를 저장해 중복 실행을 막는다."""
    insert_data(cursor, "economy_requests", {
        "request_key": request_key, "operation": operation, "actor_id": actor_id,
        "signature": json.dumps(parameters, sort_keys=True, ensure_ascii=False),
        "result": json.dumps(result, ensure_ascii=False), "created_at": stamp,
    })


def open_account(db, user_id, department, request_key, stamp):
    """지역 역할로 계좌를 개설하거나 기존 시민번호와 재산을 보존하여 재활성화한다."""
    parameters = {"user_id": user_id, "department": department}
    with transaction(db) as cursor:
        previous = prior_request(cursor, request_key, "open", user_id, parameters)
        if previous is not None:
            return previous
        current = select_one(cursor, "citizens", {"user_id": user_id})
        if current and current["is_active"]:
            result = {"citizen_id": current["citizen_id"], "balance": current["balance"], "new": False}
        else:
            if not cursor.execute("SELECT 1 FROM departments WHERE id=?", (department,)).fetchone():
                raise ValueError("계좌 개설에 필요한 하나의 지역 역할을 확인할 수 없습니다.")
            if current:
                citizen_id = current["citizen_id"]
                update_data(cursor, "citizens", {"department": department, "is_active": 1}, {"user_id": user_id})
            else:
                citizen_id = cursor.execute("SELECT COALESCE(MAX(citizen_id),0)+1 FROM citizens").fetchone()[0]
                insert_data(cursor, "citizens", {"user_id": user_id, "citizen_id": citizen_id, "balance": 0,
                            "department": department, "joined_at": stamp, "last_allowance": 0, "is_active": 1})
                record_residence(cursor,user_id,department,stamp,'citizenship_registration')
                initial = policy(cursor)["initial_balance"]
                move_money(cursor, "mint", f"user:{user_id}", initial, "initial_grant", request_key, stamp, "계좌 최초 개설 지급")
            if not cursor.execute("SELECT 1 FROM economy_account_periods WHERE user_id=? AND ends_at IS NULL", (user_id,)).fetchone():
                insert_data(cursor, "economy_account_periods", {"user_id": user_id, "starts_at": stamp})
            result = {"citizen_id": citizen_id, "balance": account_balance(cursor, f"user:{user_id}"), "new": current is None}
        save_request(cursor, request_key, "open", user_id, parameters, result, stamp)
        return result


def transfer_tax(amount, basis_points, rounding):
    """부동소수점 없이 설정된 반올림 방식으로 송금세를 계산한다."""
    numerator = amount * basis_points
    if rounding == "ceil":
        return (numerator + 9999) // 10000
    if rounding == "half_up":
        return (numerator + 5000) // 10000
    return numerator // 10000


def transfer(db, sender_id, receiver_id, amount, request_key, stamp, note="", expected_tax=None):
    """송금·송금세·국고·납세 기록·영수증을 한 번에 커밋한다."""
    validate_amount(amount)
    if sender_id == receiver_id:
        raise ValueError("자신에게 송금할 수 없습니다.")
    parameters = {"receiver": receiver_id, "amount": amount, "note": note}
    with transaction(db) as cursor:
        previous = prior_request(cursor, request_key, "transfer", sender_id, parameters)
        if previous is not None:
            return previous
        sender = active_account(cursor, sender_id)
        active_account(cursor, receiver_id)
        rules = policy(cursor)
        tax = transfer_tax(amount, rules["transfer_tax_bps"], rules["rounding"])
        if expected_tax is not None and tax != expected_tax:
            raise ValueError("확인 화면 이후 송금세 정책이 변경되었습니다. 송금을 다시 요청하세요.")
        if sender["balance"] < amount + tax:
            raise ValueError(f"송금액과 세금 합계 {nex(amount + tax)}가 필요합니다.")
        move_money(cursor, f"user:{sender_id}", f"user:{receiver_id}", amount, "transfer", request_key, stamp, note, tax=tax)
        move_money(cursor, f"user:{sender_id}", "treasury", tax, "tax", request_key, stamp, "송금세")
        if tax:
            insert_data(cursor, "tax_history", {"user_id": sender_id, "tax_type": "transfer", "taxable_amount": amount,
                        "tax_rate": rules["transfer_tax_bps"] / 10000, "amount": tax, "collected_at": stamp, "request_key": request_key})
            cursor.execute("UPDATE citizens SET total_tax=total_tax+? WHERE user_id=?", (tax, sender_id))
        result = {"amount": amount, "tax": tax, "total": amount + tax, "balance": account_balance(cursor, f"user:{sender_id}")}
        save_request(cursor, request_key, "transfer", sender_id, parameters, result, stamp)
        return result


def adjust_property(db, actor_id, target_id, amount, direction, reason, request_key, stamp,
                    transaction_type="admin_adjustment", audit_action="Nex 재산 조정"):
    """관리자 조정은 신규 발행 없이 국고와 시민 사이의 이동으로 기록한다."""
    validate_amount(amount)
    if direction not in ("grant", "collect"):
        raise ValueError("지급 또는 회수를 선택하세요.")
    parameters = {"target": target_id, "amount": amount, "direction": direction, "reason": reason}
    if transaction_type != "admin_adjustment":
        parameters["transaction_type"] = transaction_type
    with transaction(db) as cursor:
        previous = prior_request(cursor, request_key, "adjust", actor_id, parameters)
        if previous is not None:
            return previous
        active_account(cursor, target_id)
        source, destination = ("treasury", f"user:{target_id}") if direction == "grant" else (f"user:{target_id}", "treasury")
        move_money(cursor, source, destination, amount, transaction_type, request_key, stamp, reason)
        audit_change(cursor, actor_id, audit_action, f"{direction} / {nex(amount)} / {reason}", target_id)
        result = {"balance": account_balance(cursor, f"user:{target_id}"), "amount": amount}
        save_request(cursor, request_key, "adjust", actor_id, parameters, result, stamp)
        return result


def treasury_issuance(db, actor_id, amount, direction, reason, request_key, stamp):
    """서버 소유자가 명시한 국고 발행·소각을 거래 출처와 함께 저장한다."""
    validate_amount(amount)
    if direction not in ("mint", "burn"):
        raise ValueError("발행 또는 소각을 선택하세요.")
    parameters = {"amount": amount, "direction": direction, "reason": reason}
    with transaction(db) as cursor:
        previous = prior_request(cursor, request_key, "issuance", actor_id, parameters)
        if previous is not None:
            return previous
        source, destination = ("mint", "treasury") if direction == "mint" else ("treasury", "sink")
        move_money(cursor, source, destination, amount, "issuance" if direction == "mint" else "burn", request_key, stamp, reason)
        audit_change(cursor, actor_id, "Nex 국고 발행·소각", f"{direction} / {nex(amount)} / {reason}")
        result = {"balance": account_balance(cursor, "treasury"), "amount": amount}
        save_request(cursor, request_key, "issuance", actor_id, parameters, result, stamp)
        return result


def pay_allowance_dues(cursor, until, processed_at):
    """지급일 순으로 미지급 지원금을 정산하고 부족한 국고는 미지급 상태로 유지한다."""
    paid_count = 0
    for due in cursor.execute("SELECT * FROM economy_allowance_dues WHERE paid=0 AND due_at<=? ORDER BY due_at,user_id", (until,)).fetchall():
        date = date_text(due["due_at"])
        existing = cursor.execute("SELECT 1 FROM allowance_history WHERE user_id=? AND payment_date=?", (due["user_id"], date)).fetchone()
        if not existing:
            if due["funding"] == "treasury" and not treasury_retired(cursor) and account_balance(cursor, "treasury") < due["amount"]:
                update_data(cursor, "economy_allowance_dues", {"error": "국고 부족으로 지급 대기"}, {"id": due["id"]})
                break
            if account_balance(cursor, f"user:{due['user_id']}") > MAX_BALANCE - due["amount"]:
                update_data(cursor, "economy_allowance_dues", {"error": "최대 잔액 초과로 지급 대기"}, {"id": due["id"]})
                continue
            key = f"daily:{due['user_id']}:{date}"
            move_money(cursor, due["funding"], f"user:{due['user_id']}", due["amount"], "allowance", key,
                       processed_at, f"{date} 일일 지원금 · 소득세 제외", effective_at=due["due_at"])
            insert_data(cursor, "allowance_history", {"user_id": due["user_id"], "amount": due["amount"],
                        "payment_date": date, "payment_key": key, "paid_at": processed_at})
            paid_count += 1
        cursor.execute("UPDATE citizens SET last_allowance=MAX(last_allowance,?) WHERE user_id=?", (due["due_at"], due["user_id"]))
        update_data(cursor, "economy_allowance_dues", {"paid": 1, "paid_at": processed_at, "error": None}, {"id": due["id"]})
    return paid_count


def process_next_day(db, until):
    """다음 예정 자정 한 번의 지급 의무·실제 지급·처리 시각을 원자적으로 저장한다."""
    with transaction(db) as cursor:
        job = select_one(cursor, "scheduler", {"task_name": "economy.daily"})
        if not job or not job["enabled"] or job["next_run"] > until:
            return False
        due_at = job["next_run"]
        rules = policy(cursor)
        people = cursor.execute(
            "SELECT DISTINCT c.user_id FROM citizens c JOIN economy_account_periods p ON p.user_id=c.user_id "
            "WHERE p.starts_at<? AND (p.ends_at IS NULL OR p.ends_at>?) AND c.joined_at<? AND c.last_allowance<?",
            (due_at, due_at, due_at, due_at),
        ).fetchall()
        for citizen in people:
            cursor.execute(
                "INSERT OR IGNORE INTO economy_allowance_dues(user_id,due_at,amount,funding) VALUES (?,?,?,?)",
                (citizen["user_id"], due_at, rules["daily_amount"], rules["funding"]),
            )
        pay_allowance_dues(cursor, due_at, int(time.time()))
        update_data(cursor, "scheduler", {"last_run": due_at, "next_run": next_midnight(due_at)}, {"task_name": "economy.daily"})
        return True


def settle_pending_allowances(db, stamp):
    """국고에 재원이 생긴 뒤에도 이전 미지급 지원금을 중복 없이 재처리한다."""
    with transaction(db) as cursor:
        return pay_allowance_dues(cursor, stamp, stamp)


def close_account_period(db, user_id, stamp):
    """퇴장이 확인된 계좌의 활동 기간만 종료하고 시민번호와 재산은 보존한다."""
    with transaction(db) as cursor:
        cursor.execute("UPDATE economy_account_periods SET ends_at=? WHERE user_id=? AND ends_at IS NULL", (stamp, user_id))
        cursor.execute("UPDATE citizens SET is_active=0 WHERE user_id=?", (user_id,))


def sync_citizen_accounts(db, stamp):
    """다른 시민권 기능이 등록한 시민도 별도 개설 없이 기존 잔액을 경제 계좌로 사용하게 한다."""
    with transaction(db) as cursor:
        started = int(select_one(cursor, "settings", {"key": "economy.started_at"})["value"])
        cursor.execute(
            "INSERT INTO economy_account_periods(user_id,starts_at) "
            "SELECT c.user_id,CASE WHEN EXISTS (SELECT 1 FROM economy_account_periods old WHERE old.user_id=c.user_id) "
            "THEN ? ELSE MAX(c.joined_at,?) END FROM citizens c WHERE c.is_active=1 "
            "AND NOT EXISTS (SELECT 1 FROM economy_account_periods p WHERE p.user_id=c.user_id AND p.ends_at IS NULL)",
            (stamp, started),
        )
        cursor.execute(
            "UPDATE economy_account_periods SET ends_at=? WHERE ends_at IS NULL "
            "AND user_id IN (SELECT user_id FROM citizens WHERE is_active=0)", (stamp,),
        )


def personal_summary(cursor, user_id, stamp):
    """실제 보유 현금·주식 평가액과 기록에 근거한 지출을 구분하여 집계한다."""
    account = active_account(cursor, user_id)
    day = datetime.fromtimestamp(midnight(stamp), KST)
    week_start = int((day - timedelta(days=day.weekday())).timestamp())
    shares = cursor.execute(
        "SELECT COALESCE(SUM(h.quantity*s.price),0) FROM holdings h JOIN stocks s ON s.id=h.stock_id WHERE h.user_id=?",
        (user_id,),
    ).fetchone()[0]
    expenses = cursor.execute(
        "SELECT COALESCE(SUM(amount),0),COALESCE(SUM(CASE WHEN COALESCE(effective_at,created_at)>=? "
        "THEN amount ELSE 0 END),0) FROM transactions WHERE sender_id=?", (week_start, user_id),
    ).fetchone()
    income = cursor.execute(
        "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE receiver_id=? "
        "AND transaction_type IN ('salary','reward','sale') AND COALESCE(effective_at,created_at)>=?",
        (user_id, week_start),
    ).fetchone()[0]
    received = cursor.execute("SELECT COALESCE(SUM(amount),0) FROM transactions WHERE receiver_id=?", (user_id,)).fetchone()[0]
    department = select_one(cursor, "departments", {"id": account["department"]})
    return {**account, "stock_value": shares, "assets": account["balance"] + shares,
            "weekly_taxable_income": income, "weekly_expense": expenses[1], "total_expense": expenses[0], "total_received": received,
            "department_name": department["name"] if department else "미등록"}
