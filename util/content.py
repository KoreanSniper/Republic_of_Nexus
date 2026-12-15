"""인벤토리·업적·지역 퀘스트를 기존 경제와 원자적으로 연결한다."""

from datetime import datetime,timedelta
import hashlib
import json
import logging
from pathlib import Path
import random
import time
import uuid
from util.config_values import read_config
from zoneinfo import ZoneInfo

from util.economy import active_account,move_money
from util.moderation import transaction
from util.content_events import emit,backfill_batch

ROOT=Path(__file__).resolve().parents[1]
TYPES={'title':'칭호','badge':'배지','item':'일반 아이템','quest':'퀘스트 아이템','background':'프로필 배경','border':'프로필 테두리'}
ACTIONS={'travel','harvest','work','shop','stock.buy','attendance','vote','revolution','collection','delivery','level','citizenship','quest','economy.in','economy.out'}


def configuration():
    """아이템·목표·주간 목록 정책을 공개 설정에서 읽는다."""
    value=read_config(ROOT/'config/content.json')
    for group in ('items','achievements','quests'):
        ids=[item['id'] for item in value[group]]
        if len(ids)!=len(set(ids)) or any(not isinstance(item,str) or not 1<=len(item)<=80 for item in ids):raise ValueError('수집 콘텐츠 설정의 식별자를 확인하세요.')
    for item in value['items']:
        if item['type'] not in TYPES or item['rarity'] not in value['rarities']:raise ValueError('아이템 유형과 희귀도를 확인하세요.')
        if item['type']=='quest' and item.get('tradable'):raise ValueError('퀘스트 전용 아이템은 거래할 수 없습니다.')
    if type(value['event_batch']) is not int or not 1<=value['event_batch']<=1000:raise ValueError('활동 처리 한도를 확인하세요.')
    if not 1<=value['quest_deadline_days']<=90:raise ValueError('퀘스트 완료 기간을 확인하세요.')
    count=value['weekly_count_per_region']
    if count is not None and (type(count) is not int or not 1<=count<=25):raise ValueError('주간 퀘스트 개수를 확인하세요.')
    products=value.get('virtual_shop_products',[])
    if not isinstance(products,list):raise ValueError('가상 상품 목록은 배열이어야 합니다.')
    seen=set();definitions={item['id']:item for item in value['items']}
    for product in products:
        if not isinstance(product,dict):raise ValueError('가상 상품 설정을 확인하세요.')
        ident=product.get('id');item=definitions.get(product.get('item_id'))
        if not isinstance(ident,str) or not 1<=len(ident)<=80 or ident in seen:raise ValueError('가상 상품 ID가 없거나 중복되었습니다.')
        seen.add(ident)
        if not item or item['type']=='quest':raise ValueError('가상 상품에는 등록된 일반 수집품을 연결하세요.')
        if type(product.get('price')) is not int or not 1<=product['price']<=10**12:raise ValueError('가상 상품 가격은 양의 정수 Nex여야 합니다.')
        regions=product.get('regions',list(range(1,11)))
        if not isinstance(regions,list) or not regions or any(type(region) is not int or not 1<=region<=10 for region in regions):raise ValueError('가상 상품 판매 지역은 1~10 목록으로 입력하세요.')
        start,end=product.get('starts_at',0),product.get('ends_at',2**63-1)
        if type(start) is not int or type(end) is not int or not 0<=start<end<2**63:raise ValueError('가상 상품 판매 기간을 확인하세요.')
    return value


def week_start(stamp):
    """KST 월요일 자정을 UTC 타임스탬프로 반환한다."""
    day=datetime.fromtimestamp(stamp,ZoneInfo('Asia/Seoul')).replace(hour=0,minute=0,second=0,microsecond=0)
    return int((day-timedelta(days=day.weekday())).timestamp())


