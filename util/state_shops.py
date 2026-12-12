"""국영 지역 상점의 역할 상품 설정과 한국 시간 월별 교체를 관리한다."""

import json
import re
from datetime import datetime

from util.economy import KST
from util.moderation import transaction

REGIONS=('Nexus','Arden','Velois','Lumière','Monterre','Serein','Valen','Norvel','Ester','Solea')


def month_key(stamp):
    """UTC 시각을 한국 시간 판매 월 식별자로 변환한다."""
    return datetime.fromtimestamp(stamp,KST).strftime('%Y-%m')


def next_month(stamp):
    """한국 시간 다음 달 첫날 0시를 UTC 타임스탬프로 반환한다."""
    now=datetime.fromtimestamp(stamp,KST)
    year,month=(now.year+1,1) if now.month==12 else (now.year,now.month+1)
    return int(datetime(year,month,1,tzinfo=KST).timestamp())


def empty_product(ident,name):
    """아직 확정되지 않은 이름·역할·가격에 안전한 입력 칸을 만든다."""
    return dict(id=ident,name=name,role_id='',price=None,description='')


def default_catalog(month):
    """공통 아홉 칸과 열 지역별 네 칸을 서로 독립적으로 준비한다."""
    return dict(limited_rotation_months=3,limited_rotation_anchor=month,
        fixed_products=[empty_product(f'fixed-{i:02}',f'고정 역할 상품 {i}') for i in range(1,10)],
        monthly_products={month:{str(region):[empty_product(f'{month}-{region:02}-{i}',f'{REGIONS[region-1]} 한정 역할 상품 {i}')
            for i in range(1,5)] for region in range(1,11)}})


def validate_catalog(config):
    """공통 아홉 개·월별 지역당 네 개와 역할 독점·가격·고유 ID를 검사한다."""
    from util.config_values import resolve_config
    config=resolve_config(config)
    if not isinstance(config,dict) or not isinstance(config.get('fixed_products'),list) or len(config['fixed_products'])!=9:
        raise ValueError('고정 역할 상품은 정확히 9개여야 합니다.')
    if not isinstance(config.get('monthly_products'),dict):
        raise ValueError('monthly_products에 월별 상품 목록을 설정해주세요.')
    months=config.get('limited_rotation_months',3)
    if type(months) is not int or not 1<=months<=12:
        raise ValueError('한정 상품 교체 간격은 1~12개월 정수로 설정해주세요.')
    try:
        datetime.strptime(config.get('limited_rotation_anchor','2026-12'),'%Y-%m')
    except (ValueError,TypeError):
        raise ValueError('교체 기준 월은 YYYY-MM 형식이어야 합니다.') from None
    def check(items,seen_ids,seen_roles):
        """상품 하나의 표시 값과 실제 설정된 역할의 중복을 검사한다."""
        for item in items:
            if not isinstance(item,dict):
                raise ValueError('상품 설정은 JSON 객체여야 합니다.')
            ident=item.get('id')
            if not isinstance(ident,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}',ident) or ident in seen_ids:
                raise ValueError('상품 ID는 중복 없는 영문·숫자·하이픈·밑줄 1~64자로 설정해주세요.')
            seen_ids.add(ident)
            if not isinstance(item.get('name'),str) or not 1<=len(item['name'])<=80:
                raise ValueError('상품 이름은 1~80자로 설정해주세요.')
            if not isinstance(item.get('description',''),str) or len(item.get('description',''))>300:
                raise ValueError('상품 설명은 최대 300자로 설정해주세요.')
            price=item.get('price')
            if price is not None and (type(price) is not int or not 1<=price<=10**12):
                raise ValueError('상품 가격은 양의 정수 Nex 또는 미설정 null이어야 합니다.')
            role=item.get('role_id')
            if role not in ('',None):
                if not str(role).isascii() or not str(role).isdecimal() or not 0<int(role)<2**63 or int(role) in seen_roles:
                    raise ValueError('역할 ID는 중복 없는 Discord 역할 ID여야 합니다. 지역 한정 역할을 공유할 수 없습니다.')
                seen_roles.add(int(role))
    fixed_ids,fixed_roles=set(),set()
    check(config['fixed_products'],fixed_ids,fixed_roles)
    for month,regions in config['monthly_products'].items():
        try:
            datetime.strptime(month,'%Y-%m')
        except (TypeError,ValueError):
            raise ValueError('월별 상품 키는 YYYY-MM 형식이어야 합니다.') from None
        if not re.fullmatch(r'\d{4}-\d{2}',month) or not isinstance(regions,dict) or set(regions)!={str(i) for i in range(1,11)}:
            raise ValueError('매월 01~10 지역 상품을 키 1~10으로 모두 설정해주세요.')
        ids,roles=set(fixed_ids),set(fixed_roles)
        for items in regions.values():
            if not isinstance(items,list) or len(items)!=4:
                raise ValueError('지역 한정 역할 상품은 지역마다 정확히 4개여야 합니다.')
            check(items,ids,roles)
    return config


def period_key(config,stamp):
    """설정된 기준 월부터 현재 삼 개월 판매 기간의 시작 월을 계산한다."""
    anchor=datetime.strptime(config.get('limited_rotation_anchor','2026-12'),'%Y-%m')
    now=datetime.fromtimestamp(stamp,KST)
    base=anchor.year*12+anchor.month-1
    distance=now.year*12+now.month-1-base
    span=config.get('limited_rotation_months',3)
    index=base+(distance//span)*span
    return f'{index//12:04}-{index%12+1:02}'


def next_rotation(config,stamp):
    """현재 판매 기간 이후의 한국 시간 교체 시각을 반환한다."""
    year,month=map(int,period_key(config,stamp).split('-'))
    index=year*12+month-1+config.get('limited_rotation_months',3)
    return int(datetime(index//12,index%12+1,1,tzinfo=KST).timestamp())


def products(config,region,category,stamp):
    """현재 판매 월과 지역에 해당하는 역할 상품만 복사해 반환한다."""
    if region not in range(1,11) or category not in ('fixed','limited','holiday'):
        raise ValueError('상점 지역 또는 상품 분류가 올바르지 않습니다.')
    if category=='holiday':
        return [dict(item) for item in config.get('_holiday_products',[]) if config.get('_holiday_day')==datetime.fromtimestamp(stamp,KST).strftime('%Y-%m-%d')]
    if category=='fixed':
        return [dict(item) for item in config['fixed_products']]
    month=period_key(config,stamp)
    items=config['monthly_products'].get(month,{}).get(str(region))
    if items is None:
        items=[empty_product(f'{month}-{region:02}-{i}',f'{REGIONS[region-1]} 한정 역할 상품 {i}') for i in range(1,5)]
    return [dict(item) for item in items]


def migrate_state_shops(db):
    """기존 상점 자료를 변경하지 않고 국영 상점의 월별 전환 기록만 추가한다."""
    with transaction(db) as cursor:
        cursor.execute('CREATE TABLE IF NOT EXISTS state_shop_months(month TEXT PRIMARY KEY,activated_at INTEGER NOT NULL)')


def activate_month(db,stamp,config=None):
    """재실행과 여러 지역의 동시 갱신에서도 판매 월을 한 번만 기록한다."""
    with transaction(db) as cursor:
        return cursor.execute('INSERT OR IGNORE INTO state_shop_months(month,activated_at) VALUES (?,?)',(period_key(config,stamp) if config else month_key(stamp),stamp)).rowcount==1
