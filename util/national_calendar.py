"""한국 날짜별 공휴일과 경제 혜택을 일별 스냅샷으로 보존한다."""

from datetime import datetime
import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo
from util.config_values import nex_value

KST = ZoneInfo('Asia/Seoul')
PATH = Path(__file__).resolve().parents[1] / 'config/holidays.json'


def load_holidays():
    """비밀 값이 없는 공휴일·기념 문구·전용 역할 상품 설정을 읽는다."""
    from util.config_values import read_config
    config = read_config(PATH)
    seen = set()
    for item in config['holidays']:
        if item['id'] in seen or type(item['discount_percent']) is not int or not 0 <= item['discount_percent'] < 100:
            raise ValueError('공휴일 식별자 중복 또는 할인율을 확인하세요.')
        seen.add(item['id'])
        if item.get('month_day'):
            datetime.strptime('2000-' + item['month_day'], '%Y-%m-%d')
        for day in item.get('dates', []):
            datetime.strptime(day, '%Y-%m-%d')
    return config


def table_exists(cursor, name):
    """기존 테이블의 존재 여부만 확인하고 운영 데이터를 초기화하지 않는다."""
    return cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def holidays_on(cursor, stamp, config=None):
    """고정일·지정일·해당 시점 공화국 수립일에 맞는 공휴일을 반환한다."""
    config = config or load_holidays()
    date = datetime.fromtimestamp(stamp, KST)
    republic = None
    if table_exists(cursor, 'republics'):
        republic = cursor.execute('''SELECT * FROM republics WHERE established_at<=?
            AND (ended_at IS NULL OR ended_at>?) ORDER BY established_at DESC LIMIT 1''', (stamp, stamp)).fetchone()
    result = []
    for item in config['holidays']:
        matched = item.get('month_day') == date.strftime('%m-%d') or date.strftime('%Y-%m-%d') in item.get('dates', [])
        if item['id'] == 'republic' and republic:
            established = datetime.fromtimestamp(republic['established_at'], KST)
            anniversary = config.get('republic_anniversaries', {}).get(str(republic['generation'])) or established.strftime('%m-%d')
            matched = matched or anniversary == date.strftime('%m-%d')
        if matched:
            result.append(dict(item))
    return result


def calendar_day(cursor, stamp):
    """그 날짜에 최초 확정한 공휴일 혜택을 재사용하여 오프라인 정산과 재실행을 일치시킨다."""
    cursor.execute('''CREATE TABLE IF NOT EXISTS national_calendar_days(
        day TEXT PRIMARY KEY,payload TEXT NOT NULL,created_at INTEGER NOT NULL)''')
    day = datetime.fromtimestamp(stamp, KST).strftime('%Y-%m-%d')
    row = cursor.execute('SELECT payload FROM national_calendar_days WHERE day=?', (day,)).fetchone()
    if row:
        return json.loads(row[0])
    config = load_holidays()
    holidays = holidays_on(cursor, stamp, config)
    value = dict(day=day, holidays=[dict(id=item['id'], name=item['name'], greeting=item.get('greeting', '')) for item in holidays],
                 discount_percent=max((item['discount_percent'] for item in holidays), default=0),
                 allowance=nex_value('holidays.daily_allowance') if holidays else None,
                 attendance_base=nex_value('attendance.holiday_base_reward') if holidays else nex_value('attendance.base_reward'))
    cursor.execute('INSERT OR IGNORE INTO national_calendar_days VALUES (?,?,?)', (day, json.dumps(value, ensure_ascii=False), stamp))
    return value


def holiday_products(cursor, stamp):
    """오늘 유효한 공휴일에 명시적으로 등록한 역할 상품만 반환한다."""
    active = {item['id'] for item in calendar_day(cursor, stamp)['holidays']}
    result = []
    for holiday in load_holidays()['holidays']:
        if holiday['id'] in active:
            for source in holiday.get('products', []):
                item = dict(source)
                item['holiday_id'] = holiday['id']
                result.append(item)
    if len(result) > 25:
        raise ValueError('동시 판매 공휴일 상품은 선택 메뉴당 최대 25개로 등록하세요.')
    seen_ids, seen_roles = set(), set()
    for item in result:
        if not re.fullmatch(r'holiday_[a-zA-Z0-9_-]{1,55}', str(item.get('id', ''))) or item['id'] in seen_ids:
            raise ValueError('공휴일 상품 ID는 holiday_로 시작하는 중복 없는 영문·숫자 식별자여야 합니다.')
        if not isinstance(item.get('name'), str) or not 1 <= len(item['name']) <= 80:
            raise ValueError('공휴일 상품 이름은 1~80자여야 합니다.')
        if not str(item.get('role_id', '')).isascii() or not str(item.get('role_id', '')).isdigit() or not 0 < int(item['role_id']) < 2**63 or str(item['role_id']) in seen_roles:
            raise ValueError('공휴일 상품의 역할 ID를 확인하세요.')
        if type(item.get('price')) is not int or not 1 <= item['price'] <= 10**12:
            raise ValueError('공휴일 상품 가격은 양의 정수 Nex여야 합니다.')
        seen_ids.add(item['id'])
        if not isinstance(item.get('description', ''), str) or len(item.get('description', '')) > 300:
            raise ValueError('공휴일 상품 설명은 300자 이하여야 합니다.')
        seen_roles.add(str(item['role_id']))
    return result


def discount_catalog(cursor, config, stamp):
    """당일 변동 가격에 최고 할인율 하나만 적용하고 정수 Nex로 올림한다."""
    today = calendar_day(cursor, stamp)
    percent = today['discount_percent']
    groups = [config['fixed_products'], config.get('_holiday_products', [])]
    groups.extend(items for regions in config['monthly_products'].values() for items in regions.values())
    for items in groups:
        for item in items:
            if type(item.get('price')) is int:
                item['market_price'] = item['price']
                item['discount_percent'] = percent
                item['price'] = (item['price'] * (100 - percent) + 99) // 100
    config['_holiday_day'] = today['day']
    config['_holiday_names'] = [item['name'] for item in today['holidays']]
    return config
