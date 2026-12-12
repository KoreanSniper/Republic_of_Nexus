"""기존 공개 설정만 백업하고 기능별 파일과 중앙 Nex 설정으로 이전한다."""

import json
from pathlib import Path
import shutil
import sys
from datetime import datetime,timezone

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from util.public_config import setting_group,validate_public_config


def migrate(root=ROOT):
    """운영 DB·환경 파일을 열지 않고 공개 JSON 값과 ID를 보존한다."""
    root=Path(root);path=root/'config.json'
    original=validate_public_config(json.loads(path.read_text(encoding='utf-8-sig')))
    if 'includes' in original:raise ValueError('이미 분할된 설정입니다. 기존 파일을 유지합니다.')
    names=('elections','state_shops','content','holidays','stocks','transport','transport_rates')
    documents={name:json.loads((root/'config'/f'{name}.json').read_text(encoding='utf-8-sig')) for name in names}
    if (root/'config/nex.json').exists():raise ValueError('기존 nex.json이 있어 덮어쓰지 않습니다.')
    backup=root/'backup/config-split'/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    backup.mkdir(parents=True)
    shutil.copy2(path,backup/'config.json')
    for name in names:shutil.copy2(root/'config'/f'{name}.json',backup/f'{name}.json')
    groups={name:{} for name in ('server','channels','roles','nation','tickets','paths')}
    for key,value in original.items():groups[setting_group(key)][key]=value
    money=dict(accounts=dict(daily_amount=100,initial_balance=0),
        attendance=dict(base_reward=10,holiday_base_reward=20,streak_bonus_tenths=1,repair_cost_per_day=100),
        holidays=dict(daily_allowance=200),work=dict(reward=100),
        automatic_fines=dict(spam={str(i):0 for i in range(1,6)},banned_words=dict(default=0,by_rule={})))
    fields={'price','base_price','price_per_100km','registration_fee','fee','voice_price_per_hour','remote_view_price','nex',
        'discount_percent','initial_price','floor_price','low_threshold','high_threshold','high_limit','fee_bps',
        'daily_user_turnover','daily_user_mint','daily_global_mint'}
    def extract(value,parts):
        """금액 필드만 같은 경로의 중앙 값으로 옮기고 숫자 참조를 남긴다."""
        if isinstance(value,list):return [extract(item,parts+[str(item.get('id',index)) if isinstance(item,dict) else str(index)]) for index,item in enumerate(value)]
        if not isinstance(value,dict):return value
        result={}
        for key,item in value.items():
            if key in fields and item is not None and type(item) in (int,float,str):
                target=money
                for part in parts:target=target.setdefault(part,{})
                target[key]=item;result[key]={'$nex':'.'.join(parts+[key])}
            else:result[key]=extract(item,parts+[key])
        return result
    migrated={name:extract(data,[name]) for name,data in documents.items()}
    def write(target,data):
        """이전한 공개 자료를 사람이 편집하기 쉬운 JSON으로 저장한다."""
        target.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    for name,data in groups.items():write(root/'config'/f'{name}.json',data)
    write(root/'config/nex.json',money)
    for name,data in migrated.items():write(root/'config'/f'{name}.json',data)
    write(path,dict(includes=[f'config/{name}.json' for name in groups]))
    return backup


if __name__=='__main__':
    print(migrate())
