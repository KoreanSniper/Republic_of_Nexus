"""확인된 앱 명령 실행을 공유 대기열에 보관하고 채널 위반 벌금을 중복 없이 처리한다."""

import hashlib
import json
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]


def migrate_command_channels(db):
    """ORBIT도 경제 모듈 초기화 없이 관측 대기열만 사용할 수 있게 한다."""
    with db:
        db.execute('''CREATE TABLE IF NOT EXISTS command_channel_policies(
            fingerprint TEXT PRIMARY KEY,policy TEXT NOT NULL,published_at INTEGER NOT NULL,
            effective_at INTEGER NOT NULL,message_id INTEGER NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS command_channel_observations(
            interaction_id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,application_id INTEGER NOT NULL,command_id INTEGER,command_name TEXT,
            occurred_at INTEGER NOT NULL,received_at INTEGER NOT NULL,is_administrator INTEGER NOT NULL,
            evidence_message_id INTEGER,source TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',
            fine_amount INTEGER,policy_fingerprint TEXT,action_id INTEGER UNIQUE,error TEXT,next_run INTEGER NOT NULL DEFAULT 0)''')
        db.execute('CREATE INDEX IF NOT EXISTS command_observation_due ON command_channel_observations(status,next_run)')


def configured_policy():
    """공개 채널 설정과 중앙 Nex 금액을 읽어 공고할 기준을 구성한다."""
    from util.public_config import load_public_config
    from util.config_values import nex_value
    config=load_public_config()
    def ident(value):
        """설정의 ID를 SQLite 범위 내 양수로 검사한다."""
        raw=str(value)
        if not raw.isascii() or not raw.isdecimal() or not 0<int(raw)<2**63:
            raise ValueError('명령어 채널 설정의 ID를 확인하세요.')
        return int(raw)
    return dict(guild_id=ident(config.get('NEXUS_GUILD_ID')),channel_id=ident(config.get('COMMAND_ONLY_CHANNEL_ID')),
        bump_channel_id=ident(config.get('BUMP_COMMAND_CHANNEL_ID')),
        bump_command_ids=sorted({ident(value) for value in config.get('BUMP_COMMAND_IDS',[])}),
        fine=nex_value('automatic_fines.command_channel',50))


def fingerprint(policy):
    """금액과 채널·예외 ID가 같은 공고를 한 번만 활성화할 식별자를 만든다."""
    return hashlib.sha256(json.dumps(policy,sort_keys=True).encode()).hexdigest()


def select_policy(cursor, occurred_at):
    """행위 시점에 공고 기간을 마친 기준만 읽어 소급 부과를 방지한다."""
    row=cursor.execute('SELECT * FROM command_channel_policies WHERE effective_at<=? ORDER BY effective_at DESC,published_at DESC,message_id DESC LIMIT 1',(occurred_at,)).fetchone()
    if row is None:
        return None
    return dict(json.loads(row['policy']),fingerprint=row['fingerprint'])


def classification(event, policy):
    """일반 허용 채널·관리자·확정 홍보 예외와 판별 불가를 구분한다."""
    if not policy or event['guild_id']!=policy['guild_id']:
        return 'not_effective'
    if event['is_administrator']:
        return 'administrator'
    if event['channel_id']==policy['channel_id']:
        return 'allowed'
    if event['channel_id']==policy['bump_channel_id']:
        if event.get('command_id') is None:
            return 'unknown_bump_exception'
        if event['command_id'] in policy['bump_command_ids']:
            return 'allowed_bump'
    return 'violation'


def observe(db, event):
    """서명된 실행 관측만 고유 interaction ID로 저장하고 후속 응답은 덮어쓰지 않는다."""
    with db:
        db.execute('BEGIN IMMEDIATE')
        policy=select_policy(db.cursor(),event['occurred_at'])
        status=classification(event,policy)
        if status!='violation':
            return status
        db.execute('''INSERT INTO command_channel_observations(
            interaction_id,guild_id,channel_id,user_id,application_id,command_id,command_name,
            occurred_at,received_at,is_administrator,evidence_message_id,source,fine_amount,policy_fingerprint)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(interaction_id) DO NOTHING''',
            (event['interaction_id'],event['guild_id'],event['channel_id'],event['user_id'],event['application_id'],
             event.get('command_id'),event.get('command_name'),event['occurred_at'],int(time.time()),
             int(event['is_administrator']),event.get('evidence_message_id'),event['source'],policy['fine'],policy['fingerprint']))
    return status


def observe_shared(event):
    """ORBIT가 토큰·운영 Cog 없이 같은 관측 대기열에만 실행 정보를 기록한다."""
    from util.database_runtime import open_database
    db=open_database(ROOT/'data/nexus.db')
    try:
        migrate_command_channels(db)
        return observe(db,event)
    finally:
        db.close()


