"""이벤트에 입력된 보상을 기존 화폐·역할·인벤토리 지급 방식으로 해석한다."""

import json
import re
import hashlib


def resolve_reward(db,row,guild,role_service):
    """명확한 보상만 지급 계획으로 변환하고 모호하거나 없는 보상은 거부한다."""
    kind=row['reward_type'].strip().casefold();name=row['reward_name'].strip()
    if kind in ('nex','넥스','화폐'):
        if not re.fullmatch(r'[0-9]+',name):raise ValueError('Nex 보상은 숫자만 입력해주세요. 예: 1000')
        amount=int(name)
        if not 1<=amount<=10**12:raise ValueError('Nex 보상 금액 범위를 확인해주세요.')
        return dict(kind='nex',amount=amount)
    if kind in ('역할','role'):
        if not re.fullmatch(r'[0-9]+',name):raise ValueError('역할 보상은 역할 ID 숫자만 입력해주세요.')
        ident=int(name)
        role_service.sale_role(guild,ident)
        return dict(kind='role',role_id=ident)
    if kind in ('칭호','title'):
        if not name or len(name)>150:raise ValueError('칭호 이름은 1~150자로 입력해주세요.')
        titles=[(r['id'],json.loads(r['definition'])) for r in db.execute('SELECT * FROM content_items WHERE active=1')]
        matches=[(ident,item) for ident,item in titles if item.get('type')=='title' and item.get('name')==name]
        if len(matches)>1:raise ValueError('같은 이름의 칭호가 여러 개 등록되어 있습니다. 칭호 이름을 확인해주세요.')
        if matches:return dict(kind='item',item=matches[0][0])
        ident='event-title-'+hashlib.sha256(name.encode('utf-8')).hexdigest()
        definition=dict(id=ident,name=name,type='title',rarity='일반',description='이벤트 참가 보상으로 받은 칭호입니다.',
            image=None,conditions='이벤트 참가 보상',stackable=False,tradable=False,origin='event_reward')
        return dict(kind='item',item=ident,definition=definition)
    if kind in ('아이템','item'):
        items=[(r['id'],json.loads(r['definition'])) for r in db.execute('SELECT * FROM content_items WHERE active=1')]
        matches=[(ident,item) for ident,item in items if ident==name] or [(ident,item) for ident,item in items if item.get('name')==name]
        if len(matches)!=1:raise ValueError('등록된 보상 아이템·칭호의 ID 또는 정확한 이름을 입력해주세요.')
        ident,item=matches[0]
        if item.get('type')=='quest' or (kind in ('칭호','title') and item.get('type')!='title'):
            raise ValueError('해당 종류로 지급할 수 없는 보상입니다.')
        return dict(kind='item',item=ident)
    raise ValueError('보상 종류는 Nex, 역할, 아이템, 칭호 중 하나로 입력해주세요.')
