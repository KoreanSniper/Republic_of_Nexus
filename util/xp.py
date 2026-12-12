"""시민의 활동 XP·레벨·진행률을 직업과 분리하여 저장한다."""

import json
from math import isqrt
from pathlib import Path

from util.database_runtime import migrate_namespace

CONFIG=Path(__file__).resolve().parents[1]/'config/xp.json'
SCHEMA=[
    '''CREATE TABLE IF NOT EXISTS citizen_growth(user_id INTEGER PRIMARY KEY REFERENCES citizens(user_id),
       total_xp INTEGER NOT NULL DEFAULT 0 CHECK(total_xp>=0),updated_at INTEGER NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS citizen_xp_awards(event_key TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES citizens(user_id),
       source TEXT NOT NULL,amount INTEGER NOT NULL CHECK(amount>0),created_at INTEGER NOT NULL)''',
    'CREATE INDEX IF NOT EXISTS citizen_xp_user_time ON citizen_xp_awards(user_id,created_at)']


def configuration():
    """활동 보상과 레벨 기준을 공개 설정에서 읽고 정수 범위를 검사한다."""
    value=json.loads(CONFIG.read_text(encoding='utf-8-sig'))
    if type(value.get('enabled')) is not bool or type(value.get('level_base_xp')) is not int or not 1<=value['level_base_xp']<=10**9:
        raise ValueError('XP 활성화 여부와 레벨 기준을 확인해주세요.')
    rewards=value.get('activity_rewards')
    if not isinstance(rewards,dict) or any(type(rewards.get(k)) is not int or not 0<=rewards[k]<=10**6 for k in ('attendance','work','quest')):
        raise ValueError('활동 XP는 0~1,000,000 사이의 정수로 설정하세요.')
    return value


def migrate_xp(db):
    """시민의 기존 재산과 직업 기록을 보존하고 전역 성장 원장만 추가한다."""
    migrate_namespace(db,'citizen_xp',[(1,'시민 활동 경험치',SCHEMA)])


def level_progress(total,base=100):
    """레벨별 필요 XP가 기준값에 현재 레벨을 곱한 값이 되도록 정수 계산한다."""
    if type(total) is not int or total<0 or type(base) is not int or base<1:raise ValueError('XP와 레벨 기준은 유효한 정수여야 합니다.')
    level=(1+isqrt(1+8*(total//base)))//2
    current=total-base*level*(level-1)//2;required=base*level
    return dict(level=level,total=total,current=current,required=required,next=required-current,capped=False)


def read_growth(cursor,user,config=None):
    """조회로 계좌나 XP 기록을 생성하지 않고 현재 성장 상태를 반환한다."""
    config=configuration() if config is None else config
    exists=cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='citizen_growth'").fetchone()
    row=cursor.execute('SELECT total_xp FROM citizen_growth WHERE user_id=?',(user,)).fetchone() if exists else None
    return level_progress(row[0] if row else 0,config['level_base_xp'])


def award_activity(cursor,user,source,event_key,stamp,config=None):
    """호출자의 경제 거래 안에서 XP와 고유 활동 영수증을 한 번만 저장한다."""
    config=configuration() if config is None else config
    if not config['enabled']:return 0
    amount=config['activity_rewards'].get(source,0)
    if not amount:return 0
    for sql in SCHEMA:cursor.execute(sql)
    previous=cursor.execute('SELECT user_id,source FROM citizen_xp_awards WHERE event_key=?',(event_key,)).fetchone()
    if previous:
        if previous['user_id']!=user or previous['source']!=source:raise ValueError('다른 활동의 XP 요청 번호입니다.')
        return 0
    account=cursor.execute('SELECT is_active FROM citizens WHERE user_id=?',(user,)).fetchone()
    if not account or not account[0]:raise ValueError('활성 시민만 XP를 받을 수 있습니다.')
    cursor.execute('INSERT OR IGNORE INTO citizen_growth VALUES (?,0,?)',(user,stamp))
    changed=cursor.execute('UPDATE citizen_growth SET total_xp=total_xp+?,updated_at=? WHERE user_id=? AND total_xp<=?',(amount,stamp,user,2**63-1-amount)).rowcount
    if changed!=1:raise ValueError('저장 가능한 XP 한도를 초과했습니다.')
    cursor.execute('INSERT INTO citizen_xp_awards VALUES (?,?,?,?,?)',(event_key,user,source,amount,stamp))
    return amount


def progress_text(growth,size=12):
    """Discord Embed에서 사용할 고정 폭 XP 바와 레벨을 만든다."""
    filled=growth['current']*size//growth['required']
    bar='█'*filled+'░'*(size-filled)
    return f'**Lv. {growth["level"]}**\n`{bar}` {growth["current"]:,}/{growth["required"]:,} XP\n다음 레벨까지 {growth["next"]:,} XP'