def interaction_event(interaction):
    """자기 앱이 직접 받은 명령만 추출하고 버튼·모달·자동완성은 제외한다."""
    kind=getattr(interaction.type,'value',interaction.type)
    member=interaction.user
    if kind!=2 or interaction.guild is None or member.bot:
        return None
    data=interaction.data or {}
    if not data.get('id'):
        return None
    return dict(interaction_id=interaction.id,guild_id=interaction.guild_id,channel_id=interaction.channel_id,
        user_id=member.id,application_id=interaction.application_id,command_id=int(data['id']),
        command_name=str(data.get('name',''))[:200],occurred_at=int(interaction.created_at.timestamp()),
        is_administrator=bool(member.guild_permissions.administrator or member.id==interaction.guild.owner_id),source='direct')


def public_command_event(message):
    """공개 앱 응답의 실행자 메타데이터만 읽고 일반 봇 메시지·멘션 추정은 제외한다."""
    if message.guild is None or not message.author.bot or not getattr(message,'application_id',None):
        return None
    metadata=getattr(message,'interaction_metadata',None)
    if metadata is None:
        metadata=getattr(message,'interaction',None)
    if metadata is None or getattr(metadata.type,'value',metadata.type)!=2:
        return None
    user=getattr(metadata,'user',None)
    if user is None or user.bot:
        return None
    import discord
    # 공개 응답 표준에는 개별 command ID가 없으므로 명령명·본문에서 추측하지 않는다.
    return dict(interaction_id=metadata.id,guild_id=message.guild.id,channel_id=message.channel.id,user_id=user.id,
        application_id=message.application_id,command_id=None,command_name=None,
        occurred_at=int(discord.utils.snowflake_time(metadata.id).timestamp()),is_administrator=False,
        evidence_message_id=message.id,source='public_response')


def levy_command_fine(db, ident, bot_id, now):
    """대기 사건·벌금·미납·잔액·기록을 한 거래에 확정하여 동시 관측의 중복 징수를 막는다."""
    from util.db_utils import insert_data,update_data
    from util.economy import active_account,move_money
    from util.moderation import transaction,audit_change,log_result
    with transaction(db) as cursor:
        row=cursor.execute('SELECT * FROM command_channel_observations WHERE interaction_id=?',(ident,)).fetchone()
        if not row:
            raise ValueError('확인된 명령 실행 기록이 없습니다.')
        if row['action_id'] is not None:
            return row['action_id'],False
        if row['status'] not in ('pending','waiting_account'):
            return None,False
        amount=row['fine_amount']
        if amount==0:
            cursor.execute("UPDATE command_channel_observations SET status='zero_fine' WHERE interaction_id=?",(ident,))
            return None,False
        try:
            account=active_account(cursor,row['user_id'])
        except ValueError:
            cursor.execute("UPDATE command_channel_observations SET status='waiting_account',next_run=? WHERE interaction_id=?",(now+300,ident))
            return None,False
        paid=min(account['balance'],amount)
        reason=f"채널이용법 제8조 · 허용 채널 외 명령어 실행 · 채널 {row['channel_id']}"
        action=insert_data(cursor,'moderation_actions',dict(message_id=-ident,guild_id=row['guild_id'],channel_id=row['channel_id'],
            user_id=row['user_id'],source='command_channel',executor_id=bot_id,rule_ids='[]',matched_words='[]',
            department_id=account['department'],
            punishment_type='fine',reason=reason,created_at=now,finished_at=now,sanction_status='success',status='success',
            notice_status='pending',fine_amount=amount,fine_paid=paid,fine_due=amount-paid))
        punishment=insert_data(cursor,'punishments',dict(user_id=row['user_id'],admin_id=bot_id,punishment_type='fine',
            reason=reason,fine=amount,created_at=now,is_automatic=1))
        update_data(cursor,'moderation_actions',{'punishment_id':punishment},{'id':action})
        insert_data(cursor,'financial_fines',dict(action_id=action,punishment_id=punishment,user_id=row['user_id'],
            assessed=amount,paid=paid,created_at=now,updated_at=now))
        move_money(cursor,f'user:{row["user_id"]}','treasury',paid,'fine',f'command-channel:{ident}',now,reason)
        cursor.execute("UPDATE command_channel_observations SET status='charged',action_id=? WHERE interaction_id=?",(action,ident))
        decision=dict(code='CHANNEL08',label='허용 채널 외 명령어 사용',kind='fine',value=amount,stage=None)
        evidence=dict(finding=reason,evidence=f"interaction {ident} / application {row['application_id']} / command {row['command_id']} / message {row['evidence_message_id']}")
        cursor.execute('''INSERT INTO legal_assessments(request_id,guild_id,actor_id,target_id,version,codes,decision,facts,evidence,occurred_at,created_at,action_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',(ident,row['guild_id'],bot_id,row['user_id'],'채널이용법 제8조','[]',
            json.dumps(decision,ensure_ascii=False),json.dumps({'victims':0,'loss':0,'interested_ids':[]}),
            json.dumps(evidence,ensure_ascii=False),row['occurred_at'],now,action))
        audit_change(cursor,bot_id,'명령어 채널 자동 벌금',f'실행 {ident} · {amount} Nex · 납부 {paid} · 미납 {amount-paid}',row['user_id'])
        log_result(cursor,'집행 완료','success',f'채널이용법 제8조 · 벌금 {amount} Nex · 실행 {ident}',action,bot_id)
        return action,True
