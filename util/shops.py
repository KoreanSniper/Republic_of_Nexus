"""상점의 상품·소유권과 실제 운영자 계좌를 원자적으로 관리한다."""

from util.shop_common import normalized_name, text_value
from util.shop_location import current_location
from util.db_utils import insert_data
from util.economy import active_account, validate_amount, MAX_BALANCE, move_money, prior_request, save_request, transfer_tax, policy as economy_policy
from util.moderation import transaction, audit_change


def shop_policy(config):
    """승인한 상점 정책과 같은 지역 소비자 구매 설정을 확인한다."""
    rules = config.get('shop_policy', {})
    if not rules.get('enabled'):
        raise ValueError('상점 시스템이 활성화되지 않았습니다.')
    for key in ('registration_fee', 'maximum_per_operator'):
        validate_amount(rules.get(key), allow_zero=key == 'registration_fee')
    for key in ('maximum_products','name_minimum','name_maximum','description_maximum','maximum_purchase_quantity',
            'maximum_stock','minimum_price','maximum_price','transfer_expiration_seconds','confirmation_timeout_seconds',
            'shops_per_page','products_per_page'):
        if key in rules:
            validate_amount(rules[key])
    if rules.get('name_maximum',30)>100 or rules.get('description_maximum',300)>1000:
        raise ValueError('상점 이름·소개·상품 수가 Discord 화면의 지원 범위를 초과했습니다.')
    if rules.get('name_minimum',2)>rules.get('name_maximum',30) or rules.get('minimum_price',1)>rules.get('maximum_price',1000000):
        raise ValueError('상점 설정의 최솟값이 최댓값보다 큽니다.')
    if any(rules.get(key,5)>25 for key in ('shops_per_page','products_per_page')):
        raise ValueError('선택 메뉴의 한 페이지 항목 수는 최대 25개입니다.')
    tax=rules.get('consumer_trade_tax_bps')
    if isinstance(tax,bool) or not isinstance(tax,int) or not 0<=tax<=10000:
        raise ValueError('거래세는 0~10000 기준점 정수로 설정해주세요.')
    if (rules.get('cash_account') != 'operator'
            or rules.get('tax_payer') != 'seller' or rules.get('additional_fee') != 0
            or rules.get('same_region_only') is not True or rules.get('close_return_stock') is not True
            or rules.get('registration_fee_refund') is not False or rules.get('transfer_requires_acceptance') is not True):
        raise ValueError('승인한 상점 정책을 설정해주세요.')
    return rules


def shop_row(cursor, shop_id, active=True):
    """불변 상점 ID와 운영 상태를 조회한다."""
    row = cursor.execute('SELECT * FROM shops WHERE id=?', (shop_id,)).fetchone()
    if row is None or (active and row['status'] != 'active'):
        raise ValueError('존재하지 않거나 폐점한 상점입니다.')
    return dict(row)


def shop_account(cursor, shop):
    """상점 잔액을 새로 만들지 않고 현재 운영자 계좌를 반환한다."""
    if shop['company_id'] is not None:
        raise ValueError('이전 상점 자료 정리가 필요합니다. 봇을 재시작해주세요.')
    active_account(cursor, shop['owner_id'])
    return f'user:{shop["owner_id"]}'


def require_shop(cursor, shop_id, actor, permission='설정', owner=False):
    """시민의 활성 계좌와 점주 본인 소유권을 다시 검사한다."""
    shop = shop_row(cursor, shop_id)
    active_account(cursor, actor)
    if shop['company_id'] is not None or shop['owner_id'] != actor:
        raise ValueError('본인 상점만 관리할 수 있습니다.')
    return shop


