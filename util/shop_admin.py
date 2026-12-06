"""현재 경제 관리 권한을 검사한 호출자의 상점 관리 작업을 기록한다."""

import uuid

from util.moderation import transaction,audit_change
from util.db_utils import insert_data
from util.economy import validate_amount,prior_request,save_request
from util.shop_common import text_value,normalized_name
from util.shops import shop_row,shop_event,finish_close


def admin_shop_action(db,actor,shop_id,action,reason,key,stamp):
    """UI에서 경제 관리 권한을 재검증한 관리자의 상태 변경·강제 폐점을 적용한다."""
    reason=text_value(reason,'관리 사유',500)
    if action not in ('suspend','resume','close'):
        raise ValueError('지원하는 상점 관리 작업을 선택해주세요.')
    params=dict(shop=shop_id,action=action,reason=reason)
    with transaction(db) as cursor:
        previous=prior_request(cursor,key,'admin_shop_action',actor,params)
        if previous is not None:
            return previous
        shop=shop_row(cursor,shop_id)
        if action=='close':
            finish_close(cursor,shop,actor,stamp,reason)
        elif action=='suspend':
            if shop['business_state']!='suspended':
                cursor.execute("UPDATE shops SET prior_business_state=business_state,business_state='suspended',suspension_reason=?,updated_at=? WHERE id=?",(reason,stamp,shop_id))
            shop_event(cursor,shop,actor,'상점 운영 정지',reason,stamp,dict(reason=reason))
        else:
            if shop['business_state']!='suspended':
                raise ValueError('운영 정지된 상점만 재개할 수 있습니다.')
            state=shop['prior_business_state'] if shop['prior_business_state'] in ('open','resting') else 'resting'
            cursor.execute('UPDATE shops SET business_state=?,prior_business_state=NULL,suspension_reason=NULL,updated_at=? WHERE id=?',(state,stamp,shop_id))
            shop_event(cursor,shop,actor,'상점 운영 재개',reason,stamp,dict(reason=reason))
        result=dict(shop_id=shop_id)
        save_request(cursor,key,'admin_shop_action',actor,params,result,stamp)
        return result


def admin_product_action(db,actor,shop_id,ident,restricted,reason,key,stamp):
    """관리자의 개별 상품 판매 제한과 해제를 사유와 함께 저장한다."""
    reason=text_value(reason,'관리 사유',500)
    params=dict(shop=shop_id,product=ident,restricted=bool(restricted),reason=reason)
    with transaction(db) as cursor:
        previous=prior_request(cursor,key,'admin_product_action',actor,params)
        if previous is not None:
            return previous
        shop=shop_row(cursor,shop_id)
        product=cursor.execute('SELECT * FROM products WHERE id=? AND shop_id=? AND deleted_at IS NULL',(ident,shop_id)).fetchone()
        if product is None:
            raise ValueError('관리할 상품이 삭제되었거나 다른 상점 상품입니다.')
        if restricted:
            prior=product['prior_is_active'] if product['admin_restricted'] else product['is_active']
            cursor.execute('UPDATE products SET prior_is_active=?,admin_restricted=1,is_active=0,restriction_reason=?,version=version+1 WHERE id=?',(prior,reason,ident))
        else:
            active=(product['prior_is_active'] or 0) if product['admin_restricted'] else product['is_active']
            cursor.execute('UPDATE products SET admin_restricted=0,is_active=?,restriction_reason=NULL,prior_is_active=NULL,version=version+1 WHERE id=?',(active,ident))
        shop_event(cursor,shop,actor,'상품 판매 제한' if restricted else '상품 판매 제한 해제',reason,stamp,dict(reason=reason,product=ident))
        result=dict(product_id=ident)
        save_request(cursor,key,'admin_product_action',actor,params,result,stamp)
        return result


def admin_catalog_update(db,actor,ident,name,category,price,consumable,active,reason,key,stamp):
    """국가 카탈로그 단가·속성을 운영자만 정하도록 하고 기존 ID는 보존한다."""
    name=text_value(name,'표준 상품 이름',100)
    category=text_value(category,'상품 분류',60)
    reason=text_value(reason,'관리 사유',500)
    validate_amount(price)
    if type(consumable) is not bool or type(active) is not bool:
        raise ValueError('카탈로그 소비·입고 상태는 참 또는 거짓으로 설정해주세요.')
    params=dict(id=ident,name=name,category=category,price=price,consumable=bool(consumable),active=bool(active),reason=reason)
    with transaction(db) as cursor:
        previous=prior_request(cursor,key,'admin_catalog_update',actor,params)
        if previous is not None:
            return previous
        for row in cursor.execute('SELECT id,name FROM goods_catalog'):
            if row['id']!=ident and normalized_name(row['name'])==normalized_name(name):
                raise ValueError('이미 존재하는 표준 상품 이름입니다.')
        if ident is None:
            ident='catalog-'+uuid.uuid4().hex
            cursor.execute('INSERT INTO goods_catalog(id,name,category,supply_price,consumable,is_active,managed_in_db) VALUES (?,?,?,?,?,?,1)',
                (ident,name,category,price,int(bool(consumable)),int(bool(active))))
        else:
            if not cursor.execute('SELECT 1 FROM goods_catalog WHERE id=?',(ident,)).fetchone():
                raise ValueError('선택한 표준 상품이 없습니다.')
            cursor.execute('UPDATE goods_catalog SET name=?,category=?,supply_price=?,consumable=?,is_active=?,managed_in_db=1 WHERE id=?',
                (name,category,price,int(bool(consumable)),int(bool(active)),ident))
        detail=f'{name} · 단가 {price} · 소비 {bool(consumable)} · 입고 활성 {bool(active)} · 사유 {reason}'
        audit_change(cursor,actor,'상품 카탈로그 관리',detail)
        import json
        cursor.execute('INSERT INTO shop_events(actor_id,event,detail,created_at,payload) VALUES (?,?,?,?,?)',
            (actor,'상품 카탈로그 관리',detail,stamp,json.dumps(dict(reason=reason,catalog_id=ident),ensure_ascii=False)))
        result=dict(catalog_id=ident)
        save_request(cursor,key,'admin_catalog_update',actor,params,result,stamp)
        return result
