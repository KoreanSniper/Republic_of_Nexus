"""금지어 판정과 채팅 관리 기록을 기존 SQLite 유틸리티에 연결한다."""

import json
import re
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path

import discord

from util.db_utils import add_column, create_table, insert_data, select_data, select_one, update_data
from util.local_news import migrate_local_news, queue_punishment_news, resolve_department


def migrate_moderation(db):
    """기존 테이블과 데이터를 보존하면서 채팅 관리용 보조 테이블을 추가한다."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        cursor = db.cursor()
        create_table(cursor, "moderation_migrations", {
            "version": "INTEGER PRIMARY KEY",
            "applied_at": "INTEGER NOT NULL",
        })
        create_table(cursor, "banned_word_exceptions", {
            "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
            "rule_id": "INTEGER REFERENCES banned_words(id)",
            "word": "TEXT NOT NULL",
            "match_type": "TEXT NOT NULL CHECK(match_type IN ('contains','exact'))",
            "created_at": "INTEGER NOT NULL",
        })
        create_table(cursor, "moderation_actions", {
            "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
            "message_id": "INTEGER NOT NULL UNIQUE",
            "guild_id": "INTEGER NOT NULL",
            "channel_id": "INTEGER NOT NULL",
            "user_id": "INTEGER NOT NULL",
            "rule_ids": "TEXT NOT NULL",
            "punishment_type": "TEXT NOT NULL",
            "reason": "TEXT NOT NULL",
            "timeout_seconds": "INTEGER NOT NULL DEFAULT 0",
            "previous_timeout_until": "INTEGER",
            "timeout_applied_until": "INTEGER",
            "delete_status": "TEXT NOT NULL DEFAULT 'not_requested'",
            "sanction_status": "TEXT NOT NULL DEFAULT 'pending'",
            "notice_status": "TEXT NOT NULL DEFAULT 'pending'",
            "status": "TEXT NOT NULL DEFAULT 'pending'",
            "punishment_id": "INTEGER REFERENCES punishments(id)",
            "created_at": "INTEGER NOT NULL",
            "finished_at": "INTEGER",
            "is_false_positive": "INTEGER NOT NULL DEFAULT 0",
            "reviewed_by": "INTEGER",
            "reviewed_at": "INTEGER",
            "review_reason": "TEXT",
        })
        create_table(cursor, "moderation_logs", {
            "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
            "action_id": "INTEGER REFERENCES moderation_actions(id)",
            "event": "TEXT NOT NULL",
            "result": "TEXT NOT NULL",
            "detail": "TEXT NOT NULL",
            "actor_id": "INTEGER",
            "created_at": "INTEGER NOT NULL",
        })
        create_table(cursor, "moderation_notifications", {
            "log_id": "INTEGER PRIMARY KEY REFERENCES moderation_logs(id)",
            "payload": "TEXT NOT NULL",
            "created_at": "INTEGER NOT NULL",
            "delivered_at": "INTEGER",
            "message_id": "INTEGER",
            "attempts": "INTEGER NOT NULL DEFAULT 0",
            "error": "TEXT",
        })
        for name, column_type in {
            "source": "TEXT NOT NULL DEFAULT 'automatic'",
            "executor_id": "INTEGER",
            "executor_level": "INTEGER",
            "target_level": "INTEGER",
            "is_revoked": "INTEGER NOT NULL DEFAULT 0",
            "revoked_by": "INTEGER",
            "revoked_at": "INTEGER",
            "revoke_reason": "TEXT",
            "department_id": "INTEGER REFERENCES departments(id)",
            "matched_words": "TEXT",
            "warning_message": "TEXT",
        }.items():
            add_column(cursor, "moderation_actions", name, column_type)
        create_table(cursor, "punishment_operations", {
            "request_id": "INTEGER PRIMARY KEY",
            "action_id": "INTEGER NOT NULL REFERENCES moderation_actions(id)",
            "kind": "TEXT NOT NULL",
            "actor_id": "INTEGER NOT NULL",
            "reason": "TEXT NOT NULL",
            "status": "TEXT NOT NULL DEFAULT 'pending'",
            "created_at": "INTEGER NOT NULL",
            "finished_at": "INTEGER",
            "error": "TEXT",
        })
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS punishment_timeout_history ("
            "action_id INTEGER NOT NULL REFERENCES moderation_actions(id),"
            "expires_at INTEGER NOT NULL,recorded_at INTEGER NOT NULL,"
            "PRIMARY KEY(action_id,expires_at))"
        )
        cursor.execute(
            "INSERT OR IGNORE INTO punishment_timeout_history(action_id,expires_at,recorded_at) "
            "SELECT id,timeout_applied_until,created_at FROM moderation_actions "
            "WHERE punishment_type='timeout' AND sanction_status='success' AND timeout_applied_until IS NOT NULL"
        )
        migrate_local_news(cursor)
        cursor.execute("CREATE INDEX IF NOT EXISTS moderation_user_history ON moderation_actions(user_id,id)")
        cursor.execute("INSERT OR IGNORE INTO moderation_migrations VALUES (1,?)", (int(time.time()),))
        cursor.execute("INSERT OR IGNORE INTO moderation_migrations VALUES (2,?)", (int(time.time()),))
        cursor.execute("INSERT OR IGNORE INTO moderation_migrations VALUES (3,?)", (int(time.time()),))
        cursor.execute("INSERT OR IGNORE INTO moderation_migrations VALUES (4,?)", (int(time.time()),))
        cursor.execute("INSERT OR IGNORE INTO moderation_migrations VALUES (5,?)", (int(time.time()),))
        if not select_one(cursor, "settings", {"key": "moderation_enabled"}):
            insert_data(cursor, "settings", {
                "key": "moderation_enabled", "value": "1", "description": "채팅 자동 관리 활성화 여부",
            })


@contextmanager
def transaction(db):
    """네트워크 요청 없이 수행하는 짧은 채팅 관리 작업을 원자적으로 저장한다."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield db.cursor()