def shop_event(cursor, shop, actor, event, detail, stamp,payload=None):
    """개인 상점도 기존 운영 로그와 감사 기록에 중요 변경을 남긴다."""
    detail = f'상점 #{shop["id"]} · {detail}'
    audit_change(cursor,actor,event,detail,shop['id'])
    import json
    context=dict(shop_name=shop['name'],department=shop['department'],owner_id=shop['owner_id'])
    context.update(payload or {})
    notice=cursor.execute("SELECT value FROM settings WHERE key='shop.notifications'").fetchone()
    flags=json.loads(notice[0]) if notice else {}
    eligible=bool((event=='상점 신설' and flags.get('creation')) or (event in ('상점 폐점','상점 강제 폐점') and flags.get('closure')))
    cursor.execute('INSERT INTO shop_events(shop_id,actor_id,event,detail,created_at,payload,notice_eligible) VALUES (?,?,?,?,?,?,?)',
        (shop['id'],actor,event,detail[:1500],stamp,json.dumps(context,ensure_ascii=False),int(eligible)))


def capacity(cursor, owner, company, maximum):
    """시민 또는 기업별 활성 상점 한도를 따로 검사한다."""
    count = cursor.execute("SELECT COUNT(*) FROM shops WHERE status='active' AND company_id IS ? AND (? IS NOT NULL OR owner_id=?)", (company, company, owner)).fetchone()[0]
    if count >= maximum:
        raise ValueError(f'운영 주체당 상점은 최대 {maximum}개입니다.')


def change_citizen_goods(cursor, user_id, product_id, department, delta):
    """시민의 지역별 상품을 정수 범위 안에서 증감하고 음수화를 막는다."""
    validate_amount(abs(delta), allow_zero=True)
    cursor.execute('INSERT OR IGNORE INTO citizen_inventory VALUES (?,?,?,0)', (user_id, product_id, department))
    count = cursor.execute('''UPDATE citizen_inventory SET quantity=quantity+? WHERE user_id=? AND product_id=? AND department=?
        AND quantity>=? AND quantity<=?''', (delta, user_id, product_id, department, max(0, -delta), MAX_BALANCE-max(0, delta))).rowcount
    if count != 1:
        raise ValueError('같은 지역의 개인 보유 상품이 부족하거나 수량 범위를 초과했습니다.')


def change_operator_goods(cursor, shop, product_id, delta):
    """상점 설치 지역에서 운영 주체의 가용 재고만 이동한다."""
    if shop['company_id'] is not None:
        raise ValueError('이전 상점 자료 정리가 필요합니다.')
    change_citizen_goods(cursor, shop['owner_id'], product_id, shop['department'], delta)


def found_shop(db, actor, name, company, key, stamp, config, description=''):
    """신설비를 운영자 계좌에서 국고로 이전하며 상점만 생성한다."""
    rules = shop_policy(config)
    name = text_value(name, '상점명', rules.get('name_maximum',30))
    if len(name)<rules.get('name_minimum',2):
        raise ValueError('상점 이름은 두 글자 이상 입력해주세요.')
    description=text_value(description,'상점 소개',rules.get('description_maximum',300),empty=True)
    if company is not None:
        raise ValueError('기업 시스템이 삭제되어 개인 상점만 신설할 수 있습니다.')
    params = {'name': name, 'company': company,'description':description}
    with transaction(db) as cursor:
        previous = prior_request(cursor, key, 'shop_found', actor, params)
        if previous is not None:
            return previous
        user = active_account(cursor, actor)
        current_location(cursor,actor)
        capacity(cursor, actor, company, rules['maximum_per_operator'])
        if cursor.execute('SELECT 1 FROM shops WHERE name_key=?', (normalized_name(name),)).fetchone():
            raise ValueError('이미 사용된 상점명입니다.')
        account = f'user:{actor}'
        move_money(cursor, account, 'treasury', rules['registration_fee'], 'shop_registration', key, stamp, f'상점 {name} 신설')
        ident = insert_data(cursor, 'shops', {'name':name,'name_key':normalized_name(name),'owner_id':actor,
            'company_id':None,'department':user['department'],'description':description,'created_at':stamp,'updated_at':stamp,'request_key':key})
        insert_data(cursor,'shop_expenses',dict(shop_id=ident,actor_id=actor,kind='registration',amount=rules['registration_fee'],created_at=stamp,request_key=key))
        shop_event(cursor, shop_row(cursor, ident), actor, '상점 신설', f'{name} · 신설비 {rules["registration_fee"]}', stamp)
        result = {'shop_id':ident}
        save_request(cursor, key, 'shop_found', actor, params, result, stamp)
        return result


