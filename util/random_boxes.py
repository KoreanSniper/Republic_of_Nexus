"""도배 제외 메시지 집계와 선착순 랜덤박스 지급을 원자적으로 관리한다."""

import json
from pathlib import Path
import random
import time
import uuid

from util.config_values import load_nex
from util.database_runtime import migrate_namespace
from util.economy import active_account,move_money
from util.moderation import transaction

ROOT=Path(__file__).resolve().parents[1]
MIGRATIONS=[(1,'랜덤박스 집계와 선착순 지급',(
    '''CREATE TABLE random_box_channels(channel_id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,
        balance INTEGER NOT NULL DEFAULT 0,updated_at INTEGER NOT NULL)''',
    '''CREATE TABLE random_box_messages(message_id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,
        ready_at INTEGER NOT NULL,valid INTEGER NOT NULL DEFAULT 1,credited INTEGER NOT NULL DEFAULT 0)''',
    'CREATE INDEX random_box_ready ON random_box_messages(credited,valid,ready_at)',
    '''CREATE TABLE random_boxes(id TEXT PRIMARY KEY,guild_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','open','claimed','cancelled')),threshold INTEGER NOT NULL,
        grade_id TEXT NOT NULL,grade_name TEXT NOT NULL,color INTEGER NOT NULL,amount INTEGER NOT NULL CHECK(amount>0),
        minimum INTEGER NOT NULL,maximum INTEGER NOT NULL,created_at INTEGER NOT NULL,message_id INTEGER,
        claimed_by INTEGER,claimed_name TEXT,claimed_at INTEGER,publish_started INTEGER,
        announcement_started INTEGER,announcement_sent INTEGER NOT NULL DEFAULT 0,
        needs_update INTEGER NOT NULL DEFAULT 0,retry_at INTEGER NOT NULL DEFAULT 0,error TEXT)''',
    'CREATE INDEX random_box_delivery ON random_boxes(status,retry_at,created_at)',
))]


def configuration():
    """메시지 기준·등급 확률과 중앙 Nex 보상 범위를 검증한다."""
    config=json.loads((ROOT/'config/random_boxes.json').read_text(encoding='utf-8-sig'))
    if type(config.get('enabled')) is not bool:raise ValueError('랜덤박스 enabled는 논리값이어야 합니다.')
    if type(config.get('messages_per_box')) is not int or not 1<=config['messages_per_box']<=100000:raise ValueError('랜덤박스 메시지 기준을 확인하세요.')
    if type(config.get('settle_delay_seconds')) is not int or not 21<=config['settle_delay_seconds']<=300:raise ValueError('도배 감지 대기 시간은 21~300초여야 합니다.')
    if not isinstance(config.get('excluded_channel_ids'),list) or any(not str(ident).isdecimal() for ident in config['excluded_channel_ids']):raise ValueError('랜덤박스 제외 채널 ID 목록을 확인하세요.')
    grades=config.get('grades');money=load_nex().get('random_boxes',{}).get('grades',{});seen=set()
    if not isinstance(grades,list) or not 1<=len(grades)<=10:raise ValueError('랜덤박스 등급은 1~10개로 설정하세요.')
    for grade in grades:
        ident=grade.get('id');bounds=money.get(ident,{})
        if not isinstance(ident,str) or not ident or ident in seen or not isinstance(grade.get('name'),str) or not 1<=len(grade['name'])<=40:raise ValueError('랜덤박스 등급 ID·이름이 잘못되었습니다.')
        if type(grade.get('weight')) is not int or not 1<=grade['weight']<=100000:raise ValueError('등급 확률 가중치는 양의 정수여야 합니다.')
        if type(grade.get('color')) is not int or not 0<=grade['color']<=0xffffff:raise ValueError('등급 색상을 확인하세요.')
        low,high=bounds.get('min'),bounds.get('max')
        if type(low) is not int or type(high) is not int or not 1<=low<=high<=10**12:raise ValueError('config/nex.json의 랜덤박스 등급별 보상을 확인하세요.')
        grade.update(min=low,max=high);seen.add(ident)
    return config


