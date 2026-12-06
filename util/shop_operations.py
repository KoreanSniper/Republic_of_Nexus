"""영업 상태·이미지·즉시 이전과 양도 만료를 처리한다."""

from urllib.parse import urlsplit

from util.economy import move_money,prior_request,save_request
from util.db_utils import insert_data
from util.moderation import transaction
from util.shops import shop_policy,require_shop,shop_row,shop_event
from util.shop_location import current_location


def relocate_shop(db,actor,shop_id,department,key,stamp,config,expected_fee=None):
    """설정된 이전비만 국고로 보내고 상품을 유지한 채 지역을 즉시 바꾼다."""
    rules=shop_policy(config)
    params=dict(shop=shop_id,department=department,fee=expected_fee)
    with transaction(db) as cursor:
        previous=prior_request(cursor,key,'shop_relocate',actor,params)
        if previous is not None:
            return previous
        shop=require_shop(cursor,shop_id,actor,owner=True)
        current_location(cursor,actor)
        if shop['business_state'] not in ('open','resting'):
            raise ValueError('영업 종료 또는 영업 중 상태에서만 이전할 수 있습니다.')
        if department==shop['department'] or cursor.execute('SELECT 1 FROM departments WHERE id=?',(department,)).fetchone() is None:
            raise ValueError('현재 지역과 다른 이전 목적지를 선택해주세요.')
        fee=rules['relocation_fee']
        if expected_fee is not None and fee!=expected_fee:
            raise ValueError('상점 이전비가 변경되었습니다. 다시 확인해주세요.')
        cursor.execute("UPDATE shops SET business_state='moving' WHERE id=?",(shop_id,))
        move_money(cursor,f'user:{actor}','treasury',fee,'shop_relocation',key,stamp,f'상점 이전 · {shop["name"]}')
        cursor.execute('UPDATE shops SET department=?,business_state=?,updated_at=? WHERE id=?',(department,shop['business_state'],stamp,shop_id))
        cursor.execute('UPDATE products SET department=?,version=version+1 WHERE shop_id=?',(department,shop_id))
        insert_data(cursor,'shop_expenses',dict(shop_id=shop_id,actor_id=actor,kind='relocation',amount=fee,created_at=stamp,request_key=key))
        shop_event(cursor,shop,actor,'상점 이전',f'지역 {shop["department"]} → {department} · 비용 {fee}',stamp,dict(destination=department))
        result=dict(shop_id=shop_id,department=department,cost=fee)
        save_request(cursor,key,'shop_relocate',actor,params,result,stamp)
        return result


def set_business_state(db,actor,shop_id,state,key,stamp,config):
    """점주가 운영 정지를 해제하지 못하게 하고 영업 시작/종료만 바꾼다."""
    shop_policy(config)
    if state not in ('open','resting'):
        raise ValueError('영업 시작 또는 영업 종료를 선택해주세요.')
    params=dict(shop=shop_id,state=state)
    with transaction(db) as cursor:
        previous=prior_request(cursor,key,'shop_business_state',actor,params)
        if previous is not None:
            return previous
        shop=require_shop(cursor,shop_id,actor,owner=True)
        if shop['business_state'] in ('suspended','moving'):
            raise ValueError('운영 정지/이전 중에는 영업 상태를 변경할 수 없습니다.')
        cursor.execute('UPDATE shops SET business_state=?,updated_at=? WHERE id=?',(state,stamp,shop_id))
        shop_event(cursor,shop,actor,'상점 영업 상태 변경','영업 시작' if state=='open' else '영업 종료',stamp)
        result=dict(shop_id=shop_id,state=state)
        save_request(cursor,key,'shop_business_state',actor,params,result,stamp)
        return result


def set_shop_image(db,actor,shop_id,url,key,stamp):
    """원격 파일을 직접 열지 않고 안전한 HTTPS 이미지 주소만 저장한다."""
    url=url.strip()
    parsed=urlsplit(url)
    if url and (len(url)>2048 or parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password):
        raise ValueError('이미지는 인증 정보 없는 HTTPS URL을 입력해주세요. 빈 값은 이미지를 제거합니다.')
    params=dict(shop=shop_id,url=url)
    with transaction(db) as cursor:
        previous=prior_request(cursor,key,'shop_image',actor,params)
        if previous is not None:
            return previous
        shop=require_shop(cursor,shop_id,actor,owner=True)
        cursor.execute('UPDATE shops SET image_url=?,updated_at=? WHERE id=?',(url or None,stamp,shop_id))
        shop_event(cursor,shop,actor,'상점 설정 변경','이미지 주소 변경',stamp)
        result=dict(shop_id=shop_id)
        save_request(cursor,key,'shop_image',actor,params,result,stamp)
        return result


def cancel_shop_offer(db,actor,offer_id,stamp):
    """수락 전 양도를 원래 발신자 또는 현재 점주가 취소한다."""
    with transaction(db) as cursor:
        row=cursor.execute('SELECT * FROM shop_offers WHERE id=?',(offer_id,)).fetchone()
        if row is None:
            raise ValueError('양도 요청이 없습니다.')
        shop=shop_row(cursor,row['shop_id'],False)
        if actor not in (row['sender_id'],shop['owner_id']):
            raise ValueError('해당 양도를 취소할 권한이 없습니다.')
        if row['status']!='pending':
            return row['status']
        state='expired' if row['expires_at']<=stamp else 'cancelled'
        cursor.execute('UPDATE shop_offers SET status=?,cancelled_at=?,resolved_at=? WHERE id=?',(state,stamp,stamp,offer_id))
        shop_event(cursor,shop,actor,'상점 양도 취소' if state=='cancelled' else '상점 양도 만료',f'수신 시민 {row["recipient_id"]}',stamp)
        return state


def expire_shop_offers(db,stamp):
    """재시작 이후 누락된 양도 만료를 정산하며 소유권·재산은 바꾸지 않는다."""
    with transaction(db) as cursor:
        return cursor.execute("UPDATE shop_offers SET status='expired',resolved_at=? WHERE status='pending' AND expires_at<=?",(stamp,stamp)).rowcount