def stock_shop(db, shop_id, actor, product_id, quantity, price, key, stamp, config):
    """운영자의 같은 지역 상품을 상점 판매 재고로 한 번만 옮긴다."""
    shop_policy(config)
    validate_amount(quantity)
    validate_amount(price)
    params = dict(shop=shop_id, product=product_id, quantity=quantity, price=price)
    with transaction(db) as cursor:
        shop = require_shop(cursor, shop_id, actor, '재고')
        previous = prior_request(cursor, key, 'shop_stock', actor, params)
        if previous is not None:
            return previous
        shop_account(cursor, shop)
        goods = cursor.execute('SELECT * FROM goods_catalog WHERE id=?', (product_id,)).fetchone()
        if goods is None:
            raise ValueError('등록된 공통 상품 ID를 입력해주세요.')
        change_operator_goods(cursor, shop, product_id, -quantity)
        row = cursor.execute('SELECT * FROM products WHERE shop_id=? AND goods_id=?', (shop_id,product_id)).fetchone()
        if row:
            if row['quantity'] > MAX_BALANCE-quantity:
                raise ValueError('상점 재고 범위를 초과했습니다.')
            cursor.execute('UPDATE products SET quantity=quantity+?,price=?,is_active=1 WHERE id=?', (quantity,price,row['id']))
            ident = row['id']
        else:
            ident = insert_data(cursor, 'products', dict(seller_id=shop['owner_id'],company_id=shop['company_id'],department=shop['department'],
                name=goods['name'],price=price,quantity=quantity,created_at=stamp,shop_id=shop_id,goods_id=product_id))
        shop_event(cursor, shop, actor, '상점 재고 입고', f'{product_id} {quantity}개 · 개당 {price} Nex', stamp)
        result = {'product_id':ident}
        save_request(cursor,key,'shop_stock',actor,params,result,stamp)
        return result