def normalize(text):
    """문자 폭과 대소문자를 통일하고 보이지 않는 제어 문자를 제거한다."""
    return "".join(
        char for char in unicodedata.normalize("NFKC", text).casefold()
        if unicodedata.category(char) != "Cf"
    )


def read_word_list(path):
    """UTF-8 파일에서 줄별 단어를 읽고 빈 줄·주석·정규화 중복을 제외한다."""
    if not path.is_file():
        return []
    words = []
    seen = set()
    for line_number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        word = line.strip()
        if not word or word.startswith("#"):
            continue
        key = normalize(word)
        if not key or len(word) > 100:
            raise ValueError(f"{path.name}의 {line_number}번째 줄은 1~100자 단어여야 합니다.")
        if key not in seen:
            words.append(word)
            seen.add(key)
    return words


def convert_review_words(cursor):
    """검토 전용 정책만 자동 삭제·경고로 바꾸고 비활성 및 다른 제재 설정은 보존한다."""
    return cursor.execute(
        "UPDATE banned_words SET punishment_type='warn',timeout_seconds=0,fine=0,delete_message=1 "
        "WHERE LOWER(TRIM(punishment_type)) IN ('review','review_only','검토')"
    ).rowcount


def load_default_words(db):
    """누락된 기본 단어를 자동 경고로 등록하고 예전 검토 전용 정책만 전환한다."""
    asset_dir = Path(__file__).resolve().parents[1] / "asset"
    words = read_word_list(asset_dir / "banned_words.txt")
    exceptions = read_word_list(asset_dir / "banned_word_exceptions.txt")
    counts = {"words_added": 0, "exceptions_added": 0}
    with transaction(db) as cursor:
        counts["review_converted"] = convert_review_words(cursor)
        known = {normalize(row["word"]) for row in select_data(cursor, "banned_words")}
        for word in words:
            key = normalize(word)
            if key in known:
                continue
            # 새 기본 단어는 자동 삭제와 경고를 적용하며 기존 타임아웃 정책은 덮어쓰지 않는다.
            cursor.execute(
                "INSERT OR IGNORE INTO banned_words "
                "(word,match_type,punishment_type,fine,timeout_seconds,delete_message,is_active,created_at) "
                "VALUES (?,'contains','warn',0,0,1,1,?)",
                (word, int(time.time())),
            )
            counts["words_added"] += cursor.rowcount
            known.add(key)

        # 파일로 한 번 등록한 예외는 관리자가 삭제한 뒤 재시작해도 복원하지 않는다.
        setting_key = "moderation_seed_exceptions_seen"
        setting = select_one(cursor, "settings", {"key": setting_key})
        seen_values = json.loads(setting["value"]) if setting else []
        if not isinstance(seen_values, list) or any(not isinstance(value, str) for value in seen_values):
            raise ValueError("기본 예외 등록 이력 설정이 올바르지 않습니다.")
        seen = set(seen_values)
        existing = {
            normalize(row["word"])
            for row in select_data(cursor, "banned_word_exceptions", conditions={"rule_id": None})
        }
        for word in exceptions:
            key = normalize(word)
            if key in seen:
                continue
            if key not in existing:
                insert_data(cursor, "banned_word_exceptions", {
                    "rule_id": None, "word": word, "match_type": "contains", "created_at": int(time.time()),
                })
                counts["exceptions_added"] += 1
                existing.add(key)
            seen.add(key)
        values = {"value": json.dumps(sorted(seen), ensure_ascii=False)}
        if setting:
            update_data(cursor, "settings", values, {"key": setting_key})
        else:
            insert_data(cursor, "settings", {
                "key": setting_key, **values, "description": "기본 예외의 재시작 중복 등록 및 삭제 복원 방지 이력",
            })
        log_result(cursor, "기본 금지어 파일 등록", "success", json.dumps(counts, ensure_ascii=False))
    return counts


