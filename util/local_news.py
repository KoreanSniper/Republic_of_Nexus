"""제재 결과를 식별 정보가 없는 지역 기사로 변환하고 게시 대기열에 저장한다."""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import discord

from util.db_utils import create_table, insert_data, select_data, select_one, update_data
from util.embed import create_embed

REGIONS = {
    1: ("Nexus", "Nexus"), 2: ("Arden", "Arden"), 3: ("Velois", "벨로아"),
    4: ("Lumière", "Lumière"), 5: ("Monterre", "Monterre"), 6: ("Serein", "Serein"),
    7: ("Valen", "Valen"), 8: ("Norvel", "Norvel"), 9: ("Ester", "Ester"), 10: ("Solea", "Solea"),
}


def configure_department_roles(db, environment_values):
    """환경변수로 지정한 지역 역할만 DB에 연결하고 미지정 지역의 기존 값은 유지한다."""
    configured = {}
    for department_id, raw_value in environment_values.items():
        value = (raw_value or "").strip()
        if not value:
            continue
        if not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**63:
            raise ValueError(f"DEPARTMENT_ROLE_{department_id}_ID에는 실제 Discord 역할 ID 숫자를 입력하세요.")
        configured[department_id] = int(value)
    if len(set(configured.values())) != len(configured):
        raise ValueError("하나의 역할을 여러 행정구역에 연결할 수 없습니다.")
    if configured:
        with db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.cursor()
            for row in select_data(cursor, "departments"):
                if row["id"] not in configured and row["role_id"] in configured.values():
                    raise ValueError(f"해당 역할은 이미 {row['id']}번 지역에 연결되어 있습니다. 두 지역의 역할 설정을 함께 수정하세요.")
            for department_id in configured:
                if not select_one(cursor, "departments", {"id": department_id}):
                    raise ValueError(f"{department_id}번 행정구역이 DB에 없습니다.")
                update_data(cursor, "departments", {"role_id": None}, {"id": department_id})
            for department_id, role_id in configured.items():
                update_data(cursor, "departments", {"role_id": role_id}, {"id": department_id})
    return {row["id"]: row["role_id"] for row in select_data(db.cursor(), "departments")}


def migrate_local_news(cursor):
    """기존 시민·처벌 데이터를 변경하지 않고 익명 기사 전송 대기열을 추가한다."""
    create_table(cursor, "regional_punishment_news", {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "action_id": "INTEGER NOT NULL REFERENCES moderation_actions(id)",
        "article_type": "TEXT NOT NULL CHECK(article_type IN ('punishment','correction'))",
        "department_id": "INTEGER REFERENCES departments(id)",
        "payload": "TEXT NOT NULL",
        "created_at": "INTEGER NOT NULL",
        "delivered_at": "INTEGER",
        "published_channel_id": "INTEGER",
        "message_id": "INTEGER",
        "suppressed": "INTEGER NOT NULL DEFAULT 0",
        "attempts": "INTEGER NOT NULL DEFAULT 0",
        "error": "TEXT",
    })
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS regional_news_once ON regional_punishment_news(action_id,article_type)")


def resolve_department(cursor, user_id, role_ids=()):
    """시민 DB의 거주지를 우선하고 미등록자는 일치하는 단일 지역 역할로만 판단한다."""
    citizen = select_one(cursor, "citizens", {"user_id": user_id})
    if citizen and citizen["department"] in REGIONS:
        return citizen["department"]
    matches = [row["id"] for row in select_data(cursor, "departments")
               if row["role_id"] is not None and row["role_id"] in role_ids]
    return matches[0] if len(matches) == 1 else None


def queue_punishment_news(cursor, action, event, result, stamp):
    """성공한 제재만 익명 기사로 예약하고 취소된 미게시 기사는 게시하지 않는다."""
    if event == "집행 완료":
        if action["sanction_status"] != "success" or action["punishment_type"] not in ("warn", "timeout", "ban", "fine", "confiscate"):
            return
        if action.get("is_revoked") or action["is_false_positive"]:
            return
        article_type = "punishment"
        department_id = action.get("department_id")
    elif event in ("오탐 정정", "처벌 취소") and result == "success":
        original = select_one(cursor, "regional_punishment_news", {"action_id": action["id"], "article_type": "punishment"})
        if not original:
            return
        if original["delivered_at"] is None:
            update_data(cursor, "regional_punishment_news", {"suppressed": 1}, {"id": original["id"]})
            return
        article_type = "correction"
        department_id = original["department_id"]
    else:
        return
    if select_one(cursor, "regional_punishment_news", {"action_id": action["id"], "article_type": article_type}):
        return
    # 자유 입력 사유·대상 ID·닉네임·처리 번호·메시지 원문은 공개용 payload에 넣지 않는다.
    payload = {
        "kind": action["punishment_type"], "source": action.get("source", "automatic"),
        "article_type": article_type, "at": stamp,
    }
    insert_data(cursor, "regional_punishment_news", {
        "action_id": action["id"], "article_type": article_type, "department_id": department_id,
        "payload": json.dumps(payload, ensure_ascii=False), "created_at": stamp,
    })


def build_news_embed(department_id, payload, corrected=False):
    """지역 시민이라는 익명 표현과 정해진 기사 문구만 사용해 임베드를 만든다."""
    paper_name, region = REGIONS[department_id]
    correction = corrected or payload["article_type"] == "correction"
    if correction:
        title = f"{region} 시민 제재 보도 정정"
        content = (f"{region} 지역 시민의 제재에 관한 보도 내용에 변동이 발생했습니다.\n\n"
                   "관련 조치가 재검토를 거쳐 취소되어 해당 보도를 정정합니다.")
        color = 0x95A5A6
        category = "📝 정정"
    else:
        headings = {"warn": "서버 규정 관련 경고", "timeout": "서버 규정에 따른 활동 제한",
                    "ban": "서버 규정에 따른 영구 추방", "fine": "서버 규정에 따른 벌금 부과", "confiscate":"서버 규정에 따른 재산몰수"}
        outcomes = {"warn": "해당 시민에게 경고가 전달되었습니다.",
                    "timeout": "해당 시민에게 일정 기간 서버 활동 제한이 적용되었습니다.",
                    "ban": "해당 시민에 대한 서버 영구 추방(BAN)이 집행되었습니다.",
                    "fine": "해당 시민에게 벌금이 부과되었습니다. 납부한 금액을 제외한 나머지는 미납으로 처리됩니다.",
                    "confiscate":"해당 시민의 계좌에 보유된 Nex 전액이 몰수되었습니다."}
        title = f"{region} 시민, {headings[payload['kind']]}"
        process = "관리자에 의해" if payload["source"] == "manual" else "서버의 자동 관리 정책에 따라"
        content = f"{region} 지역에서 서버 규정에 따른 관리 조치가 이루어졌습니다.\n\n{process} {outcomes[payload['kind']]}"
        color = 0xE67E22
        category = "🛡️ 치안"
    embed = create_embed(title=title, description=content, color=discord.Color(color))
    embed.set_author(name=f"{paper_name.upper()} LOCAL NEWS")
    date = datetime.fromtimestamp(payload["at"], ZoneInfo("Asia/Seoul")).strftime("%Y.%m.%d")
    embed.set_footer(text=f"{category} · {date}")
    return embed
