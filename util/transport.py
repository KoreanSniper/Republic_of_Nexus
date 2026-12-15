"""고정 노선 요금과 영구 이동 상태를 기존 경제 트랜잭션에 연결한다."""

from util.civic_runtime import execution_pending
from util.db_utils import insert_data, select_one, update_data
from util.economy import active_account, move_money, prior_request, save_request, validate_amount
from util.moderation import transaction
from util.sentence_time import parse_sentence_time
from util.transport_rates import distance_services


def configure_transport(db, payload, rates=None):
    """전체 설정을 검증한 뒤 교통수단과 노선별 요금·시간만 원자적으로 갱신한다."""
    from util.config_values import resolve_config
    payload=resolve_config(payload)
    vehicles, services, regions = payload.get("vehicles"), payload.get("services"), payload.get("regions", [])
    if not isinstance(vehicles, list) or not isinstance(services, list) or not isinstance(regions, list):
        raise ValueError("교통 설정에는 vehicles와 services 목록이 필요합니다.")
    if any(not isinstance(name, str) or not 1 <= len(name) <= 50 for name in vehicles) or len(set(vehicles)) != len(vehicles):
        raise ValueError("교통수단 이름은 1~50자의 고유 이름이어야 합니다.")
    if type(payload.get("distance_pricing", False)) is not bool:
        raise ValueError("distance_pricing은 true 또는 false여야 합니다.")
    if payload.get("distance_pricing"):
        if not isinstance(rates, dict):
            raise ValueError("거리 기반 교통에는 transport_rates.json 설정이 필요합니다.")
        services = services + distance_services(rates, vehicles)
    region_ids, region_names = set(), set()
    for region in regions:
        if not isinstance(region, dict) or type(region.get("id")) is not int or region["id"] <= 0 or not isinstance(region.get("name"), str) or not 1 <= len(region["name"]) <= 100:
            raise ValueError("추가 지역에는 양의 정수 id와 name이 필요합니다.")
        if region["id"] in region_ids or region["name"] in region_names:
            raise ValueError("추가 지역의 id와 name은 중복될 수 없습니다.")
        region_ids.add(region["id"])
        region_names.add(region["name"])
    rows, seen = [], set()
    for service in services:
        if not isinstance(service, dict):
            raise ValueError("각 노선은 객체여야 합니다.")
        ident, departure, destination = service.get("id"), service.get("departure"), service.get("destination")
        if any(type(value) is not int or value <= 0 for value in (ident, departure, destination)) or ident in seen or departure == destination:
            raise ValueError("고유한 노선 ID와 서로 다른 출발·도착 지역 ID가 필요합니다.")
        if service.get("transport") not in vehicles:
            raise ValueError("노선의 transport가 vehicles에 없습니다.")
        price = validate_amount(service.get("price"), allow_zero=True)
        if not isinstance(service.get("duration"), str):
            raise ValueError("노선 duration은 5M 같은 시간 문자열이어야 합니다.")
        duration = parse_sentence_time(service["duration"]).total_seconds()
        if not 0 < duration < 2**62:
            raise ValueError("이동 시간은 유한한 양의 기간이어야 합니다.")
        seen.add(ident)
        rows.append((ident, departure, destination, service["transport"], price, duration))
    with transaction(db) as cursor:
        for region in regions:
            current = select_one(cursor, "departments", {"id": region["id"]})
            if current and current["name"] != region["name"]:
                raise ValueError("기존 지역의 이름은 이 설정으로 덮어쓰지 않습니다. 추가 지역 ID를 확인하세요.")
            cursor.execute("INSERT OR IGNORE INTO departments(id,name) VALUES (?,?)", (region["id"], region["name"]))
            if not select_one(cursor, "departments", {"id": region["id"]}):
                raise ValueError("추가 지역 이름이 기존 지역과 겹칩니다.")
        for name in vehicles:
            # 기존 speed 필드는 호환성을 위해 유지하며 실제 시간은 노선별 duration_seconds를 사용합니다.
            cursor.execute("INSERT OR IGNORE INTO transport_types(name,speed) VALUES (?,1)", (name,))
        cursor.execute("UPDATE transport_services SET is_active=0")
        for ident, departure, destination, name, price, duration in rows:
            if not all(select_one(cursor, "departments", {"id": region}) for region in (departure, destination)):
                raise ValueError("노선에 지정한 지역이 departments에 없습니다.")
            vehicle = select_one(cursor, "transport_types", {"name": name})
            cursor.execute("INSERT INTO transport_services(id,departure,destination,transport_id,price,duration_seconds) VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET departure=excluded.departure,destination=excluded.destination,transport_id=excluded.transport_id,price=excluded.price,duration_seconds=excluded.duration_seconds,is_active=1",
                           (ident, departure, destination, vehicle["id"], price, duration))


