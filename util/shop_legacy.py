"""백업된 과거 기업 소유 상점을 개인 소유 상점으로 정리한다."""

from util.moderation import transaction
from util.shop_backup import archive_enterprise_data


def detach_legacy_shops(db, directory=None):
    """상점 ID·재고·이력은 유지하고 기업 잔액·잔여 재고는 보관 자료로 남긴다."""
    rows=db.execute('SELECT * FROM shops WHERE company_id IS NOT NULL').fetchall()
    if not rows:
        return 0
    archive_enterprise_data(db,directory)
    with transaction(db) as cursor:
        for row in rows:
            owner=cursor.execute('SELECT owner_id FROM companies WHERE id=?',(row['company_id'],)).fetchone()
            if owner is None:
                raise ValueError('과거 운영자를 확인할 수 없어 상점 자료 이전을 중단했습니다.')
            cursor.execute('UPDATE shops SET legacy_company_id=company_id,company_id=NULL,owner_id=? WHERE id=?',(owner[0],row['id']))
            cursor.execute('UPDATE products SET company_id=NULL,seller_id=? WHERE shop_id=?',(owner[0],row['id']))
            cursor.execute("UPDATE shop_offers SET status='expired' WHERE shop_id=? AND status='pending'",(row['id'],))
    return len(rows)