def word_pattern(word, match_type):
    """부분 일치 또는 유니코드 단어 경계 기준 전체 단어 일치 패턴을 만든다."""
    word = normalize(word)
    if not word:
        return None
    escaped = re.escape(word)
    if match_type == "contains":
        return re.compile(escaped)
    if match_type == "exact":
        return re.compile(r"(?<!\w)" + escaped + r"(?!\w)")
    return None


def find_violations(cursor, content):
    """예외 표현에 해당하는 부분만 가린 뒤 활성 금지어를 검사한다."""
    text = normalize(content)
    exceptions = select_data(cursor, "banned_word_exceptions")
    matched = []
    for rule in select_data(cursor, "banned_words", conditions={"is_active": 1}):
        pattern = word_pattern(rule["word"], rule["match_type"])
        if pattern is None:
            continue
        allowed_ranges = []
        for exception in exceptions:
            if exception["rule_id"] not in (None, rule["id"]):
                continue
            allowed = word_pattern(exception["word"], exception["match_type"])
            if allowed:
                allowed_ranges.extend(match.span() for match in allowed.finditer(text))
        # 예외 단어가 포함되더라도 메시지의 나머지 금지어까지 면제하지 않는다.
        if any(
            not any(start <= match.start() and match.end() <= end for start, end in allowed_ranges)
            for match in pattern.finditer(text)
        ):
            matched.append(rule)
    return matched


def make_plan(rules):
    """금지어를 자동 경고·타임아웃으로 처리하고 같은 메시지의 중복 집행을 방지한다."""
    aliases = {"warn": "warn", "warning": "warn", "경고": "warn",
               "timeout": "timeout", "타임아웃": "timeout",
               "fine": "fine", "범칙금": "fine", "과태료": "fine",
               "review": "warn", "검토": "warn", "review_only": "warn"}
    timeouts = []
    warnings = False
    deferred = False
    errors = []
    automatic_rules = []
    for rule in rules:
        kind = aliases.get(rule["punishment_type"])
        automatic_rules.append(rule)
        if kind == "timeout":
            seconds = rule["timeout_seconds"]
            if isinstance(seconds, int) and 1 <= seconds <= 28 * 86400:
                timeouts.append(seconds)
            else:
                errors.append(f"규칙 #{rule['id']}: 타임아웃 범위 오류")
        elif kind == "warn":
            warnings = True
        elif kind == "fine":
            warnings = True
        else:
            errors.append(f"규칙 #{rule['id']}: 지원하지 않는 제재 설정")
    kind = ("timeout" if timeouts else "warn" if warnings else "deferred" if deferred
            else "invalid")
    return {
        "kind": kind, "seconds": max(timeouts, default=0),
        "delete": any(rule["delete_message"] or rule["punishment_type"] in ("review", "검토", "review_only") for rule in automatic_rules),
        "deferred_fine": deferred, "errors": errors,
        "review_rule_ids": [],
        "fine_rule_ids": [rule['id'] for rule in automatic_rules if rule['punishment_type'] not in ('review','검토','review_only')],
        "fine_eligible": any(rule['punishment_type'] not in ('review','검토','review_only') for rule in automatic_rules),
    }


