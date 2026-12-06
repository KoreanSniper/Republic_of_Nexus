"""상점과 시민이 공유하는 상품 정의를 관리한다."""

def register_goods(cursor, definitions):
    """상품 ID·이름 중복과 기존 식별자 변경을 막으며 공통 정의를 등록한다."""
    seen_ids, seen_names = set(), set()
    for value in definitions:
        ident, name, category = value['id'], value['name'], value['category']
        if not all(isinstance(item, str) and item.strip() for item in (ident, name, category)) or len(ident) > 80 or len(name) > 100:
            raise ValueError('상품 ID·이름·분류를 확인하세요.')
        if ident in seen_ids or name in seen_names:
            raise ValueError('공통 상품 ID 또는 이름이 중복됩니다.')
        seen_ids.add(ident)
        seen_names.add(name)
        existing = cursor.execute('SELECT * FROM goods_catalog WHERE id=? OR name=?', (ident, name)).fetchall()
        managed=next((row for row in existing if row['id']==ident and 'managed_in_db' in row.keys() and row['managed_in_db']),None)
        if managed is not None:
            continue
        if any(row['id'] != ident or row['name'] != name for row in existing):
            raise ValueError('기존 상품 ID·이름 연결은 자동 변경할 수 없습니다.')
        cursor.execute('INSERT INTO goods_catalog(id,name,category) VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET category=excluded.category', (ident, name, category))


def sync_catalog_metadata(cursor,definitions):
    """운영자가 DB에서 수정한 카탈로그는 보존하고 초기 설정의 입고 정책을 반영한다."""
    from util.economy import validate_amount
    for value in definitions:
        price=value.get('supply_price')
        if price is not None:
            validate_amount(price)
        emoji=value.get('emoji','📦')
        if not isinstance(emoji,str) or not emoji.strip() or len(emoji)>80 or '@' in emoji:
            raise ValueError('카탈로그 이모지를 확인해주세요.')
        cursor.execute('''UPDATE goods_catalog SET supply_price=?,consumable=?,is_active=?,emoji=?
            WHERE id=? AND managed_in_db=0''',(price,int(bool(value.get('consumable',False))),int(bool(value.get('is_active',True))),emoji,value['id']))

