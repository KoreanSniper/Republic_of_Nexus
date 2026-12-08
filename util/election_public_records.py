"""정당·후보 공용 목록과 선택 정보 없는 선거 운영 로그를 준비한다."""

import hashlib
import json

import discord
from discord.utils import escape_markdown,escape_mentions

from util.embed import create_embed
from util.election_schedule import KINDS
from util.moderation import transaction


def migrate_public_records(db):
    """기존 선거·운영 로그는 보존하며 공개 메시지 추적과 전송 위치만 추가한다."""
    with transaction(db) as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_directory_panels(id INTEGER PRIMARY KEY AUTOINCREMENT,
            panel_key TEXT NOT NULL UNIQUE,payload TEXT NOT NULL,desired_hash TEXT NOT NULL,fingerprint TEXT,
            channel_id INTEGER,message_id INTEGER,status TEXT NOT NULL DEFAULT 'pending',attempt_at INTEGER,attempt_hash TEXT,
            next_run INTEGER NOT NULL DEFAULT 0,error TEXT,previous_messages TEXT NOT NULL DEFAULT '[]')''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_operation_outbox(id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_log_id INTEGER NOT NULL UNIQUE,payload TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',
            channel_id INTEGER,message_id INTEGER,attempt_at INTEGER,next_run INTEGER NOT NULL DEFAULT 0,error TEXT)''')
        maximum=cursor.execute('SELECT COALESCE(MAX(id),0) FROM admin_logs').fetchone()[0]
        cursor.execute("INSERT OR IGNORE INTO settings(key,value,description) VALUES ('election.operations.last_id',?,'선거 운영 로그 마지막 수집 ID · 기존 원장은 보존')",(str(maximum),))


def safe(value):
    """공개 이름·소개가 멘션이나 마크다운 구문으로 동작하지 않게 한다."""
    return escape_mentions(escape_markdown(str(value or '')))


def directory_payloads(db,stamp):
    """현재 정당과 유효 후보의 공개 신원만 표시하고 표·득표·비공개 신청은 읽지 않는다."""
    parties=db.execute('SELECT * FROM parties WHERE is_active=1 ORDER BY id').fetchall()
    candidates=db.execute('''SELECT c.*,e.name AS election_name,e.election_type,e.department AS constituency,e.status,
        e.review_pending FROM candidates c JOIN elections e ON e.id=c.election_id
        WHERE c.protocol_version=1 AND c.is_active=1 AND c.registered_at<=? AND e.term_end>?
        AND e.status NOT IN ('void','cancelled','finalized')
        AND (e.status!='runoff' OR EXISTS(SELECT 1 FROM election_ballot_options o WHERE o.election_id=e.id AND o.round_no=2 AND o.candidate_id=c.id))
        ORDER BY e.vote_start,e.id,c.candidate_number''',(stamp,stamp)).fetchall()
    groups={party['id']:[] for party in parties}
    groups[0]=[]
    for candidate in candidates:
        key=candidate['party_id'] or 0
        if key not in groups:
            continue
        region=f' · 지역 {candidate["constituency"]:02d}' if candidate['constituency'] else ''
        ticket=f'<@{candidate["user_id"]}>'+(f' / <@{candidate["running_mate_id"]}>' if candidate['running_mate_id'] else '')
        status=' · 일정 검토 중' if candidate['review_pending'] else ' · 결선' if candidate['status']=='runoff' else ''
        groups[key].append(f'{KINDS[candidate["election_type"]]}{region} · 기호 {candidate["candidate_number"]} · {ticket}{status}')
    result={}
    for party in [*parties,None]:
        ident=party['id'] if party else 0
        if party:
            members=db.execute('SELECT COUNT(*) FROM party_members m JOIN citizens c ON c.user_id=m.user_id WHERE m.party_id=? AND c.is_active=1',(ident,)).fetchone()[0]
            description=f'대표: <@{party["leader_id"]}> · 재적 당원 {members:,}명\n'+safe(party['description'])[:700]
            title='🏛️ '+safe(party['name'])[:200]
            try:
                color=int(str(party['color']).lstrip('#'),16) if str(party['color']).startswith('#') else int(party['color'])
            except (TypeError,ValueError):
                color=0x3498DB
            if not 0<=color<=0xFFFFFF:
                color=0x3498DB
        else:
            title,description,color='🗳️ 무소속 후보','정당에 가입하지 않은 등록 후보 목록입니다.',0x95A5A6
        chunks=['']
        for line in groups[ident] or ['현재 등록된 유효 후보가 없습니다.']:
            if len(chunks[-1])+len(line)>2600:
                chunks.append('')
            chunks[-1]+=line+'\n'
        for index,chunk in enumerate(chunks):
            embed=create_embed(title,description+'\n\n**선거별 후보**\n'+chunk,discord.Color(color))
            embed.set_footer(text=f'Nexus | 정당·후보 공용 목록 · {index+1}/{len(chunks)} · 실시간 득표 비공개')
            result[f'party:{ident}:page:{index}']=embed.to_dict()
    return result


def prepare_directory(db,stamp):
    """지문이 달라진 공개 목록만 전송 대상으로 두고 없어진 페이지는 갱신 안내로 바꾼다."""
    desired=directory_payloads(db,stamp)
    with transaction(db) as cursor:
        for old in cursor.execute('SELECT panel_key FROM election_directory_panels').fetchall():
            if old[0] not in desired:
                desired[old[0]]=create_embed('🗳️ 목록 갱신','해당 정당 또는 후보 페이지가 변경되었습니다. 같은 채널의 현재 정당·후보 목록을 확인하세요.').to_dict()
        for key,payload in desired.items():
            encoded=json.dumps(payload,ensure_ascii=False,sort_keys=True)
            digest=hashlib.sha256(encoded.encode()).hexdigest()
            cursor.execute('''INSERT INTO election_directory_panels(panel_key,payload,desired_hash) VALUES (?,?,?)
                ON CONFLICT(panel_key) DO UPDATE SET payload=excluded.payload,desired_hash=excluded.desired_hash
                WHERE election_directory_panels.desired_hash!=excluded.desired_hash''',(key,encoded,digest))


def collect_operations(db,limit=200):
    """비공개 원문·명령 인자·표를 복사하지 않고 선거 작업의 최소 메타데이터만 수집한다."""
    prefixes=('선거','후보','정당','공직','토론','재심 후보','재선거','부정 정당','기록 보존 재선거')
    with transaction(db) as cursor:
        last=int(cursor.execute("SELECT value FROM settings WHERE key='election.operations.last_id'").fetchone()[0])
        rows=cursor.execute('SELECT id,admin_id,target_id,action,created_at FROM admin_logs WHERE id>? ORDER BY id LIMIT ?',(last,limit)).fetchall()
        for row in rows:
            if row['action'].startswith(prefixes):
                payload={key:row[key] for key in ('admin_id','target_id','action','created_at')}
                cursor.execute('INSERT OR IGNORE INTO election_operation_outbox(admin_log_id,payload) VALUES (?,?)',
                    (row['id'],json.dumps(payload,ensure_ascii=False)))
        if rows:
            cursor.execute("UPDATE settings SET value=? WHERE key='election.operations.last_id'",(str(rows[-1]['id']),))
        return len(rows)


def operation_embed(row):
    """선거 운영 로그를 짧은 참조·집행자·시각으로 표시한다."""
    payload=json.loads(row['payload'])
    embed=create_embed('🗳️ 선거 운영 로그',safe(payload['action'])[:1000],discord.Color(0x3498DB))
    embed.add_field(name='집행자',value=f'<@{payload["admin_id"]}>' if payload['admin_id'] else '자동 처리',inline=True)
    if payload['target_id']:
        embed.add_field(name='대상',value=f'<@{payload["target_id"]}>',inline=True)
    embed.add_field(name='처리 시각',value=f'<t:{payload["created_at"]}:F>',inline=False)
    embed.set_footer(text=f'Nexus | 선거 운영 기록 #{row["admin_log_id"]} · 전송 #{row["id"]}')
    return embed