def log_result(cursor, event, result, detail, action_id=None, actor_id=None):
    """집행 결과를 DB에 보존하고 공개 제재 뉴스만 별도로 예약한다."""
    from util.audit_logs import redact_content
    detail=redact_content(detail)
    stamp = int(time.time())
    log_id = insert_data(cursor, "moderation_logs", {
        "action_id": action_id, "event": event, "result": result,
        "detail": detail[:1500], "actor_id": actor_id, "created_at": stamp,
    })
    from util.log_store import from_moderation
    from_moderation(cursor,{'id':log_id,'action_id':action_id,'event':event,'result':result,
        'detail':detail[:1500],'actor_id':actor_id,'created_at':stamp})
    notification_events = {
        "집행 완료", "집행 예외", "재시작 복구", "오탐 정정", "관리자 검토 확인",
        "오탐 타임아웃 해제",
        "처벌 취소", "처벌 감형", "처벌 변경 실패", "처벌 변경 중단",
        "감옥 갱신", "감옥 갱신 실패", "감옥 형기 종료",
        "벌금 안내", "벌금 감형 안내",
        "벌금 납부",
        "처형 예약", "예약 제재 실패",
    }
    if action_id is not None and event in notification_events:
        action = select_one(cursor, "moderation_actions", {"id": action_id})
        if action:
            queue_punishment_news(cursor, action, event, result, stamp)
    return log_id


def claim_message(db, message, rules, plan):
    """메시지 고유 키와 감지 당시 금지어를 저장하여 중복 집행과 과거 사유 변경을 막는다."""
    with transaction(db) as cursor:
        if select_one(cursor, "moderation_actions", {"message_id": message.id}):
            return None
        rule_ids = [rule["id"] for rule in rules]
        return insert_data(cursor, "moderation_actions", {
            "message_id": message.id, "guild_id": message.guild.id,
            "channel_id": message.channel.id, "user_id": message.author.id,
            "rule_ids": json.dumps(rule_ids), "punishment_type": plan["kind"],
            "matched_words": json.dumps(list(dict.fromkeys(rule["word"] for rule in rules)), ensure_ascii=False),
            "reason": ("금지 단어 감지 · 관리자 검토 대기 · 규칙 " if plan["kind"] == "review"
                       else "금지 단어 규정 위반 · 규칙 ") + ", ".join(map(str, rule_ids)),
            "timeout_seconds": plan["seconds"], "created_at": int(time.time()),
            "department_id": resolve_department(cursor, message.author.id,
                                                [role.id for role in getattr(message.author, "roles", ())]),
        })


def format_matched_words(action, cursor=None, limit=1000):
    """감지 당시 저장한 단어를 표시하고 이전 기록은 현재 규칙 참고임을 구분한다."""
    action = dict(action)
    if action.get("source") == "manual":
        return "수동 처벌 · 자동 감지 없음"
    raw = action.get("matched_words")
    prefix = ""
    if raw is not None:
        try:
            words = json.loads(raw)
        except (ValueError, TypeError):
            return "저장된 감지 단어를 읽을 수 없습니다."
        if not isinstance(words, list) or any(not isinstance(word, str) for word in words):
            return "저장된 감지 단어 형식이 올바르지 않습니다."
        if not words:
            return "감지된 금지어 없음"
    else:
        words = []
        if cursor is not None:
            try:
                rule_ids = json.loads(action.get("rule_ids") or "[]")
            except (ValueError, TypeError):
                rule_ids = []
            if isinstance(rule_ids, list):
                for rule_id in rule_ids:
                    if type(rule_id) is not int or not 0 < rule_id < 2**63:
                        continue
                    rule = select_one(cursor, "banned_words", {"id": rule_id})
                    if rule and rule["word"] not in words:
                        words.append(rule["word"])
        if not words:
            return "이전 기록 · 당시 감지 단어가 저장되지 않았습니다."
        prefix = "당시 단어 미저장 · 현재 규칙 참고: "
    display = []
    for word in words:
        word = word.replace("\r", " ").replace("\n", " ")
        display.append(discord.utils.escape_markdown(discord.utils.escape_mentions(word)))
    text = prefix + ", ".join(display)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def save_punishment(cursor, action, bot_id):
    """실제로 성공한 제재만 기존 시민 처벌 기록에 연결한다."""
    if action["sanction_status"] != "success":
        return None
    if not select_one(cursor, "citizens", {"user_id": action["user_id"]}):
        return None
    return insert_data(cursor, "punishments", {
        "user_id": action["user_id"], "admin_id": action.get("executor_id") or bot_id,
        "punishment_type": action["punishment_type"], "reason": action["reason"],
        "duration": action["timeout_seconds"] if action["punishment_type"] == "timeout" else 0,
        "created_at": int(time.time()), "expires_at": action.get("timeout_applied_until"),
        "is_automatic": int(action.get("source", "automatic") != "manual"),
    })