class ContentService:
    """자료 복제 없이 소유권과 콘텐츠 진행·지급 고유 기록을 관리한다."""

    def __init__(self,db):
        """기존 SQLite 연결을 받아 읽기·변경 경로를 분리한다."""
        self.db=db;self.config=configuration()

    def sync_definitions(self):
        """설정에서 사라진 정의도 소유권을 삭제하지 않고 보관 상태로 남긴다."""
        self.config=configuration()
        with transaction(self.db) as cursor:
            for table,items in [('content_items',self.config['items']),('achievement_definitions',self.config['achievements'])]:
                if table=='content_items':
                    cursor.execute("UPDATE content_items SET active=0 WHERE COALESCE(json_extract(definition,'$.origin'),'')<>'event_reward'")
                else:cursor.execute(f'UPDATE {table} SET active=0')
                for item in items:cursor.execute(f'''INSERT INTO {table}(id,definition,active) VALUES (?,?,1)
                    ON CONFLICT(id) DO UPDATE SET definition=excluded.definition,active=1''',(item['id'],json.dumps(item,ensure_ascii=False)))
            # 이미 완료가 확정된 옛 배송 기록의 표시 수치만 보정하며 보상은 다시 실행하지 않는다.
            cursor.execute('''UPDATE citizen_quests SET progress=(SELECT CAST(json_extract(q.definition,'$.target') AS INTEGER)
                FROM regional_quests q WHERE q.id=citizen_quests.quest_id)
                WHERE status='DONE' AND progress<COALESCE((SELECT CAST(json_extract(q.definition,'$.target') AS INTEGER)
                FROM regional_quests q WHERE q.id=citizen_quests.quest_id),progress)''')

    def item(self,cursor,ident):
        """일반 보유품까지 보존된 정의를 조회한다."""
        row=cursor.execute('SELECT definition FROM content_items WHERE id=?',(ident,)).fetchone()
        if not row:raise ValueError('해당 아이템을 찾을 수 없습니다.')
        return json.loads(row[0])

    def change(self,cursor,user,ident,delta,key,source,stamp,actor=None,quest=False):
        """지급·회수·수량 변경과 감사 기록을 하나의 거래에 남긴다."""
        if type(delta) is not int or delta==0:raise ValueError('아이템 수량을 확인해주세요.')
        previous=cursor.execute('SELECT * FROM item_changes WHERE request_key=?',(key,)).fetchone()
        if previous:
            if previous['user_id']!=user or previous['item_id']!=ident or previous['requested_delta']!=delta:raise ValueError('이미 처리된 요청입니다.')
            return previous['balance']
        item=self.item(cursor,ident)
        if not item.get('stackable') and delta>1:raise ValueError('영구 수집품은 한 개씩만 지급할 수 있습니다.')
        if item['type']=='quest' and not quest:raise ValueError('진행 중인 퀘스트 전용 물품입니다.')
        row=cursor.execute('SELECT quantity FROM citizen_items WHERE user_id=? AND item_id=?',(user,ident)).fetchone()
        old=row[0] if row else 0;quantity=old+delta
        if quantity<0 or quantity>2147483647:raise ValueError('보유 수량이 부족하거나 수량 한도를 초과합니다.')
        if delta>0 and not item.get('stackable',False):quantity=1
        cursor.execute('''INSERT INTO citizen_items VALUES (?,?,?,?,?) ON CONFLICT(user_id,item_id)
            DO UPDATE SET quantity=excluded.quantity,acquired_at=CASE WHEN citizen_items.quantity=0 THEN excluded.acquired_at ELSE citizen_items.acquired_at END,
            source=CASE WHEN citizen_items.quantity=0 THEN excluded.source ELSE citizen_items.source END''',
            (user,ident,quantity,stamp,source))
        cursor.execute('INSERT INTO item_changes(request_key,user_id,item_id,delta,requested_delta,balance,source,actor_id,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
            (key,user,ident,quantity-old,delta,quantity,source,actor,stamp))
        if quantity>old:emit(cursor,'item:'+key,user,'collection',stamp,dict(item=ident,amount=quantity-old))
        return quantity

    def transfer(self,user,target,ident,quantity,key,actor=None):
        """향후 상점·거래가 사용할 명시적 거래 가능 물품의 소유권 이전 경로다."""
        with transaction(self.db) as cursor:
            if user==target:raise ValueError('같은 계정으로 이전할 수 없습니다.')
            active_account(cursor,user);active_account(cursor,target);item=self.item(cursor,ident)
            if not item.get('tradable') or item['type']=='quest':raise ValueError('거래할 수 없는 아이템입니다.')
            if type(quantity) is not int or quantity<1:raise ValueError('수량은 1개 이상이어야 합니다.')
            owned=cursor.execute('SELECT quantity FROM citizen_items WHERE user_id=? AND item_id=?',(target,ident)).fetchone()
            if not item.get('stackable') and owned and owned[0]:raise ValueError('상대가 이미 보유한 아이템입니다.')
            stamp=int(time.time());self.change(cursor,user,ident,-quantity,key+':out','아이템 이전',stamp,actor)
            self.change(cursor,target,ident,quantity,key+':in','아이템 이전',stamp,actor)

    def purchase_virtual(self,user,product_id,region,quoted_price,key,stamp,quoted_product=None):
        """국영 상점의 최신 상품 확인과 결제·지급을 기존 역할 판매와 분리한다."""
        config=configuration();product=next((item for item in config['virtual_shop_products'] if item['id']==product_id),None)
        if not product or region not in product.get('regions',list(range(1,11))):raise ValueError('현재 이 지역에서 판매하지 않는 상품입니다.')
        if quoted_product is not None and product!=quoted_product:raise ValueError('상품 정보가 변경되었습니다. 목록에서 다시 선택해주세요.')
        if product.get('starts_at',0)>stamp or product.get('ends_at',2**63-1)<=stamp:raise ValueError('판매 기간이 아닙니다.')
        price=product['price']
        if type(price) is not int or not 1<=price<=10**12 or price!=quoted_price:raise ValueError('가격이 변경되었습니다. 상품을 다시 확인해주세요.')
        signature=dict(product=product_id,item=product['item_id'],price=price,region=region)
        with transaction(self.db) as cursor:
            previous=cursor.execute('SELECT * FROM content_rewards WHERE request_key=?',(key,)).fetchone()
            if previous:
                if previous['user_id']!=user or json.loads(previous['reward'])!=signature:raise ValueError('이미 사용된 구매 요청입니다.')
                return
            account=active_account(cursor,user)
            if account['department']!=region or cursor.execute('SELECT 1 FROM travel WHERE user_id=?',(user,)).fetchone():raise ValueError('해당 지역에 도착한 뒤 구매해주세요.')
            item=self.item(cursor,product['item_id'])
            if item['type']=='quest':raise ValueError('퀘스트 전용 물품은 판매하지 않습니다.')
            owned=cursor.execute('SELECT quantity FROM citizen_items WHERE user_id=? AND item_id=?',(user,item['id'])).fetchone()
            if not item.get('stackable') and owned and owned[0]:raise ValueError('이미 보유한 영구 수집품입니다.')
            move_money(cursor,f'user:{user}','sink',price,'state_item_purchase',key,stamp,item['name'])
            self.change(cursor,user,item['id'],1,key+':item','국영 상점',stamp)
            cursor.execute('INSERT INTO content_rewards VALUES (?,?,?,?)',(key,user,json.dumps(signature,ensure_ascii=False),stamp))
            emit(cursor,'virtual-shop:'+key,user,'shop',stamp,dict(region=region,item=item['id']))

    def inventory(self,user,kind=None,search=''):
        """현재 소유권을 정의와 연결해 희귀도·이름 순으로 조회한다."""
        result=[]
        for row in self.db.execute('''SELECT h.*,d.definition FROM citizen_items h JOIN content_items d ON d.id=h.item_id
            WHERE user_id=? AND quantity>0''',(user,)):
            item=json.loads(row['definition'])
            if (kind and item['type']!=kind) or search.casefold() not in item['name'].casefold():continue
            result.append(dict(item,quantity=row['quantity'],acquired_at=row['acquired_at'],source=row['source']))
        result.sort(key=self.inventory_order);return result

    def inventory_order(self,item):
        """설정의 희귀도 순서를 사용해 높은 등급부터 정렬한다."""
        return (-(self.config['rarities'].index(item['rarity']) if item['rarity'] in self.config['rarities'] else 0),item['name'])

    def profile_items(self,member,db):
        """프로필 제공자에 가상 소유권만 읽기 전용으로 제공한다."""
        return [dict(id=item['id'],name=item['name'],color=item.get('color','#C6A8FF'),image=item.get('image'),category=TYPES[item['type']],title_eligible=item['type'] in ('title','badge'))
            for item in self.inventory(member.id) if item['type'] in ('title','badge','background','border')]

    def reward(self,cursor,user,value,key,stamp):
        """보상 고유키·경제 원장·아이템 지급을 같은 거래 안에서 처리한다."""
        if cursor.execute('SELECT 1 FROM content_rewards WHERE request_key=?',(key,)).fetchone():return
        nex=value.get('nex',0)
        if type(nex) is not int or not 0<=nex<=1000000000:raise ValueError('콘텐츠 보상 설정을 확인하세요.')
        if nex:move_money(cursor,'mint',f'user:{user}',nex,'reward',key,stamp,'활동 목표 보상')
        for ident,amount in value.get('items',{}).items():
            if type(amount) is not int or amount<1:raise ValueError('아이템 보상 수량을 확인하세요.')
            self.change(cursor,user,ident,amount,key+':'+ident,'활동 목표 보상',stamp)
        cursor.execute('INSERT INTO content_rewards VALUES (?,?,?,?)',(key,user,json.dumps(value,ensure_ascii=False),stamp))

    def metric(self,cursor,user,key):
        """요청 시민의 이미 집계된 목표 수치만 반환한다."""
        if key=='balance':
            row=cursor.execute('SELECT balance FROM citizens WHERE user_id=?',(user,)).fetchone();return row[0] if row else 0
        if key=='collection':return cursor.execute("SELECT count(*) FROM citizen_items h JOIN content_items d ON d.id=h.item_id WHERE user_id=? AND quantity>0 AND json_extract(d.definition,'$.type')<>'quest'",(user,)).fetchone()[0]
        row=cursor.execute('SELECT value FROM activity_metrics WHERE user_id=? AND metric=?',(user,key)).fetchone()
        return row[0] if row else 0

    def unlock(self,cursor,user,stamp):
        """정확한 진행도에 따라 한 번만 업적을 해금하며 개인 알림을 기록한다."""
        citizen=cursor.execute('SELECT is_active FROM citizens WHERE user_id=?',(user,)).fetchone()
        if not citizen or not citizen[0]:return
        for definition in self.config['achievements']:
            target=definition['target']
            if target is None:continue
            if type(target) is not int or target<1:raise ValueError('업적 목표를 확인하세요.')
            ident=definition['id'];progress=min(target,self.metric(cursor,user,definition['metric']))
            cursor.execute('INSERT OR IGNORE INTO citizen_achievements(user_id,achievement_id) VALUES (?,?)',(user,ident))
            row=cursor.execute('SELECT * FROM citizen_achievements WHERE user_id=? AND achievement_id=?',(user,ident)).fetchone()
            if row['unlocked_at']:continue
            cursor.execute('UPDATE citizen_achievements SET progress=? WHERE user_id=? AND achievement_id=?',(progress,user,ident))
            if progress<target:continue
            if any(self.metric(cursor,user,key)<minimum for key,minimum in definition.get('conditions',{}).items()):continue
            if any(not cursor.execute('SELECT 1 FROM citizen_achievements WHERE user_id=? AND achievement_id=? AND unlocked_at IS NOT NULL',(user,required)).fetchone() for required in definition.get('requires',[])):continue
            key=f'achievement:{user}:{ident}';self.reward(cursor,user,definition.get('reward',{}),key,stamp)
            cursor.execute('UPDATE citizen_achievements SET unlocked_at=?,reward_json=? WHERE user_id=? AND achievement_id=?',
                (stamp,json.dumps(definition.get('reward',{}),ensure_ascii=False),user,ident))
            cursor.execute('INSERT OR IGNORE INTO content_notices VALUES (?,?,?,?,0,?)',(key,user,'업적 해금 · '+definition['name'],definition['description'],stamp))

    def process_events(self,user=None):
        """전체 시민 반복 검사 없이 확정 활동 대기열만 제한된 묶음으로 처리한다."""
        with transaction(self.db) as cursor:
            backfill_batch(cursor,self.config['event_batch'])
            query='SELECT rowid AS ordinal,* FROM content_events WHERE processed=0'
            parameters=[]
            if user is not None:query+=' AND user_id=?';parameters.append(user)
            parameters.append(self.config['event_batch'])
            for event in cursor.execute(query+' ORDER BY occurred_at,event_key LIMIT ?',parameters).fetchall():
                user=event['user_id'];details=json.loads(event['details']);action=event['action'];stamp=event['occurred_at']
                if action=='level':
                    metric='level.'+details['job'];amount=details['level'];mode='MAX(value,excluded.value)'
                else:metric=action;amount=details.get('amount',1) if action=='harvest' else 1;mode='value+excluded.value'
                cursor.execute(f'''INSERT INTO activity_metrics VALUES (?,?,?) ON CONFLICT(user_id,metric) DO UPDATE SET value={mode}''',(user,metric,amount))
                if action=='travel' and details.get('region'):
                    cursor.execute('INSERT OR IGNORE INTO activity_visits VALUES (?,?,?)',(user,details['region'],stamp))
                    if details.get('origin'):cursor.execute('INSERT OR IGNORE INTO activity_visits VALUES (?,?,?)',(user,details['origin'],details.get('origin_at',stamp)))
                    regions=cursor.execute('SELECT count(*) FROM activity_visits WHERE user_id=?',(user,)).fetchone()[0]
                    cursor.execute('INSERT INTO activity_metrics VALUES (?,\'regions\',?) ON CONFLICT(user_id,metric) DO UPDATE SET value=excluded.value',(user,regions))
                for run in cursor.execute("SELECT r.*,q.definition,q.deadline FROM citizen_quests r JOIN regional_quests q ON q.id=r.quest_id WHERE user_id=? AND status='ACTIVE' AND accepted_at<=?",(user,stamp)).fetchall():
                    from util.tutorial import pinned_quest
                    if run['deadline']<stamp and not pinned_quest(cursor,user,run['id']):continue
                    definition=json.loads(run['definition'])
                    if definition['kind']=='delivery' or (definition['kind']!=action and not (definition['kind']=='tour' and action=='travel')):continue
                    if action=='travel' and definition.get('destination') and details.get('region')!=definition['destination']:continue
                    if definition['kind']=='tour' and details.get('region') not in definition['destinations']:continue
                    if any(details.get(key)!=value for key,value in definition.get('match',{}).items()):continue
                    if event['historical'] or event['ordinal']<=run['accepted_event']:continue
                    tour_region=details.get('region') if definition['kind']=='tour' else None
                    changed=cursor.execute('INSERT OR IGNORE INTO quest_event_progress VALUES (?,?,?)',(run['id'],event['event_key'],tour_region)).rowcount
                    if changed:
                        expression='MAX(progress,?)' if action=='level' else 'progress+?'
                        cursor.execute(f'UPDATE citizen_quests SET progress=MIN(?,{expression}) WHERE id=?',(definition['target'],amount,run['id']))
                self.unlock(cursor,user,int(time.time()))
                cursor.execute('UPDATE content_events SET processed=1 WHERE event_key=?',(event['event_key'],))

    def valid_template(self,template,regions,roles):
        """현재 존재하는 지역·상품·작물·업무만 주간 목록에 포함한다."""
        if template['region'] not in regions or template.get('destination',template['region']) not in regions:return False
        if template['kind'] not in ACTIONS|{'delivery','tour'} or type(template.get('target')) is not int or template['target']<1:return False
        if template['kind']=='tour' and (not template.get('destinations') or any(region not in regions for region in template['destinations']) or len(set(template['destinations']))!=template['target']):return False
        if template['kind']=='delivery' and not template.get('parcel'):return False
        match=template.get('match',{})
        if 'role' in match and match['role'] not in roles:return False
        if 'species' in match or 'job' in match or template['kind'] in ('harvest','level'):return False
        if 'symbol' in match:
            if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='market_symbols'").fetchone():return False
            if not self.db.execute('SELECT 1 FROM market_symbols WHERE symbol=?',(match['symbol'],)).fetchone():return False
        if 'item' in match and not self.db.execute('SELECT 1 FROM content_items WHERE id=? AND active=1',(match['item'],)).fetchone():return False
        if 'role' in match or template['kind']=='shop':
            from util.state_shops import products
            catalog=read_config(ROOT/'config/state_shops.json')
            available=[]
            for category in ('fixed','limited'):available.extend(products(catalog,template['region'],category,int(time.time())))
            sale_roles={int(item['role_id']) for item in available if str(item.get('role_id') or '').isdigit() and item.get('price')} & roles
            if not sale_roles or ('role' in match and match['role'] not in sale_roles):return False
        for ident in [*template.get('reward',{}).get('items',{}),*([template['parcel']] if template.get('parcel') else [])]:
            if not self.db.execute('SELECT 1 FROM content_items WHERE id=? AND active=1',(ident,)).fetchone():return False
        return True

    def generate_week(self,regions,roles,stamp):
        """월요일 기준 주차·추첨 결과를 한 번만 고정하고 현재 주차만 복구한다."""
        if not regions:return
        week=week_start(stamp)
        with transaction(self.db) as cursor:
            seed=hashlib.sha256(f'nexus-quests:{week}'.encode()).hexdigest()
            cursor.execute('INSERT OR IGNORE INTO quest_weeks VALUES (?,?,?)',(week,stamp,seed))
            for region in range(1,11):
                existing={row[0] for row in cursor.execute('SELECT template_id FROM regional_quests WHERE week=? AND region=?',(week,region))}
                active_count=cursor.execute("SELECT count(*) FROM regional_quests WHERE week=? AND region=? AND accept_until>? AND deadline>? AND json_extract(definition,'$.tutorial_user') IS NULL",(week,region,stamp,stamp)).fetchone()[0]
                count=self.config['weekly_count_per_region']
                if count is not None and active_count>=count:continue
                templates=[]
                for item in self.config['quests']:
                    if item['region']!=region:continue
                    if item['id'] in existing:continue
                    if self.valid_template(item,regions,roles):templates.append(item)
                    else:logging.getLogger(__name__).warning('주간 퀘스트 제외 · %s · 사용 가능한 지역·상품·재료 설정 확인 필요',item['id'])
                rng=random.Random(seed+str(region));rng.shuffle(templates);count=self.config['weekly_count_per_region']
                if count is not None:templates=templates[:max(0,count-active_count)]
                for item in templates:
                    deadline=week+int(item.get('deadline_days',self.config['quest_deadline_days']))*86400
                    ident=f'{week}:{region}:{item["id"]}'
                    cursor.execute('INSERT INTO regional_quests VALUES (?,?,?,?,?,?,?,?)',(ident,week,region,item['id'],json.dumps(item,ensure_ascii=False),week,week+7*86400,deadline))

    def accept(self,user,ident,stamp):
        """실제 지역·이동·선행 조건을 검사한 뒤 한 주차 퀘스트와 전용 물품을 한 번만 등록한다."""
        with transaction(self.db) as cursor:
            account=active_account(cursor,user);quest=cursor.execute('SELECT * FROM regional_quests WHERE id=?',(ident,)).fetchone()
            from util.tutorial import TutorialService,require_quest_action
            require_quest_action(cursor,user,accepting=True)
            if not quest or not quest['opens_at']<=stamp<min(quest['accept_until'],quest['deadline']):raise ValueError('지금 수락할 수 없는 퀘스트입니다.')
            if json.loads(quest['definition']).get('tutorial_user',user)!=user:raise ValueError('본인 실습 의뢰만 수락할 수 있습니다.')
            if account['department']!=quest['region'] or cursor.execute('SELECT 1 FROM travel WHERE user_id=?',(user,)).fetchone():raise ValueError('해당 지역에 도착한 뒤 수락해주세요.')
            definition=json.loads(quest['definition'])
            if definition['kind']=='shop':
                from util.state_shops import products
                catalog=read_config(ROOT/'config/state_shops.json');sale=[]
                for category in ('fixed','limited'):sale.extend(products(catalog,quest['region'],category,stamp))
                purchased={row[0] for row in cursor.execute("SELECT role_id FROM state_shop_orders WHERE user_id=? AND status IN ('pending','delivered','refund_pending')",(user,))}
                if not any(str(item.get('role_id') or '').isdigit() and item.get('price') and int(item['role_id']) not in purchased for item in sale):raise ValueError('현재 새로 구매할 수 있는 상품이 없어 이 의뢰를 수락할 수 없습니다.')
            for key,value in definition.get('conditions',{}).items():
                if self.metric(cursor,user,key)<value:raise ValueError('아직 수락 조건을 충족하지 못했습니다.')
            if cursor.execute('SELECT 1 FROM citizen_quests WHERE user_id=? AND quest_id=?',(user,ident)).fetchone():raise ValueError('이미 수락한 주차의 퀘스트입니다.')
            run=uuid.uuid4().hex;watermark=cursor.execute('SELECT COALESCE(max(rowid),0) FROM content_events').fetchone()[0]
            TutorialService(self.db).select_quest(cursor,user,quest,run,stamp)
            cursor.execute("INSERT INTO citizen_quests(id,user_id,quest_id,status,progress,accepted_at,accepted_event) VALUES (?,?,?,'ACTIVE',0,?,?)",(run,user,ident,stamp,watermark))
            if definition.get('parcel'):
                item=self.item(cursor,definition['parcel'])
                if item['type']!='quest':raise ValueError('배송 전용 물품 설정을 확인해주세요.')
                self.change(cursor,user,item['id'],1,'parcel:'+run,'퀘스트 수락',stamp,quest=True)
                cursor.execute('INSERT INTO quest_parcels VALUES (?,?,1)',(run,item['id']))
            return run

    def close_quest(self,user,run_id,operation,stamp):
        """완료·배송 전달·포기·만료를 전용 물품 회수 및 보상과 원자적으로 처리한다."""
        with transaction(self.db) as cursor:
            run=cursor.execute('SELECT r.*,q.definition,q.deadline FROM citizen_quests r JOIN regional_quests q ON q.id=r.quest_id WHERE r.id=? AND user_id=?',(run_id,user)).fetchone()
            if not run or run['status']!='ACTIVE':raise ValueError('진행 중인 본인 퀘스트만 처리할 수 있습니다.')
            definition=json.loads(run['definition']);expired=stamp>=run['deadline']
            from util.tutorial import pinned_quest,require_quest_action
            if pinned_quest(cursor,user,run_id):
                if operation=='expire':return 'ACTIVE'
                require_quest_action(cursor,user,run_id)
                if operation!='complete':raise ValueError('튜토리얼에서 선택한 의뢰를 먼저 완료해주세요.')
                expired=False
            elif operation!='expire':require_quest_action(cursor,user,run_id)
            if operation=='expire' and not expired:raise ValueError('아직 완료 기한이 남아 있습니다.')
            status='EXPIRED' if expired else ('ABANDONED' if operation=='abandon' else 'DONE')
            account=active_account(cursor,user) if status=='DONE' else None
            parcel=cursor.execute('SELECT * FROM quest_parcels WHERE quest_run=?',(run_id,)).fetchone()
            if status=='DONE':
                if definition['kind']=='delivery':
                    if account['department']!=definition['destination'] or cursor.execute('SELECT 1 FROM travel WHERE user_id=?',(user,)).fetchone():raise ValueError('목적지에 도착한 뒤 편지를 전달해주세요.')
                    if not parcel:raise ValueError('이 퀘스트의 배송 물품이 없습니다.')
                elif run['progress']<definition['target']:raise ValueError('목표 활동을 먼저 완료해주세요.')
            if parcel:
                self.change(cursor,user,parcel['item_id'],-parcel['quantity'],'parcel-close:'+run_id,'퀘스트 종료',stamp,quest=True)
                cursor.execute('DELETE FROM quest_parcels WHERE quest_run=?',(run_id,))
            if status=='DONE':
                self.reward(cursor,user,definition.get('reward',{}),'quest:'+run_id,stamp)
                from util.xp import award_activity
                award_activity(cursor,user,'quest','xp:quest:'+run_id,stamp)
                emit(cursor,'quest:'+run_id,user,'delivery' if definition['kind']=='delivery' else 'quest',stamp,dict(quest=definition['id']))
            progress=definition['target'] if status=='DONE' else run['progress']
            cursor.execute('UPDATE citizen_quests SET status=?,finished_at=?,progress=? WHERE id=?',(status,stamp,progress,run_id))
            return status