def buy_shop(db, shop_id, actor, product, quantity, expected_price, key, stamp, config,
        expected_owner=None,expected_department=None,expected_version=None,expected_tax_bps=None):
    """실제 대금·판매자 세금·시민 상품·구매 기록을 동시에 반영한다."""
    rules = shop_policy(config)
    validate_amount(quantity)
    params = dict(shop=shop_id,product=product,quantity=quantity,price=expected_price)
    params.update(owner=expected_owner,department=expected_department,version=expected_version,tax_bps=expected_tax_bps)
    with transaction(db) as cursor:
        previous = prior_request(cursor,key,'shop_purchase',actor,params)
        if previous is not None:
            return previous
        buyer = active_account(cursor,actor)
        current_location(cursor,actor)
        shop = shop_row(cursor,shop_id)
        if ((expected_owner is not None and shop['owner_id']!=expected_owner)
                or (expected_department is not None and shop['department']!=expected_department)
                or (expected_tax_bps is not None and rules['consumer_trade_tax_bps']!=expected_tax_bps)):
            raise ValueError('상점 운영자·지역 또는 세금 설정이 변경되었습니다. 다시 확인해주세요.')
        if shop['business_state']!='open':
            raise ValueError('현재 영업 중인 상점이 아닙니다.')
        if quantity>rules.get('maximum_purchase_quantity',1000):
            raise ValueError('한 번에 구매 가능한 수량을 초과했습니다.')
        if buyer['department'] != shop['department']:
            raise ValueError('현재 등록 지역과 같은 지역의 상점에서 구매해주세요.')
        seller_account = shop_account(cursor,shop)
        if seller_account == f'user:{actor}':
            raise ValueError('자신이 운영하는 개인 상점에서 구매할 수 없습니다.')
        row = cursor.execute('SELECT * FROM products WHERE id=? AND shop_id=? AND is_active=1 AND deleted_at IS NULL', (product,shop_id)).fetchone()
        if row is None or not row['goods_id'] or row['price'] != expected_price or row['quantity'] < quantity or (expected_version is not None and row['version']!=expected_version):
            raise ValueError('상품 가격이나 재고가 변경되었습니다. 다시 확인해주세요.')
        total = row['price']*quantity
        validate_amount(total)
        tax = transfer_tax(total,rules['consumer_trade_tax_bps'],economy_policy(cursor)['rounding'])
        kind = 'shop_sale'
        move_money(cursor,f'user:{actor}',seller_account,total,kind,key,stamp,f'상점 #{shop_id} 상품 {product} {quantity}개',tax=tax)
        move_money(cursor,seller_account,'treasury',tax,'shop_tax',key,stamp,'상점 판매 거래세')
        change_citizen_goods(cursor,actor,row['goods_id'],shop['department'],quantity)
        cursor.execute('UPDATE products SET quantity=quantity-? WHERE id=?', (quantity,product))
        seller = shop['owner_id']
        ident = insert_data(cursor,'purchases',dict(product_id=product,buyer_id=actor,seller_id=seller,quantity=quantity,
            unit_price=row['price'],total_price=total,tax=tax,purchased_at=stamp,shop_id=shop_id,seller_company=None,request_key=key,
            product_name=row['name'],department=shop['department'],net_income=total-tax,seller_account=seller_account))
        insert_data(cursor,'tax_history',dict(user_id=seller,company_id=shop['company_id'],tax_type='거래세',
            taxable_amount=total,tax_rate=rules['consumer_trade_tax_bps']/10000,amount=tax,collected_at=stamp,request_key=key))
        shop_event(cursor,shop,actor,'상점 상품 판매',f'구매 #{ident} · {quantity}개 · 대금 {total} · 세금 {tax}',stamp,dict(purchase_id=ident))
        result = dict(purchase_id=ident,amount=total,tax=tax,quantity=quantity)
        save_request(cursor,key,'shop_purchase',actor,params,result,stamp)
        return result


def close_shop(db, shop_id, actor, stamp, config):
    """판매를 중지하고 남은 재고를 같은 지역에 반환하며 기록을 보존한다."""
    shop_policy(config)
    with transaction(db) as cursor:
        shop = shop_row(cursor,shop_id,False)
        if shop['status'] == 'closed':
            if shop['owner_id'] != actor:
                raise ValueError('소유자만 폐점할 수 있습니다.')
            return 'closed'
        require_shop(cursor,shop_id,actor,owner=True)
        return finish_close(cursor,shop,actor,stamp)


def finish_close(cursor,shop,actor,stamp,reason=None):
    """호출자가 검증한 폐점 권한으로 상품을 반환하고 기록을 보존한다."""
    for row in cursor.execute('SELECT * FROM products WHERE shop_id=? AND quantity>0',(shop['id'],)).fetchall():
        change_operator_goods(cursor,shop,row['goods_id'],row['quantity'])
    cursor.execute('UPDATE products SET quantity=0,is_active=0,version=version+1 WHERE shop_id=?',(shop['id'],))
    cursor.execute("UPDATE shops SET status='closed',closed_at=?,updated_at=? WHERE id=?",(stamp,stamp,shop['id']))
    cursor.execute("UPDATE shop_offers SET status='rejected',resolved_at=? WHERE shop_id=? AND status='pending'",(stamp,shop['id']))
    shop_event(cursor,shop,actor,'상점 강제 폐점' if reason else '상점 폐점','남은 재고 반환 · 신설비 환불 없음',stamp,dict(reason=reason) if reason else None)
    return 'closed'