def audit_change(cursor, actor_id, action, details, target_id=None):
    """금지어 정책 변경과 오탐 정정을 기존 관리자 감사 테이블에 기록한다."""
    from util.audit_logs import redact_content
    details=redact_content(details)
    ident=insert_data(cursor, "admin_logs", {
        "admin_id": actor_id, "target_id": target_id, "action": action,
        "details": details[:1500], "created_at": int(time.time()),
    })
    from util.log_store import from_admin
    from_admin(cursor,{'id':ident,'admin_id':actor_id,'target_id':target_id,'action':action,
        'details':details[:1500],'created_at':int(time.time())})


def finish_action(db, action_id, outcome, bot_id):
    """집행별 실제 결과와 시민 처벌 기록을 하나의 DB 트랜잭션에 저장한다."""
    with transaction(db) as cursor:
        update_data(cursor, "moderation_actions", outcome, {"id": action_id})
        action = select_one(cursor, "moderation_actions", {"id": action_id})
        punishment_id = save_punishment(cursor, action, bot_id)
        if punishment_id:
            update_data(cursor, "moderation_actions", {"punishment_id": punishment_id}, {"id": action_id})
        if action["punishment_type"] == "timeout" and action["sanction_status"] == "success" and action["timeout_applied_until"] is not None:
            cursor.execute(
                "INSERT OR IGNORE INTO punishment_timeout_history VALUES (?,?,?)",
                (action_id, action["timeout_applied_until"], int(time.time())),
            )
        log_result(cursor, "집행 완료", outcome["status"], json.dumps(outcome, ensure_ascii=False), action_id, action.get("executor_id") or bot_id)


def remaining_timeout(cursor, action, stamp):
    """취소할 처벌을 제외한 유효 제재와 추적되지 않은 기존 타임아웃의 만료일을 구한다."""
    unresolved = cursor.execute(
        "SELECT 1 FROM moderation_actions WHERE user_id=? AND id!=? AND punishment_type='timeout' "
        "AND status IN ('pending','interrupted') AND (timeout_applied_until IS NULL OR timeout_applied_until>?) LIMIT 1",
        (action["user_id"], action["id"], stamp),
    ).fetchone()
    if unresolved:
        raise ValueError("같은 사용자에게 결과가 불명확한 타임아웃이 있어 실제 상태의 수동 확인이 필요합니다.")
    row = cursor.execute(
        "SELECT MAX(timeout_applied_until) FROM moderation_actions WHERE user_id=? AND id!=? "
        "AND punishment_type='timeout' AND sanction_status='success' AND is_revoked=0 "
        "AND is_false_positive=0 AND timeout_applied_until>?",
        (action["user_id"], action["id"], stamp),
    ).fetchone()
    remaining = row[0] or 0
    previous = action.get("previous_timeout_until") or 0
    if previous > stamp:
        tracked = cursor.execute(
            "SELECT 1 FROM punishment_timeout_history h JOIN moderation_actions a ON a.id=h.action_id "
            "WHERE a.user_id=? AND ABS(h.expires_at-?)<=1 LIMIT 1",
            (action["user_id"], previous),
        ).fetchone()
        if not tracked:
            remaining = max(remaining, previous)
    return remaining or None
