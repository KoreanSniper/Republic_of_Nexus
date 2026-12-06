"""카탈로그 기반 상품과 유료·보유 재고의 원자적 관리를 제공한다."""

from util.shops import shop_policy,require_shop,shop_event,change_citizen_goods
from util.shop_common import text_value
from util.shop_location import current_location
from util.economy import validate_amount,prior_request,save_request,move_money
from util.db_utils import insert_data
from util.moderation import transaction


def catalog_item(cursor,ident,active=True):
    """선택 메뉴의 카탈로그 항목과 현재 입고 가능 여부를 확인한다."""
    row=cursor.execute('SELECT * FROM goods_catalog WHERE id=?',(ident,)).fetchone()
    if row is None or (active and not row['is_active']):
        raise ValueError('선택한 카탈로그 상품을 현재 사용할 수 없습니다.')
    return dict(row)


def product_item(cursor,shop_id,ident):
    """상점에 속한 삭제되지 않은 상품만 현재 정보로 반환한다."""
    row=cursor.execute('SELECT * FROM products WHERE id=? AND shop_id=? AND deleted_at IS NULL',(ident,shop_id)).fetchone()
    if row is None:
        raise ValueError('상품이 삭제되었거나 다른 상점의 상품입니다. 목록을 새로고침해주세요.')
    return dict(row)


def product_fields(name,description,price,emoji,rules):
    """상품 이름·설명·양의 정수 가격과 짧은 이모지를 검사한다."""
    name=text_value(name,'상품 이름',40)
    description=text_value(description,'상품 설명',200,empty=True)
    validate_amount(price)
    if not rules['minimum_price']<=price<=rules['maximum_price']:
        raise ValueError('설정된 판매 가격 범위를 확인해주세요.')
    emoji=text_value(emoji or '📦','상품 이모지',80)
    if '\n' in emoji or '@' in emoji:
        raise ValueError('상품 이모지를 올바르게 입력해주세요.')
    return dict(name=name,description=description,price=price,emoji=emoji)


def stock_change(cursor,shop,product,actor,quantity,mode,key,stamp,rules,expected_cost=None):
    """입고·회수·폐기의 상품과 실제 입고 비용을 같은 트랜잭션에서 이동한다."""
    validate_amount(quantity)
    if mode not in ('paid','inventory','withdraw','discard'):
        raise ValueError('유료 입고·보유 상품 입고·회수·폐기 중 선택해주세요.')
    incoming=mode in ('paid','inventory')
    if incoming:
        catalog_item(cursor,product['goods_id'])
    if incoming and product['quantity']+quantity>rules['maximum_stock']:
        raise ValueError('상품별 최대 재고를 초과했습니다.')
    if not incoming and product['quantity']<quantity:
        raise ValueError('회수하거나 폐기할 상점 재고가 부족합니다.')
    cost=0
    if mode=='paid':
        catalog=catalog_item(cursor,product['goods_id'])
        unit=catalog['supply_price']
        if unit is None or unit<=0:
            raise ValueError('관리자가 카탈로그 입고 단가를 먼저 설정해야 합니다.')
        if expected_cost is not None and unit!=expected_cost:
            raise ValueError('카탈로그 입고 단가가 변경되었습니다. 다시 확인해주세요.')
        cost=unit*quantity
        validate_amount(cost)
        move_money(cursor,f'user:{actor}','treasury',cost,'shop_supply',key,stamp,f'상점 입고 · {product["name"]} {quantity}개')
    elif mode=='inventory':
        if not rules.get('allow_inventory_supply',True):
            raise ValueError('보유 상품 입고가 비활성화되었습니다.')
        change_citizen_goods(cursor,actor,product['goods_id'],shop['department'],-quantity)
    elif mode=='withdraw':
        change_citizen_goods(cursor,actor,product['goods_id'],shop['department'],quantity)
    delta=quantity if incoming else -quantity
    cursor.execute('UPDATE products SET quantity=quantity+?,version=version+1 WHERE id=?',(delta,product['id']))
    insert_data(cursor,'shop_stock_movements',dict(shop_id=shop['id'],product_id=product['id'],catalog_id=product['goods_id'],
        quantity=delta,cost=cost,kind=mode,actor_id=actor,department=shop['department'],created_at=stamp,request_key=key))
    shop_event(cursor,shop,actor,'상점 재고 변경',f'{mode} · {product["name"]} {quantity}개 · 비용 {cost}',stamp)
    return cost


