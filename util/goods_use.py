"""가상 상품의 자발적 소비를 처리한다."""

from util.moderation import transaction, audit_change
from util.economy import active_account, validate_amount, prior_request, save_request, move_money, transfer_tax, policy as economy_policy, MAX_BALANCE
from util.db_utils import insert_data
from util.shops import change_citizen_goods
from util.shop_location import current_location


def consume_goods(db, actor, product, department, quantity, key, stamp, config):
    """자발적으로 선택한 식품만 차감하며 화폐나 보너스를 지급하지 않는다."""
    rules = config.get('consumption_policy',{})
    if not rules.get('enabled'):
        raise ValueError('현재 상품 소비가 비활성화되었습니다.')
    if rules.get('currency_reward')!=0 or rules.get('missing_consumption_penalty') is not False:
        raise ValueError('승인된 자발적 소비 정책을 확인해주세요.')
    validate_amount(quantity)
    params = dict(product=product,department=department,quantity=quantity)
    with transaction(db) as cursor:
        previous = prior_request(cursor,key,'goods_consume',actor,params)
        if previous is not None:
            return previous
        user = active_account(cursor,actor)
        catalog=cursor.execute('SELECT consumable FROM goods_catalog WHERE id=?',(product,)).fetchone()
        if catalog is None or not catalog['consumable']:
            raise ValueError('선택한 상품은 소비할 수 없습니다.')
        if current_location(cursor,actor)!=department:
            raise ValueError('현재 등록 지역에 보관된 상품만 소비할 수 있습니다.')
        change_citizen_goods(cursor,actor,product,department,-quantity)
        ident = insert_data(cursor,'goods_consumption',dict(user_id=actor,product_id=product,department=department,
            quantity=quantity,created_at=stamp,request_key=key))
        audit_change(cursor,actor,'상품 소비',f'{product} {quantity}개 · 지역 {department}',actor)
        result = dict(consumption_id=ident,quantity=quantity)
        save_request(cursor,key,'goods_consume',actor,params,result,stamp)
        return result


def transfer_goods(db,actor,recipient,product,department,quantity,key,stamp,config):
    """같은 지역 시민끼리 실제 보유 상품만 한 번 전달한다."""
    if not config['shop_policy'].get('allow_product_transfer',True):
        raise ValueError('시민 간 상품 전달이 비활성화되었습니다.')
    validate_amount(quantity)
    if actor==recipient:
        raise ValueError('본인에게 상품을 전달할 수 없습니다.')
    params=dict(recipient=recipient,product=product,department=department,quantity=quantity)
    with transaction(db) as cursor:
        previous=prior_request(cursor,key,'goods_transfer',actor,params)
        if previous is not None:
            return previous
        if current_location(cursor,actor)!=department or current_location(cursor,recipient)!=department:
            raise ValueError('두 시민이 모두 같은 지역에 있어야 상품을 전달할 수 있습니다.')
        if cursor.execute('SELECT 1 FROM goods_catalog WHERE id=?',(product,)).fetchone() is None:
            raise ValueError('등록된 상품이 아닙니다.')
        change_citizen_goods(cursor,actor,product,department,-quantity)
        change_citizen_goods(cursor,recipient,product,department,quantity)
        ident=insert_data(cursor,'shop_inventory_transfers',dict(sender_id=actor,recipient_id=recipient,catalog_id=product,
            quantity=quantity,department=department,created_at=stamp,request_key=key))
        detail=f'{product} {quantity}개 · 지역 {department} · 수신 시민 {recipient}'
        audit_change(cursor,actor,'상품 전달',detail,recipient)
        cursor.execute('INSERT INTO shop_events(actor_id,event,detail,created_at) VALUES (?,?,?,?)',(actor,'상품 전달',detail,stamp))
        result=dict(transfer_id=ident,quantity=quantity)
        save_request(cursor,key,'goods_transfer',actor,params,result,stamp)
        return result

