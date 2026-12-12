"""국영 역할 상품의 견적·결제·지급 대기·환불을 기존 Nex 원장으로 처리한다."""

import json
import uuid

from util.economy import active_account,move_money,next_midnight
from util.moderation import transaction,audit_change
from util.civic_runtime import execution_pending,has_active_prison_sentence
from util.state_shops import products,period_key,next_rotation


def migrate_orders(db):
    """기존 상점·잔액을 유지하며 역할 상품 주문과 중복 방지 인덱스만 추가한다."""
    with transaction(db) as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS state_shop_orders(
            id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,role_id INTEGER NOT NULL,price INTEGER NOT NULL CHECK(price>0),
            snapshot TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'quoted',created_at INTEGER NOT NULL,expires_at INTEGER NOT NULL,
            settled_at INTEGER,next_attempt INTEGER NOT NULL DEFAULT 0,error TEXT,lease TEXT,lease_until INTEGER NOT NULL DEFAULT 0)''')
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS state_shop_role_once ON state_shop_orders(user_id,role_id) WHERE status IN ('pending','delivered','refund_pending')")
        cursor.execute('CREATE INDEX IF NOT EXISTS state_shop_order_due ON state_shop_orders(status,next_attempt,lease_until)')


def buyer_account(db,user,region,stamp):
    """현재 지역의 활성 시민만 제재·이동 중이 아닐 때 역할 상품을 구매하게 한다."""
    account=active_account(db.cursor(),user)
    if account['department']!=region:
        raise ValueError('현재 등록 지역의 국영 상점에서 구매해주세요.')
    if db.execute('SELECT 1 FROM travel WHERE user_id=?',(user,)).fetchone():
        raise ValueError('이동 중에는 역할 상품을 구매할 수 없습니다.')
    if execution_pending(db.cursor(),user) or has_active_prison_sentence(db,user,stamp):
        raise ValueError('현재 제재 상태에서는 역할 상품을 구매할 수 없습니다.')
    return account


def product_snapshot(config,region,category,ident,stamp):
    """현재 판매 기간의 설정 완료 상품만 변경 감지용 스냅샷으로 반환한다."""
    item=next((item for item in products(config,region,category,stamp) if item['id']==ident),None)
    if item is None or not item.get('role_id') or type(item.get('price')) is not int or item['price']<=0:
        raise ValueError('현재 판매하지 않거나 역할·가격 설정이 끝나지 않은 상품입니다.')
    return dict(region=region,category=category,product_id=ident,name=item['name'],role_id=int(item['role_id']),price=item['price'],
        period=period_key(config,stamp) if category=='limited' else config.get('_holiday_day') if category=='holiday' else None,
        period_end=next_rotation(config,stamp) if category=='limited' else next_midnight(stamp) if category=='holiday' else None,
        pricing_day=config.get('_holiday_day'),market_price=item.get('market_price',item['price']),
        discount_percent=item.get('discount_percent',0))


def order_row(db,ident,user=None):
    """주문을 조회하고 다른 시민의 주문 확인·재실행을 차단한다."""
    row=db.execute('SELECT * FROM state_shop_orders WHERE id=?',(ident,)).fetchone()
    if row is None or (user is not None and row['user_id']!=user):
        raise ValueError('본인의 유효한 구매 요청을 찾을 수 없습니다.')
    return dict(row)


def create_quote(db,user,snapshot,stamp):
    """가격·역할·판매 기간을 고정한 오 분 견적을 만들고 아직 Nex를 차감하지 않는다."""
    ident=uuid.uuid4().hex
    with transaction(db) as cursor:
        buyer_account(db,user,snapshot['region'],stamp)
        if cursor.execute("SELECT 1 FROM state_shop_orders WHERE user_id=? AND role_id=? AND status IN ('pending','delivered','refund_pending')",(user,snapshot['role_id'])).fetchone():
            raise ValueError('이미 구매했거나 지급·환불 처리 중인 역할 상품입니다.')
        cursor.execute('INSERT INTO state_shop_orders(id,user_id,role_id,price,snapshot,created_at,expires_at) VALUES (?,?,?,?,?,?,?)',
            (ident,user,snapshot['role_id'],snapshot['price'],json.dumps(snapshot,ensure_ascii=False,sort_keys=True),stamp,stamp+300))
    return order_row(db,ident,user)


def charge_order(db,ident,user,current,stamp):
    """조건이 같은 견적만 한 번 결제하고 국고 입금과 지급 대기 주문을 함께 저장한다."""
    with transaction(db) as cursor:
        row=order_row(db,ident,user)
        if row['status']!='quoted':
            return row
        if row['expires_at']<=stamp:
            raise ValueError('구매 확인 시간이 만료되었습니다. 상품을 다시 선택해주세요.')
        if json.loads(row['snapshot'])!=current:
            raise ValueError('가격·역할 또는 판매 기간이 변경되었습니다. 새 상품 목록에서 다시 확인해주세요.')
        buyer_account(db,user,current['region'],stamp)
        if cursor.execute("SELECT 1 FROM state_shop_orders WHERE user_id=? AND role_id=? AND status IN ('pending','delivered','refund_pending')",(user,row['role_id'])).fetchone():
            raise ValueError('이미 구매했거나 지급·환불 처리 중인 역할 상품입니다.')
        move_money(cursor,f'user:{user}','treasury',row['price'],'state_role_purchase',f'state-role:{ident}:pay',stamp,current['name'])
        cursor.execute("UPDATE state_shop_orders SET status='pending',next_attempt=? WHERE id=?",(stamp,ident))
        audit_change(cursor,user,'국영 역할 상품 결제',f"주문 {ident} · {current['name']} · {row['price']} Nex")
    return order_row(db,ident,user)


def claim_delivery(db,ident,stamp):
    """재시작과 여러 처리기에서도 한 주문의 Discord 지급을 한 번에 하나만 진행한다."""
    token=uuid.uuid4().hex
    with transaction(db) as cursor:
        changed=cursor.execute("UPDATE state_shop_orders SET lease=?,lease_until=? WHERE id=? AND status='pending' AND lease_until<=? AND next_attempt<=?",(token,stamp+180,ident,stamp,stamp)).rowcount
    return token if changed else None


def delivery_result(db,ident,token,status,stamp,error=None):
    """자신이 처리 중인 주문만 완료·재시도·환불 대기로 전환한다."""
    if status not in ('pending','delivered','refund_pending'):
        raise ValueError('지원하지 않는 주문 처리 상태입니다.')
    with transaction(db) as cursor:
        changed=cursor.execute("UPDATE state_shop_orders SET status=?,error=?,next_attempt=?,settled_at=?,lease=NULL,lease_until=0 WHERE id=? AND status='pending' AND lease=?",
            (status,error[:500] if error else None,stamp+30 if status=='pending' else stamp,stamp if status=='delivered' else None,ident,token)).rowcount
        if changed and status=='delivered':
            row=order_row(db,ident)
            audit_change(cursor,row['user_id'],'국영 역할 지급 완료',f'주문 {ident} · 역할 {row["role_id"]}')
    return bool(changed)


def refund_order(db,ident,stamp):
    """지급 불가가 확인된 주문만 국고에서 전액 환불하며 반복 실행은 무시한다."""
    with transaction(db) as cursor:
        row=order_row(db,ident)
        if row['status']!='refund_pending':
            return row
        move_money(cursor,'treasury',f'user:{row["user_id"]}',row['price'],'state_role_refund',f'state-role:{ident}:refund',stamp,'국영 역할 상품 지급 불가 환불')
        cursor.execute("UPDATE state_shop_orders SET status='refunded',settled_at=?,lease=NULL,lease_until=0 WHERE id=?",(stamp,ident))
        audit_change(cursor,row['user_id'],'국영 역할 상품 환불',f'주문 {ident} · {row["price"]} Nex')
    return order_row(db,ident)
