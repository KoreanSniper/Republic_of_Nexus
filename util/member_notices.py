"""입퇴장 이미지 알림의 스냅샷과 재시작 가능한 전송 대기열을 관리한다."""

import json


def migrate_member_notices(db):
    """시민·경제 테이블을 변경하지 않고 알림 전용 대기열을 추가한다."""
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS member_notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_key TEXT NOT NULL UNIQUE,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('welcome','departure')),
            payload TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            next_attempt INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            message_id INTEGER,
            error TEXT NOT NULL DEFAULT ''
        )""")


def notice_channels(values):
    """환경에서 로딩된 두 채널 ID만 검사하고 빈 항목은 비활성화한다."""
    result = {}
    for kind, key in (("welcome", "WELCOME_CHANNEL_ID"), ("departure", "LEAVE_CHANNEL_ID")):
        value = values.get(key, "").strip()
        if not value:
            continue
        if not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**63:
            raise ValueError(f"{key}에는 채널 ID 숫자를 입력하세요.")
        result[kind] = int(value)
    return result


def queue_member_notice(db, member, kind, stamp):
    """관측한 가입 회차별 한 건만 저장하고 시민·재산 정보는 읽기만 한다."""
    citizen = db.execute("""SELECT c.citizen_id,d.name FROM citizens c
        LEFT JOIN departments d ON d.id=c.department WHERE c.user_id=?""", (member.id,)).fetchone()
    payload = {
        "name": member.display_name,
        "citizen_id": f"NR-{citizen['citizen_id']:06d}" if citizen else "미등록",
        "department": citizen["name"] if citizen else "미등록",
        "registered": citizen is not None,
        "bot": member.bot,
        "stamp": stamp,
        "avatar_url": str(member.display_avatar.with_size(256).with_static_format("png").url),
        "reason": "퇴장 원인 미확인" if kind == "departure" else "서버 입장",
        "departure_type": "unknown",
    }
    joined = member.joined_at.isoformat() if member.joined_at else f"observed-{stamp}"
    key = f"{member.guild.id}:{member.id}:{joined}:{kind}"
    with db:
        db.execute("""INSERT OR IGNORE INTO member_notices
            (event_key,guild_id,user_id,kind,payload,created_at,next_attempt)
            VALUES (?,?,?,?,?,?,?)""", (key, member.guild.id, member.id, kind,
            json.dumps(payload, ensure_ascii=False), stamp, stamp + (5 if kind == "departure" else 0)))
