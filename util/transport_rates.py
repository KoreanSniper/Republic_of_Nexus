"""거리표·지형 계수·교통수단별 계산 상수를 정밀한 숫자로 검증한다."""

import hashlib
from decimal import Decimal, InvalidOperation, ROUND_CEILING, localcontext


def decimal_number(value, label, positive=False):
    """논리값·음수·무한대·숫자가 아닌 설정을 거부한다."""
    if type(value) not in (int, float, str):
        raise ValueError(f"{label}에는 숫자가 필요합니다.")
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"{label}에는 숫자가 필요합니다.") from error
    if not number.is_finite() or number < 0 or (positive and number == 0):
        raise ValueError(f"{label}에는 {'양수' if positive else '0 이상'}인 유한 숫자가 필요합니다.")
    return number


def prepare_rates(payload):
    """지역 순서·거리 행렬·지형·요금 및 시간 상수의 완전성을 검증한다."""
    from util.config_values import resolve_config
    payload=resolve_config(payload)
    if not isinstance(payload, dict):
        raise ValueError("거리 요금표는 JSON 객체여야 합니다.")
    policy = payload.get("calculation")
    if policy != {"time_unit": "seconds", "terrain_mode": "max", "terrain_applies_to": "total_time", "rounding": "ceil"}:
        raise ValueError("교통 계산은 초 단위·큰 지형 계수·전체 시간 적용·올림 기준이어야 합니다.")
    ids, distances, terrain, transportation = (payload.get(key) for key in ("region_ids", "distances_km", "terrain", "transportation"))
    if not isinstance(ids, list) or not ids or any(type(ident) is not int or ident <= 0 for ident in ids) or len(set(ids)) != len(ids):
        raise ValueError("region_ids에는 고유한 양의 정수 지역 ID가 필요합니다.")
    if not isinstance(distances, list) or len(distances) != len(ids) or any(not isinstance(row, list) or len(row) != len(ids) for row in distances):
        raise ValueError("거리 행렬 크기는 지역 ID 수와 같아야 합니다.")
    matrix = []
    for index, row in enumerate(distances):
        numbers = [decimal_number(value, "거리") for value in row]
        if numbers[index] != 0 or any(number <= 0 for destination, number in enumerate(numbers) if destination != index):
            raise ValueError("같은 지역 거리는 0, 다른 지역 거리는 양수여야 합니다.")
        matrix.append(numbers)
    if not isinstance(terrain, dict) or not isinstance(transportation, dict) or not transportation:
        raise ValueError("terrain과 transportation 설정이 필요합니다.")
    factors = {ident: decimal_number(terrain.get(str(ident)), f"지역 {ident} 지형", positive=True) for ident in ids}
    modes = {}
    for name, model in transportation.items():
        if not isinstance(name, str) or not 1 <= len(name) <= 50 or not isinstance(model, dict) or type(model.get("terrain")) is not bool:
            raise ValueError("교통수단에는 이름·계산 상수·논리형 terrain 값이 필요합니다.")
        modes[name] = {field: decimal_number(model.get(field), f"{name} {field}")
                       for field in ("base_price", "price_per_100km", "base_time", "time_per_100km")}
        modes[name]["terrain"] = model["terrain"]
    return {"region_ids": ids[:], "distances_km": matrix, "terrain": factors, "transportation": modes}


def distance_quote(rates, departure, destination, transport):
    """거리 비례 요금과 전체 시간에 지형을 적용한 최종 정수 견적을 계산한다."""
    ids = rates["region_ids"]
    if departure == destination or departure not in ids or destination not in ids or transport not in rates["transportation"]:
        raise ValueError("계산할 출발지·목적지·교통수단이 올바르지 않습니다.")
    model = rates["transportation"][transport]
    distance = rates["distances_km"][ids.index(departure)][ids.index(destination)]
    with localcontext() as context:
        context.prec = 60
        price = model["base_price"] + distance * model["price_per_100km"] / 100
        duration = model["base_time"] + distance * model["time_per_100km"] / 100
        terrain = max(rates["terrain"][departure], rates["terrain"][destination]) if model["terrain"] else Decimal(1)
        duration *= terrain
        return {"distance_km": distance, "terrain_factor": terrain,
                "price": int(price.to_integral_value(rounding=ROUND_CEILING)),
                "duration_seconds": int(duration.to_integral_value(rounding=ROUND_CEILING))}


def distance_services(payload, vehicles):
    """자기 지역을 제외한 모든 방향의 노선을 변하지 않는 ID로 생성한다."""
    rates = prepare_rates(payload)
    if any(name not in vehicles for name in rates["transportation"]):
        raise ValueError("거리 요금표의 교통수단은 vehicles에도 등록해야 합니다.")
    services = []
    for departure in rates["region_ids"]:
        for destination in rates["region_ids"]:
            if departure == destination:
                continue
            for name in rates["transportation"]:
                quote = distance_quote(rates, departure, destination, name)
                token = f"{departure}:{destination}:{name}".encode("utf-8")
                ident = 10**12 + int(hashlib.sha256(token).hexdigest()[:15], 16)
                services.append({"id": ident, "departure": departure, "destination": destination,
                                 "transport": name, "price": quote["price"], "duration": f"{quote['duration_seconds']}S"})
    return services
