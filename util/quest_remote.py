"""지역·주차별 원격 열람권을 기존 Nex 결제와 원자적으로 관리한다."""

from util.content import configuration,week_start
from util.economy import active_account,move_money
from util.moderation import transaction

REGIONS=('Nexus','Arden','Velois','Lumière','Monterre','Serein','Valen','Norvel','Ester','Solea')


def quote(cursor,user,region,stamp):
    """현재 체류·이동·유효 열람권을 확인해 실제 추가 비용을 계산한다."""
    if type(region) is not int or region not in range(1,11):raise ValueError('열 지역 중 하나를 선택해주세요.')
    account=active_account(cursor,user);week=week_start(stamp);expires=week+7*86400
    price=configuration().get('remote_view_price',10)
    if type(price) is not int or not 0<=price<=10**12:raise ValueError('원격 열람 가격 설정을 확인해주세요.')
    local=account['department']==region and not cursor.execute('SELECT 1 FROM travel WHERE user_id=?',(user,)).fetchone()
    owned=cursor.execute('SELECT 1 FROM quest_remote_passes WHERE user_id=? AND region=? AND week=? AND expires_at>?',(user,region,week,stamp)).fetchone() is not None
    return dict(region=region,week=week,expires_at=expires,base_price=price,cost=0 if local or owned else price,
        access='local' if local else 'pass' if owned else 'purchase',balance=account['balance'])


def purchase(db,user,region,expected_week,expected_price,key,stamp):
    """결제 순간의 주차·가격·잔액을 확인하고 열람권과 차감을 동시에 확정한다."""
    with transaction(db) as cursor:
        current=quote(cursor,user,region,stamp)
        if current['week']!=expected_week:raise ValueError('주간 퀘스트가 갱신되었습니다. 원격열람 명령을 다시 실행해주세요.')
        if not cursor.execute('SELECT 1 FROM quest_weeks WHERE week=?',(current['week'],)).fetchone():raise ValueError('이번 주 퀘스트 목록을 준비 중입니다. 잠시 후 다시 이용해주세요.')
        # 다른 확인창에서 이미 결제했거나 현재 도착했다면 추가 차감하지 않는다.
        if current['access'] in ('local','pass'):return current
        if current['cost']!=expected_price:raise ValueError('열람 비용이 변경되었습니다. 원격열람 명령으로 새 가격을 확인해주세요.')
        previous=cursor.execute('SELECT * FROM quest_remote_passes WHERE request_key=?',(key,)).fetchone()
        if previous:
            if previous['user_id']!=user or previous['region']!=region or previous['week']!=expected_week:raise ValueError('이미 사용된 결제 요청입니다.')
            return quote(cursor,user,region,stamp)
        if current['cost']:
            move_money(cursor,f'user:{user}','sink',current['cost'],'quest_remote_view',key,stamp,f'{REGIONS[region-1]} 주간 퀘스트 원격 열람권')
        cursor.execute('INSERT INTO quest_remote_passes VALUES (?,?,?,?,?,?,?)',
            (user,region,current['week'],current['expires_at'],current['cost'],stamp,key))
        return quote(cursor,user,region,stamp)