def register_product(db,actor,shop_id,catalog_id,name,description,price,quantity,emoji,mode,key,stamp,config,expected_cost=None):
    """카탈로그를 선택해 상품을 등록하고 초기 재고 비용·상품을 한 번만 반영한다."""
    rules=shop_policy(config)
    fields=product_fields(name,description,price,emoji,rules)
    validate_amount(quantity,allow_zero=True)
    if mode not in ('paid','inventory'):
        raise ValueError('유료 입고 또는 보유 상품 입고를 선택해주세요.')
    params=dict(shop=shop_id,catalog=catalog_id,**fields,quantity=quantity,mode=mode,unit=expected_cost)
    with transaction(db) as cursor:
        previous=prior_request(cursor,key,'shop_product_register',actor,params)
        if previous is not None:
            return previous
        shop=require_shop(cursor,shop_id,actor,owner=True)
        current_location(cursor,actor)
        if shop['business_state']=='suspended':
            raise ValueError('운영 정지된 상점은 상품을 등록할 수 없습니다.')
        catalog_item(cursor,catalog_id)
        count=cursor.execute('SELECT COUNT(*) FROM products WHERE shop_id=? AND deleted_at IS NULL',(shop_id,)).fetchone()[0]
        if count>=rules['maximum_products']:
            raise ValueError('상점의 최대 상품 종류 수를 초과했습니다.')
        ident=insert_data(cursor,'products',dict(seller_id=actor,company_id=None,department=shop['department'],shop_id=shop_id,
            goods_id=catalog_id,quantity=0,created_at=stamp,**fields))
        cost=0
        if quantity:
            cost=stock_change(cursor,shop,product_item(cursor,shop_id,ident),actor,quantity,mode,key,stamp,rules,expected_cost)
        shop_event(cursor,shop,actor,'상품 등록',f'{fields["name"]} · 판매가 {price} · 초기 재고 {quantity}',stamp)
        result=dict(product_id=ident,cost=cost)
        save_request(cursor,key,'shop_product_register',actor,params,result,stamp)
        return result


def restock_product(db,actor,shop_id,ident,quantity,mode,key,stamp,config,expected_cost=None):
    """실행 시 재고·점주·단가·잔액을 재검사해 입고나 회수·폐기한다."""
    rules=shop_policy(config)
    params=dict(shop=shop_id,product=ident,quantity=quantity,mode=mode,unit=expected_cost)
    with transaction(db) as cursor:
        previous=prior_request(cursor,key,'shop_product_stock',actor,params)
        if previous is not None:
            return previous
        shop=require_shop(cursor,shop_id,actor,owner=True)
        current_location(cursor,actor)
        if shop['business_state']=='suspended' and mode in ('paid','inventory'):
            raise ValueError('운영 정지 중에는 입고할 수 없습니다.')
        product=product_item(cursor,shop_id,ident)
        cost=stock_change(cursor,shop,product,actor,quantity,mode,key,stamp,rules,expected_cost)
        result=dict(product_id=ident,cost=cost)
        save_request(cursor,key,'shop_product_stock',actor,params,result,stamp)
        return result


def edit_product(db,actor,shop_id,ident,changes,key,stamp,config,expected_version=None):
    """상품 정보를 변경하되 같은 수정을 중복 반영하거나 다른 상품에 적용하지 않는다."""
    rules=shop_policy(config)
    if not changes or not set(changes)<=set(('name','description','price','emoji','is_active')):
        raise ValueError('허용된 상품 수정 항목을 선택해주세요.')
    params=dict(shop=shop_id,product=ident,changes=changes,version=expected_version)
    with transaction(db) as cursor:
        previous=prior_request(cursor,key,'shop_product_edit',actor,params)
        if previous is not None:
            return previous
        shop=require_shop(cursor,shop_id,actor,owner=True)
        current_location(cursor,actor)
        product=product_item(cursor,shop_id,ident)
        if expected_version is not None and product['version']!=expected_version:
            raise ValueError('상품이 변경되었습니다. 최신 화면에서 다시 수정해주세요.')
        fields=product_fields(changes.get('name',product['name']),changes.get('description',product['description'] or ''),
            changes.get('price',product['price']),changes.get('emoji',product['emoji']),rules)
        active=changes.get('is_active',product['is_active'])
        if product['admin_restricted'] and active:
            raise ValueError('관리자가 판매 제한한 상품은 판매 재개할 수 없습니다.')
        if type(active) is not int or active not in (0,1):
            raise ValueError('판매 활성화 상태가 올바르지 않습니다.')
        cursor.execute('UPDATE products SET name=?,description=?,price=?,emoji=?,is_active=?,version=version+1 WHERE id=?',
            (fields['name'],fields['description'],fields['price'],fields['emoji'],active,ident))
        shop_event(cursor,shop,actor,'상품 수정',f'{fields["name"]} · 변경 항목 {", ".join(changes)}',stamp)
        result=dict(product_id=ident)
        save_request(cursor,key,'shop_product_edit',actor,params,result,stamp)
        return result


def delete_product(db,actor,shop_id,ident,key,stamp,config):
    """남은 재고를 개인 보관함에 반환하고 상품을 논리 삭제하여 기록을 보존한다."""
    shop_policy(config)
    params=dict(shop=shop_id,product=ident)
    with transaction(db) as cursor:
        previous=prior_request(cursor,key,'shop_product_delete',actor,params)
        if previous is not None:
            return previous
        shop=require_shop(cursor,shop_id,actor,owner=True)
        current_location(cursor,actor)
        product=product_item(cursor,shop_id,ident)
        if product['quantity']:
            stock_change(cursor,shop,product,actor,product['quantity'],'withdraw',key,stamp,config['shop_policy'])
        cursor.execute('UPDATE products SET deleted_at=?,is_active=0,quantity=0,version=version+1 WHERE id=?',(stamp,ident))
        shop_event(cursor,shop,actor,'상품 삭제',f'{product["name"]} · 남은 재고 반환 · 거래/보관함 기록 유지',stamp)
        result=dict(product_id=ident)
        save_request(cursor,key,'shop_product_delete',actor,params,result,stamp)
        return result
