"""후보 홍보·광고 신청·유효 채팅 집계를 기존 선거와 경제 원장에 연결한다."""

import hashlib
import json
from pathlib import Path
import random
from urllib.parse import urlsplit

from util.db_utils import add_column
from util.economy import active_account,account_balance,move_money
from util.moderation import transaction,audit_change
from util.election_runtime import news

ROOT=Path(__file__).resolve().parents[1]


def migrate_advertising(db):
    """기존 광고 테이블을 재사용하며 홍보 원문·집계·전송 대기열을 추가한다."""
    with transaction(db) as cursor:
        for name,definition in dict(ad_kind="TEXT NOT NULL DEFAULT 'campaign'",label='TEXT',
            category_id='INTEGER',created_at='INTEGER',published_at='INTEGER',hours='INTEGER',paid_at='INTEGER',refunded_at='INTEGER').items():
            add_column(cursor,'election_voice_ads',name,definition)
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_campaign_profiles(candidate_id INTEGER PRIMARY KEY,
            message TEXT NOT NULL,image TEXT,updated_at INTEGER NOT NULL,author_id INTEGER NOT NULL)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_ad_messages(message_id INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL,user_id INTEGER NOT NULL,created_at INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',checked_at INTEGER)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_ad_counters(channel_id INTEGER PRIMARY KEY,
            count INTEGER NOT NULL DEFAULT 0,last_candidate_id INTEGER)''')
        cursor.execute('CREATE TABLE IF NOT EXISTS election_ad_exclusions(message_id INTEGER PRIMARY KEY)')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_ad_drafts(request_key TEXT PRIMARY KEY,user_id INTEGER NOT NULL,
            cycle_key TEXT NOT NULL,label TEXT NOT NULL,hours INTEGER NOT NULL,price INTEGER NOT NULL,created_at INTEGER NOT NULL)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_chat_ad_outbox(id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,candidate_id INTEGER,payload TEXT NOT NULL,created_at INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',attempt_at INTEGER,next_run INTEGER NOT NULL DEFAULT 0,
            message_id INTEGER,error TEXT)''')


def campaign_open(cursor,election,stamp):
    """검토·결선·종료를 제외한 실제 공식 운동 기간만 허용한다."""
    return bool(election and not election['review_pending'] and election['status'] not in ('runoff','finalized','void','cancelled')
        and election['campaign_start']<=stamp<election['campaign_end'])


def own_ticket(cursor,user,cycle,stamp):
    """현재 운동 중인 본인 후보 조만 반환한다."""
    active_account(cursor,user)
    row=cursor.execute('''SELECT c.*,e.campaign_start,e.campaign_end,e.review_pending,e.status,e.cycle_key,
        e.revision,e.name AS election_name FROM candidates c JOIN elections e ON e.id=c.election_id
        WHERE e.cycle_key=? AND c.is_active=1 AND c.protocol_version=1 AND (c.user_id=? OR c.running_mate_id=?)''',
        (cycle,user,user)).fetchone()
    if not campaign_open(cursor,row,stamp):
        raise ValueError('본인 후보 조의 공식 선거운동 기간에만 사용할 수 있습니다.')
    return row


def image_value(value):
    """홍보 이미지는 HTTPS 또는 프로젝트 asset/AD 내부 이미지로 제한한다."""
    if not isinstance(value,str) or not value.strip():
        return None
    value=value.strip()
    if value.startswith('https://'):
        parsed=urlsplit(value)
        if not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('이미지는 올바른 HTTPS 주소를 입력하세요.')
        return value
    path=(ROOT/value).resolve()
    if not any(path.is_relative_to((ROOT/folder).resolve()) for folder in ('asset','AD')) or path.suffix.lower() not in ('.png','.jpg','.jpeg','.webp','.gif'):
        raise ValueError('로컬 이미지는 asset 또는 AD 내부 파일로 지정하세요.')
    if any(word in part.lower() for part in path.parts for word in ('secret','.env','token')):
        raise ValueError('비밀 파일 이름은 광고에 사용할 수 없습니다.')
    return str(path.relative_to(ROOT).as_posix())


def save_profile(db,user,cycle,message,image,stamp):
    """홍보 설정을 후보 조 단위로 저장하며 별도의 화폐는 발행하지 않는다."""
    message=message.strip()
    if not 1<=len(message)<=1000:
        raise ValueError('홍보 문구는 1~1,000자로 입력하세요.')
    image=image_value(image)
    if image and not image.startswith('https://') and not (ROOT/image).is_file():
        image=None
    with transaction(db) as cursor:
        candidate=own_ticket(cursor,user,cycle,stamp)
        cursor.execute('''INSERT INTO election_campaign_profiles VALUES (?,?,?,?,?) ON CONFLICT(candidate_id)
            DO UPDATE SET message=excluded.message,image=excluded.image,updated_at=excluded.updated_at,author_id=excluded.author_id''',
            (candidate['id'],message,image,stamp,user))
        audit_change(cursor,user,'후보 홍보 설정',f'후보 #{candidate["id"]}')
        return candidate['id']