def update_shop(db, shop_id, actor, name, description, stamp):
    """현재 설정 권한으로 상점명·소개만 바꾸고 ID와 재고는 유지한다."""
    name = text_value(name,'상점명',80)
    description = text_value(description,'상점 소개',800,empty=True)
    with transaction(db) as cursor:
        shop = require_shop(cursor,shop_id,actor,'설정')
        if cursor.execute('SELECT 1 FROM shops WHERE name_key=? AND id!=?',(normalized_name(name),shop_id)).fetchone():
            raise ValueError('이미 사용된 상점명입니다.')
        cursor.execute('UPDATE shops SET name=?,name_key=?,description=?,updated_at=? WHERE id=?',(name,normalized_name(name),description,stamp,shop_id))
        shop_event(cursor,shop,actor,'상점 설정 변경','이름·소개 변경',stamp)


def offer_shop(db, shop_id, actor, recipient, key, stamp, config):
    """소유권을 바꾸지 않고 지정 시민에게 상점 양도 우편을 보관한다."""
    rules=shop_policy(config)
    if not rules.get('allow_shop_transfer',True):
        raise ValueError('상점 양도가 비활성화되었습니다.')
    params = dict(shop=shop_id,recipient=recipient)
    with transaction(db) as cursor:
        previous = prior_request(cursor,key,'shop_offer',actor,params)
        if previous is not None:
            return previous
        shop = require_shop(cursor,shop_id,actor,owner=True)
        active_account(cursor,recipient)
        if recipient == actor:
            raise ValueError('본인에게 상점을 양도할 수 없습니다.')
        ident = insert_data(cursor,'shop_offers',dict(shop_id=shop_id,sender_id=actor,recipient_id=recipient,
            expected_owner=shop['owner_id'],expected_company=shop['company_id'],created_at=stamp,request_key=key,
            expires_at=stamp+rules['transfer_expiration_seconds']))
        insert_data(cursor,'mailbox_messages',dict(recipient_id=recipient,kind='shop_offer',shop_offer_id=ident,created_at=stamp))
        shop_event(cursor,shop,actor,'상점 양도 제안',f'제안 #{ident} · 수신자 {recipient}',stamp)
        result = dict(offer_id=ident)
        save_request(cursor,key,'shop_offer',actor,params,result,stamp)
        return result


def resolve_shop(db, offer_id, actor, accept, stamp, config):
    """수신자·현재 소유권·한도를 검사한 후 양도만 한 번 반영한다."""
    rules = shop_policy(config)
    with transaction(db) as cursor:
        row = cursor.execute('SELECT * FROM shop_offers WHERE id=?',(offer_id,)).fetchone()
        if row is None or row['recipient_id'] != actor:
            raise ValueError('본인의 상점 양도 우편만 처리할 수 있습니다.')
        if row['status'] != 'pending':
            return row['status']
        if row['expires_at']<=stamp:
            cursor.execute("UPDATE shop_offers SET status='expired',resolved_at=? WHERE id=?",(stamp,offer_id))
            return 'expired'
        shop = shop_row(cursor,row['shop_id'])
        if accept:
            active_account(cursor,actor)
            require_shop(cursor,shop['id'],row['sender_id'],owner=True)
            if shop['owner_id'] != row['expected_owner'] or shop['company_id'] != row['expected_company']:
                raise ValueError('제안 후 상점 운영 주체가 변경되었습니다.')
            capacity(cursor,actor,None,rules['maximum_per_operator'])
            cursor.execute('UPDATE shops SET owner_id=?,company_id=NULL,updated_at=? WHERE id=?',(actor,stamp,shop['id']))
            cursor.execute('UPDATE products SET seller_id=?,company_id=NULL WHERE shop_id=?',(actor,shop['id']))
        state = 'accepted' if accept else 'rejected'
        cursor.execute('UPDATE shop_offers SET status=?,resolved_at=? WHERE id=?',(state,stamp,offer_id))
        shop_event(cursor,shop,actor,'상점 양도 수락' if accept else '상점 양도 거절',f'제안 #{offer_id} · 재고/기록 보존',stamp)
        return state
