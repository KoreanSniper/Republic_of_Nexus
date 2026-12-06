"""확정된 혁명 성공 결과를 공화국 차수와 국가 역사에 한 번만 반영한다."""

from util.moderation import transaction


def nation_labels(config, number=None):
    """국가명·공화국 차수로 서버와 설명 채널 표시를 검증해 만든다."""
    name = str(config.get("NATION_NAME", "")).strip()
    raw_number = str(number if number is not None else config.get("REPUBLIC_NUMBER", "1"))
    if not name or len(name) > 65 or not raw_number.isascii() or not raw_number.isdecimal() or int(raw_number) < 1:
        raise ValueError("국가명과 양의 정수 REPUBLIC_NUMBER를 확인하세요.")
    number = int(raw_number)
    fields = {"nation_name": name, "republic_number": number}
    try:
        description = str(config.get("NATION_DESCRIPTION_TEMPLATE", "{nation_name} 제{republic_number}공화국")).format(**fields)
        channel = str(config.get("NATION_STATS_NAME_TEMPLATE", "{nation_name}제{republic_number}공화국 통계")).format(**fields)
    except (KeyError, ValueError, IndexError) as error:
        raise ValueError("국가 표시 템플릿에는 {nation_name}·{republic_number}만 사용하세요.") from error
    title = f"{name} 제{number}공화국"
    if not 2 <= len(title) <= 100 or not 1 <= len(description) <= 120 or not 1 <= len(channel) <= 100:
        raise ValueError("서버 이름·설명·통계 채널 이름 길이를 확인하세요.")
    return {"name": name, "number": number, "title": title, "description": description, "channel": channel}


def migrate_nation(db):
    """기존 공화국·혁명·역사 테이블에 별도의 중복 반영 방지 원장을 추가한다."""
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS nation_revolution_updates (revolution_id INTEGER PRIMARY KEY REFERENCES revolutions(id),generation INTEGER NOT NULL,applied_at INTEGER NOT NULL)")


def ensure_republic(db, config, owner_id, stamp):
    """기존 활성 공화국을 우선하고 없을 때만 설정으로 최초 국가를 기록한다."""
    labels = nation_labels(config)
    with transaction(db) as cursor:
        active = cursor.execute("SELECT * FROM republics WHERE is_active=1").fetchone()
        if active is None:
            cursor.execute("INSERT INTO republics(generation,name,king_id,established_at,is_active) VALUES (?,?,?,?,1)",
                           (labels["number"], labels["title"], owner_id, stamp))
            active = cursor.execute("SELECT * FROM republics WHERE is_active=1").fetchone()
    return active


def apply_revolution_success(db, revolution_id, config, stamp):
    """완료·성공으로 확정된 혁명만 활성 공화국에 적용하고 동일 결과 재처리를 막는다."""
    with transaction(db) as cursor:
        previous = cursor.execute("SELECT generation FROM nation_revolution_updates WHERE revolution_id=?", (revolution_id,)).fetchone()
        if previous:
            return previous["generation"]
        revolution = cursor.execute("SELECT * FROM revolutions WHERE id=?", (revolution_id,)).fetchone()
        if revolution is None or revolution["status"] != "success" or revolution["ended_at"] is None:
            raise ValueError("완료된 혁명 성공 결과만 반영할 수 있습니다.")
        active = cursor.execute("SELECT * FROM republics WHERE is_active=1").fetchone()
        if active is None or active["id"] != revolution["republic_id"]:
            raise ValueError("혁명이 속한 공화국이 현재 활성 공화국과 다릅니다.")
        generation = active["generation"] + 1
        labels = nation_labels(config, generation)
        cursor.execute("UPDATE republics SET is_active=0,ended_at=?,end_reason=? WHERE id=?",
                       (revolution["ended_at"], f"혁명 #{revolution_id} 성공", active["id"]))
        cursor.execute("INSERT INTO republics(generation,name,king_id,established_at,is_active) VALUES (?,?,?,?,1)",
                       (generation, labels["title"], active["king_id"], revolution["ended_at"]))
        new_id = cursor.lastrowid
        cursor.execute("INSERT INTO history(republic_id,event_type,title,description,related_id,created_at) VALUES (?,?,?,?,?,?)",
                       (new_id, "republic_change", labels["title"]+" 출범", f"혁명 #{revolution_id} 성공으로 공화국 차수 변경", revolution_id, stamp))
        cursor.execute("INSERT INTO nation_revolution_updates VALUES (?,?,?)", (revolution_id, generation, stamp))
    return generation