def candidate_ad(cursor,candidate,config):
    """실제 후보·정당·저장 문구·이미지로 광고 공개 자료를 만든다."""
    profile=cursor.execute('SELECT * FROM election_campaign_profiles WHERE candidate_id=?',(candidate['id'],)).fetchone()
    party=cursor.execute('SELECT name FROM parties WHERE id=?',(candidate['party_id'],)).fetchone()
    image=(profile['image'] if profile else None) or config['advertising']['campaign_images'].get(str(candidate['id']))
    image=image_value(image)
    if image and not image.startswith('https://') and not (ROOT/image).is_file():
        image=None
    from discord.utils import escape_mentions,escape_markdown
    affiliation=escape_markdown(escape_mentions(party[0] if party else '무소속'))
    ticket=f'<@{candidate["user_id"]}>'+(f' / <@{candidate["running_mate_id"]}>' if candidate['running_mate_id'] else '')
    message=profile['message'] if profile else candidate['pledges'] or ''
    return dict(title=f'🗳️ 선거 광고 · 기호 {candidate["candidate_number"]}',
        description=f'{affiliation} · {ticket}\n\n'+escape_markdown(escape_mentions(message))[:1800],image=image)


def introduce_once(db,user,cycle,stamp,config):
    """국가 뉴스 무료 소개를 러닝메이트 조당 한 번만 예약한다."""
    with transaction(db) as cursor:
        candidate=own_ticket(cursor,user,cycle,stamp)
        payload=candidate_ad(cursor,candidate,config)
        key=f'candidate-intro:{candidate["id"]}'
        if cursor.execute('SELECT 1 FROM election_news_outbox WHERE event_key=?',(key,)).fetchone():
            return False
        news(cursor,key,cycle,candidate['revision'],payload['title'],payload['description'],stamp)
        cursor.execute('UPDATE election_news_outbox SET payload=? WHERE event_key=?',(json.dumps(payload,ensure_ascii=False),key))
        audit_change(cursor,user,'후보 무료 소개 신청',f'후보 #{candidate["id"]}')
        return True


def reserve_ad(db,user,cycle,label,hours,key,stamp,config):
    """확인된 광고 신청을 고유 키로 예약하며 채널 준비 전에는 비용을 차감하지 않는다."""
    if type(hours) is not int or hours<=0 or not 1<=len(label.strip())<=60:
        raise ValueError('음성 광고는 1~60자 문구와 1시간 이상 정수 시간을 입력하세요.')
    rate=config['advertising']['voice_price_per_hour']
    if type(rate) is not int or not 0<=rate<=10**12:
        raise ValueError('시간당 광고 가격 설정을 확인하세요.')
    price=rate*hours
    if price>10**12:
        raise ValueError('광고 비용이 거래 상한을 초과합니다.')
    with transaction(db) as cursor:
        old=cursor.execute('SELECT * FROM election_voice_ads WHERE request_key=?',(key,)).fetchone()
        if old:
            if (old['owner_id'],old['cycle_key'],old['label'],old['hours'])!=(user,cycle,label.strip(),hours):
                raise ValueError('다른 광고에 사용된 확인 요청입니다.')
            return old['id']
        candidate=own_ticket(cursor,user,cycle,stamp)
        if stamp+hours*3600>candidate['campaign_end']:
            raise ValueError('신청 시간이 선거운동 종료를 넘을 수 없습니다.')
        if account_balance(cursor,f'user:{user}')<price:
            raise ValueError('광고 선불 결제에 필요한 Nex가 부족합니다.')
        cursor.execute('''INSERT INTO election_voice_ads(cycle_key,candidate_id,owner_id,starts_at,expires_at,
            price,status,request_key,label,created_at,hours) VALUES (?,?,?,?,?,?,'reserved',?,?,?,?)''',
            (cycle,candidate['id'],user,stamp,candidate['campaign_end'],price,key,label.strip(),stamp,hours))
        ident=cursor.lastrowid
        audit_change(cursor,user,'선거 음성 광고 예약',f'광고 #{ident} / {hours}시간 / {price} Nex')
        return ident


def charge_ad(db,ident,stamp):
    """실제 숨김 채널 준비 후 자격·시각·잔액을 재검사하고 한 번 소각한다."""
    with transaction(db) as cursor:
        row=cursor.execute('SELECT * FROM election_voice_ads WHERE id=?',(ident,)).fetchone()
        if row is None or row['status'] not in ('reserved','creating') or row['channel_id'] is None:
            raise ValueError('결제할 준비된 광고 채널이 없습니다.')
        candidate=own_ticket(cursor,row['owner_id'],row['cycle_key'],stamp)
        if candidate['id']!=row['candidate_id'] or stamp+row['hours']*3600>candidate['campaign_end']:
            raise ValueError('현재 후보와 남은 선거운동 시간을 확인하세요.')
        move_money(cursor,f'user:{row["owner_id"]}','sink',row['price'],'election_voice_ad',f'voice-ad:{ident}',stamp,'음성 광고 선불 결제')
        cursor.execute("UPDATE election_voice_ads SET status='paid',paid_at=?,starts_at=?,expires_at=? WHERE id=?",
            (stamp,stamp,stamp+row['hours']*3600,ident))
        audit_change(cursor,row['owner_id'],'음성 광고비 소각',f'광고 #{ident} / {row["price"]} Nex')


