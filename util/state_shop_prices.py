"""국영 역할 상품의 정수 가격을 날짜별로 저장하고 누락된 변동을 복구한다."""

import copy
from datetime import datetime
import random

from util.economy import KST, DAY, midnight
from util.moderation import transaction

DEFAULT_POLICY = {
    'enabled': True,
    'interval_days': 3,
    'daily_change_percent': 10,
    'normal_up_probability_percent': 50,
    'low_up_probability_percent': 75,
    'high_up_probability_percent': 25,
    'low_base_divisor': 10,
    'high_base_multiplier': 10,
}


def price_policy(config):
    """가격 변동률·상승 확률·경계 설정을 확인하고 누락된 값만 보완한다."""
    raw = config.get('price_fluctuation', {})
    if not isinstance(raw, dict):
        raise ValueError('price_fluctuation은 JSON 객체로 설정해주세요.')
    policy = {**DEFAULT_POLICY, **raw}
    if type(policy['enabled']) is not bool:
        raise ValueError('가격 변동 enabled는 JSON true 또는 false여야 합니다.')
    for key, lower, upper in (
        ('interval_days', 1, 365),
        ('daily_change_percent', 1, 99), ('normal_up_probability_percent', 0, 100),
        ('low_up_probability_percent', 0, 100), ('high_up_probability_percent', 0, 100),
        ('low_base_divisor', 2, 1000), ('high_base_multiplier', 2, 1000)):
        if type(policy[key]) is not int or not lower <= policy[key] <= upper:
            raise ValueError(f'{key}는 {lower}~{upper} 정수여야 합니다.')
    if not policy['low_up_probability_percent'] > policy['normal_up_probability_percent'] > policy['high_up_probability_percent']:
        raise ValueError('저가 구간 상승 확률 > 일반 상승 확률 > 고가 구간 상승 확률이어야 합니다.')
    return policy


def migrate_prices(db):
    """기존 재산·주문을 유지하고 가격 상태와 날짜별 추첨 이력만 추가한다."""
    with transaction(db) as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS state_shop_prices(
            series TEXT PRIMARY KEY,product_id TEXT NOT NULL,base_price INTEGER NOT NULL CHECK(base_price>0),
            price INTEGER NOT NULL CHECK(price>0),last_processed_at INTEGER NOT NULL,next_due_at INTEGER NOT NULL)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS state_shop_price_history(
            series TEXT NOT NULL,processed_at INTEGER NOT NULL,old_price INTEGER NOT NULL,price INTEGER NOT NULL,
            up_probability INTEGER NOT NULL,direction TEXT NOT NULL,PRIMARY KEY(series,processed_at))''')


def up_probability(current, base, policy):
    """기본가 1/10 이하에서는 상승 쪽으로, 10배 이상에서는 하락 쪽으로 기울인다."""
    if current * policy['low_base_divisor'] <= base:
        return policy['low_up_probability_percent']
    if current >= base * policy['high_base_multiplier']:
        return policy['high_up_probability_percent']
    return policy['normal_up_probability_percent']


def move_price(current, base, policy, draw):
    """전일 가격에 ±변동률을 적용하고 올림하여 유효한 정수 Nex로 제한한다."""
    chance = up_probability(current, base, policy)
    direction = 'up' if draw(100) < chance else 'down'
    percent = policy['daily_change_percent'] * (1 if direction == 'up' else -1)
    value = max(1, min(10**12, (current * (100 + percent) + 99) // 100))
    return value, chance, direction


def priced_catalog(db, config, stamp, draw=None):
    """기본 설정을 보존하며 당일 가격을 한 번만 계산해 조회·결제용 사본에 반영한다."""
    from util.national_calendar import holiday_products, discount_catalog
    from util.config_values import resolve_config
    config=resolve_config(config)
    policy = price_policy(config)
    result = copy.deepcopy(config)
    with transaction(db) as cursor:
        result['_holiday_products'] = holiday_products(cursor,stamp)
    existing_ids={item['id'] for item in result['fixed_products']}
    existing_ids.update(item['id'] for regions in result['monthly_products'].values() for items in regions.values() for item in items)
    existing_roles={str(item.get('role_id')) for item in result['fixed_products']}
    existing_roles.update(str(item.get('role_id')) for regions in result['monthly_products'].values() for items in regions.values() for item in items)
    if any(item['id'] in existing_ids or str(item['role_id']) in existing_roles for item in result['_holiday_products']):
        raise ValueError('공휴일 상품은 기존 상품과 다른 ID·역할을 사용하세요.')
    if not policy['enabled']:
        with transaction(db) as cursor:
            return discount_catalog(cursor,result,stamp)
    draw = draw or random.SystemRandom().randrange
    day = midnight(stamp)
    interval = policy['interval_days'] * DAY
    groups = [('fixed', result['fixed_products'], day, day), ('holiday',result['_holiday_products'],day,day)]
    span = result.get('limited_rotation_months', 3)
    for period, regions in result['monthly_products'].items():
        year, month = map(int, period.split('-'))
        beginning = int(datetime(year, month, 1, tzinfo=KST).timestamp())
        end_index = year * 12 + month - 1 + span
        ending = int(datetime(end_index // 12, end_index % 12 + 1, 1, tzinfo=KST).timestamp())
        for region, items in regions.items():
            groups.append((f'{period}:{region}', items, max(day, beginning), min(day, ending - DAY)))
    with transaction(db) as cursor:
        for category, items, initial_day, until in groups:
            for item in items:
                base = item.get('price')
                if type(base) is not int or base <= 0 or not item.get('role_id'):
                    continue
                # 가격·역할을 관리자가 교체하면 새 가격 계열을 시작한다.
                series = f"{category}:{item['id']}:{item['role_id']}:{base}"
                cursor.execute('''INSERT OR IGNORE INTO state_shop_prices
                    (series,product_id,base_price,price,last_processed_at,next_due_at) VALUES (?,?,?,?,?,?)''',
                    (series, item['id'], base, base, initial_day, initial_day + interval))
                row = cursor.execute('SELECT price,last_processed_at,next_due_at FROM state_shop_prices WHERE series=?', (series,)).fetchone()
                current, last = row[0], row[1]
                # 주기를 바꿔도 과거 가격을 초기화하지 않고 마지막 처리일부터 계산한다.
                due = last + interval
                while due <= until:
                    old = current
                    current, chance, direction = move_price(current, base, policy, draw)
                    cursor.execute('''INSERT INTO state_shop_price_history
                        (series,processed_at,old_price,price,up_probability,direction) VALUES (?,?,?,?,?,?)''',
                        (series, due, old, current, chance, direction))
                    last, due = due, due + interval
                cursor.execute('UPDATE state_shop_prices SET price=?,last_processed_at=?,next_due_at=? WHERE series=?',
                               (current, last, due, series))
                item['base_price'] = base
                item['price'] = current
    with transaction(db) as cursor:
        return discount_catalog(cursor,result,stamp)
