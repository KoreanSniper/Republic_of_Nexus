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