def transport_quote(cursor, service_id):
    """현재 활성 노선의 고정 요금과 도착 예정 계산에 쓸 시간을 읽는다."""
    row = cursor.execute("SELECT s.*,t.name FROM transport_services s JOIN transport_types t ON t.id=s.transport_id WHERE s.id=? AND s.is_active=1 AND t.is_active=1", (service_id,)).fetchone()
    if not row:
        raise ValueError("이용 가능한 노선이 아닙니다. 터미널에서 다시 선택하세요.")
    return dict(row)


def member_departure(cursor, member):
    """현재 멤버의 지역 역할이 정확히 하나일 때만 출발 지역을 반환한다."""
    role_ids = {role.id for role in member.roles}
    matches = [row["id"] for row in cursor.execute("SELECT id,role_id FROM departments WHERE role_id IS NOT NULL").fetchall() if row["role_id"] in role_ids]
    if len(matches) != 1:
        raise ValueError("출발지를 확인할 수 없습니다. 지역 역할이 정확히 하나 있어야 합니다.")
    return matches[0]


def start_trip(db, user_id, quote, request_key, stamp, departure=None, travel_role_id=None):
    """단일 트랜잭션에서 잔액 차감·국고 입금·이동 및 중복 요청 기록을 저장한다."""
    parameters = {key: quote[key] for key in ("id", "departure", "destination", "transport_id", "price", "duration_seconds")}
    with transaction(db) as cursor:
        previous = prior_request(cursor, request_key, "transport", user_id, parameters)
        if previous is not None:
            return previous, False
        if execution_pending(cursor, user_id):
            raise ValueError("예약 제재 대기 중에는 이동할 수 없습니다.")
        account = active_account(cursor, user_id)
        current = transport_quote(cursor, quote["id"])
        if any(current[key] != value for key, value in parameters.items()):
            raise ValueError("확인 화면 이후 노선 요금이나 시간이 바뀌었습니다. 다시 선택하세요.")
        if (account["department"] if departure is None else departure) != quote["departure"]:
            raise ValueError("출발 지역이 변경되었습니다. 터미널에서 다시 선택하세요.")
        if select_one(cursor, "travel", {"user_id": user_id}):
            raise ValueError("이미 이동 중입니다. 도착 후 다시 신청하세요.")
        from util.tutorial import sponsor_flight
        sponsor_flight(cursor,user_id,current,request_key,stamp)
        arrival = stamp + quote["duration_seconds"]
        if arrival >= 2**63:
            raise ValueError("이동 예정 시각의 저장 범위를 초과했습니다.")
        move_money(cursor, f"user:{user_id}", "treasury", quote["price"], "transport", request_key, stamp,
                   f"{quote['departure']} → {quote['destination']} · {quote['name']}")
        if departure is not None:
            update_data(cursor, "citizens", {"department": departure}, {"user_id": user_id})
        data = {"user_id": user_id, "departure": quote["departure"], "destination": quote["destination"],
                "transport_id": quote["transport_id"], "price": quote["price"], "started_at": stamp, "arrival_at": arrival, "request_key": request_key}
        history_id = insert_data(cursor, "travel_history", {**data, "status": "travelling"})
        if cursor.execute("SELECT 1 FROM sqlite_master WHERE name='tutorial_flights'").fetchone():
            cursor.execute('UPDATE tutorial_flights SET history_id=? WHERE request_key=? AND user_id=?',
                           (history_id,request_key,user_id))
        insert_data(cursor, "travel", {**data, "history_id": history_id, "next_run": stamp, "travel_role_id": travel_role_id})
        result = {"arrival_at": arrival, "price": quote["price"], "history_id": history_id}
        save_request(cursor, request_key, "transport", user_id, parameters, result, stamp)
        return result, True


def finish_trip(db, user_id, stamp):
    """역할 전환 성공 뒤 거주지·이력·이동 잠금 해제를 함께 확정한다."""
    with transaction(db) as cursor:
        trip = select_one(cursor, "travel", {"user_id": user_id})
        if not trip:
            return False
        if trip["arrival_at"] > stamp or execution_pending(cursor, user_id):
            raise ValueError("도착 시각 전이거나 예약 제재 중인 이동은 완료할 수 없습니다.")
        update_data(cursor, "citizens", {"department": trip["destination"]}, {"user_id": user_id})
        from util.citizen_residence import record_residence
        record_residence(cursor,user_id,trip['destination'],trip['arrival_at'],'completed_transport')
        if trip["history_id"]:
            update_data(cursor, "travel_history", {"status": "completed", "completed_at": stamp}, {"id": trip["history_id"]})
        else:
            insert_data(cursor, "travel_history", {key: trip[key] for key in ("user_id", "departure", "destination", "transport_id", "price", "started_at", "arrival_at") } | {"status": "completed", "completed_at": stamp})
        cursor.execute("DELETE FROM travel WHERE user_id=?", (user_id,))
        return True