def reject_messages(cursor,ids):
    """도배 판정에 포함된 과거 메시지를 유효 채팅 후보에서 제외한다."""
    for ident in ids:
        cursor.execute("UPDATE election_ad_messages SET status='excluded' WHERE message_id=? AND status='pending'",(ident,))


def queue_chat_ads(db,stamp,config,limit=500):
    """도배 감지 최대 창을 지난 정상 메시지를 채널별 누적하고 광고를 한 번 예약한다."""
    interval=config['advertising']['message_interval']
    if type(interval) is not int or interval<=0:
        raise ValueError('광고 채팅 간격은 양수 정수로 설정하세요.')
    with transaction(db) as cursor:
        rows=cursor.execute("SELECT * FROM election_ad_messages WHERE status='pending' AND created_at<=? ORDER BY created_at,message_id LIMIT ?",(stamp-21,limit)).fetchall()
        for message in rows:
            bad=cursor.execute('SELECT 1 FROM moderation_actions WHERE message_id=? UNION ALL SELECT 1 FROM election_ad_exclusions WHERE message_id=?',
                (message['message_id'],message['message_id'])).fetchone()
            if bad:
                cursor.execute("UPDATE election_ad_messages SET status='excluded',checked_at=? WHERE message_id=?",(stamp,message['message_id']))
                continue
            cursor.execute('INSERT OR IGNORE INTO election_ad_counters(channel_id) VALUES (?)',(message['channel_id'],))
            counter=cursor.execute('SELECT * FROM election_ad_counters WHERE channel_id=?',(message['channel_id'],)).fetchone()
            count=counter['count']+1
            if count>=interval:
                candidates=cursor.execute('''SELECT c.* FROM candidates c JOIN elections e ON e.id=c.election_id
                    WHERE c.is_active=1 AND c.protocol_version=1 AND e.review_pending=0
                    AND e.status NOT IN ('runoff','finalized','void','cancelled') AND e.campaign_start<=? AND e.campaign_end>?''',(stamp,stamp)).fetchall()
                available=[]
                for candidate in candidates:
                    try:
                        payload=candidate_ad(cursor,candidate,config)
                    except ValueError:
                        continue
                    if payload['image']:
                        available.append((candidate['id'],payload))
                if len(available)>1:
                    available=[item for item in available if item[0]!=counter['last_candidate_id']]
                candidate=None
                if available:
                    candidate,payload=random.choice(available)
                else:
                    images=[]
                    for value in config['advertising']['public_service_images']:
                        try:
                            value=image_value(value)
                        except ValueError:
                            continue
                        if value and (value.startswith('https://') or (ROOT/value).is_file()):
                            images.append(value)
                    if not images:
                        cursor.execute('UPDATE election_ad_counters SET count=? WHERE channel_id=?',(interval-1,message['channel_id']))
                        cursor.execute("UPDATE election_ad_messages SET status='counted',checked_at=? WHERE message_id=?",(stamp,message['message_id']))
                        continue
                    payload=dict(title='📢 공익광고',description='Nexus 공익광고',image=random.choice(images))
                cursor.execute('INSERT INTO election_chat_ad_outbox(channel_id,candidate_id,payload,created_at) VALUES (?,?,?,?)',
                    (message['channel_id'],candidate,json.dumps(payload,ensure_ascii=False),stamp))
                cursor.execute('UPDATE election_ad_counters SET count=0,last_candidate_id=COALESCE(?,last_candidate_id) WHERE channel_id=?',(candidate,message['channel_id']))
            else:
                cursor.execute('UPDATE election_ad_counters SET count=? WHERE channel_id=?',(count,message['channel_id']))
            cursor.execute("UPDATE election_ad_messages SET status='counted',checked_at=? WHERE message_id=?",(stamp,message['message_id']))


def ordinary_messages(config):
    """지정 AD 폴더의 일반 광고 텍스트를 한 줄당 한 음성 게시판으로 읽는다."""
    folder=(ROOT/config['advertising'].get('ordinary_folder','AD')).resolve()
    if not folder.is_relative_to(ROOT) or any(word in part.lower() for part in folder.relative_to(ROOT).parts for word in ('secret','.env','token')):
        raise ValueError('일반 광고 폴더는 프로젝트의 공개 폴더로 지정하세요.')
    result=[]
    if not folder.is_dir():
        return result
    for path in sorted(folder.glob('*.txt')):
        if path.is_symlink() or any(word in path.name.lower() for word in ('secret','.env','token')):
            continue
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            line=line.strip()
            if line and not line.startswith('#'):
                result.append(line[:80])
    return list(dict.fromkeys(result))[:50]


def ordinary_key(label):
    """일반 광고 문구를 재시작 후에도 같은 게시판에 연결할 식별자로 바꾼다."""
    return hashlib.sha256(label.encode('utf-8')).hexdigest()[:24]