class RandomBoxService:
    """메시지 중복·도배 철회·재시작·동시 받기에도 원장을 보존한다."""

    def __init__(self,db):
        """기존 SQLite 연결을 공유하되 별도 이름의 마이그레이션을 적용한다."""
        self.db=db;migrate_namespace(db,'random_boxes',MIGRATIONS)

    def observe(self,message_id,guild,channel,stamp,delay,new=True,evidence=()):
        """새 메시지를 대기 상태로 넣고 도배 증거의 집계를 한 번만 취소한다."""
        with transaction(self.db) as cursor:
            if new:
                cursor.execute('INSERT OR IGNORE INTO random_box_channels VALUES (?,?,0,?)',(channel,guild,stamp))
                cursor.execute('INSERT OR IGNORE INTO random_box_messages(message_id,guild_id,channel_id,ready_at) VALUES (?,?,?,?)',(message_id,guild,channel,stamp+delay))
            else:cursor.execute('UPDATE random_box_messages SET ready_at=? WHERE message_id=? AND credited=0',(stamp+delay,message_id))
            affected=set()
            for ident in set(evidence):
                row=cursor.execute('SELECT * FROM random_box_messages WHERE message_id=? AND valid=1',(ident,)).fetchone()
                if row is None:continue
                cursor.execute('UPDATE random_box_messages SET valid=0 WHERE message_id=?',(ident,))
                if row['credited']:
                    cursor.execute('UPDATE random_box_channels SET balance=balance-1,updated_at=? WHERE channel_id=?',(stamp,row['channel_id']))
                    affected.add(row['channel_id'])
            for ident in affected:
                balance=cursor.execute('SELECT balance FROM random_box_channels WHERE channel_id=?',(ident,)).fetchone()[0]
                while balance<0:
                    box=cursor.execute("SELECT * FROM random_boxes WHERE channel_id=? AND status IN ('pending','open') ORDER BY created_at DESC,id DESC LIMIT 1",(ident,)).fetchone()
                    if box is None:break
                    cursor.execute("UPDATE random_boxes SET status='cancelled',needs_update=1,retry_at=0 WHERE id=?",(box['id'],))
                    balance+=box['threshold']
                cursor.execute('UPDATE random_box_channels SET balance=? WHERE channel_id=?',(balance,ident))

    def settle(self,stamp,config,rng=None):
        """감지 창을 통과한 메시지만 확정하고 100개마다 고정된 박스 한 개를 만든다."""
        if not config['enabled']:return
        rng=rng or random.SystemRandom()
        with transaction(self.db) as cursor:
            rows=cursor.execute('SELECT * FROM random_box_messages WHERE credited=0 AND valid=1 AND ready_at<=? ORDER BY ready_at,message_id LIMIT 1000',(stamp,)).fetchall()
            for row in rows:
                cursor.execute('UPDATE random_box_messages SET credited=1 WHERE message_id=?',(row['message_id'],))
                cursor.execute('UPDATE random_box_channels SET balance=balance+1,updated_at=? WHERE channel_id=?',(stamp,row['channel_id']))
            for channel in cursor.execute('SELECT * FROM random_box_channels WHERE balance>=?',(config['messages_per_box'],)).fetchall():
                balance=channel['balance'];threshold=config['messages_per_box']
                for _ in range(min(balance//threshold,20)):
                    grade=rng.choices(config['grades'],weights=[item['weight'] for item in config['grades']],k=1)[0]
                    amount=rng.randint(grade['min'],grade['max'])
                    cursor.execute('''INSERT INTO random_boxes(id,guild_id,channel_id,status,threshold,grade_id,grade_name,color,
                        amount,minimum,maximum,created_at) VALUES (?,?,?,'pending',?,?,?,?,?,?,?,?)''',
                        (uuid.uuid4().hex,channel['guild_id'],channel['channel_id'],threshold,grade['id'],grade['name'],grade['color'],amount,grade['min'],grade['max'],stamp))
                    balance-=threshold
                cursor.execute('UPDATE random_box_channels SET balance=? WHERE channel_id=?',(balance,channel['channel_id']))

    def get(self,ident):
        """박스 표시와 집행을 위해 현재 상태를 읽는다."""
        row=self.db.execute('SELECT * FROM random_boxes WHERE id=?',(ident,)).fetchone()
        if row is None:raise ValueError('랜덤박스를 찾을 수 없습니다.')
        return dict(row)

    def claim(self,ident,guild,channel,user,name,stamp):
        """첫 유효 요청의 상태 변경과 Nex 지급을 하나의 거래로 확정한다."""
        with transaction(self.db) as cursor:
            row=cursor.execute('SELECT * FROM random_boxes WHERE id=?',(ident,)).fetchone()
            if row is None or row['guild_id']!=guild or row['channel_id']!=channel:raise ValueError('해당 채널의 랜덤박스에서 이용해주세요.')
            if row['status']=='claimed':raise ValueError('이미 다른 사용자가 받은 랜덤박스입니다.')
            if row['status']!='open':raise ValueError('현재 받을 수 없는 랜덤박스입니다.')
            active_account(cursor,user)
            move_money(cursor,'mint',f'user:{user}',row['amount'],'random_box_reward',f'random-box:{ident}',stamp,f"{row['grade_name']} 랜덤박스 보상")
            cursor.execute("UPDATE random_boxes SET status='claimed',claimed_by=?,claimed_name=?,claimed_at=?,needs_update=1,retry_at=0 WHERE id=?",(user,name,stamp,ident))
        return self.get(ident)
