"""기존 지역과 시민 원장을 변경하지 않고 행정구역 조회 자료를 만든다."""

import unicodedata


def region_rows(connection):
    """재적 시민 수와 현금·주식 평가액을 중복 합산 없이 지역별로 집계한다."""
    return [dict(row) for row in connection.execute('''
        SELECT d.*,COALESCE(c.population,0) population,COALESCE(c.cash,0) cash,
               COALESCE(c.stock_value,0) stock_value,
               COALESCE(c.cash,0)+COALESCE(c.stock_value,0) assets
        FROM departments d LEFT JOIN (
            SELECT c.department,COUNT(*) population,SUM(c.balance) cash,
                   SUM(COALESCE(h.value,0)) stock_value
            FROM citizens c LEFT JOIN (
                SELECT h.user_id,SUM(h.quantity*s.price) value FROM holdings h
                JOIN stocks s ON s.id=h.stock_id GROUP BY h.user_id
            ) h ON h.user_id=c.user_id WHERE c.is_active=1 GROUP BY c.department
        ) c ON c.department=d.id ORDER BY d.id
    ''').fetchall()]


def region_key(value):
    """지역 이름을 유니코드 정규화하고 대소문자 차이를 제거한다."""
    return unicodedata.normalize('NFKC', str(value)).strip().casefold()


def select_region(connection, rows, user_id, name=None):
    """인자 생략 시 본인 등록 거주지, 지정 시 지역 번호나 정확한 이름으로 찾는다."""
    if name is None:
        citizen = connection.execute('SELECT department FROM citizens WHERE user_id=?', (user_id,)).fetchone()
        if citizen is None:
            raise ValueError('등록 거주지가 없습니다. 시민권 신청을 먼저 진행하거나 지역 인구의 name에 지역을 지정해주세요.')
        name = str(citizen['department'])
    key = region_key(name)
    for row in rows:
        if region_key(row['name']) == key or (key.isascii() and key.isdecimal() and int(key) == row['id']):
            return row
    raise ValueError('해당 지역을 찾을 수 없습니다. 지역 목록 또는 자동완성에서 선택해주세요.')


def regional_ranks(rows, key):
    """같은 집계값은 공동 순위로 표시하고 지역 번호로 표시 순서를 고정한다."""
    ordered = sorted(rows, key=lambda row: (-row[key], row['id']))
    result, rank, last = [], 0, None
    for index, row in enumerate(ordered, 1):
        if row[key] != last:
            rank = index
            last = row[key]
        result.append((rank, row))
    return result
