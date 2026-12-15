"""통합 운영 로그의 영구 저장·기존 기록 연결·본문 보관 기간을 관리한다."""

import json
from pathlib import Path
import time

from util.audit_logs import redact_content

KINDS = {'message':'메시지','command':'명령어','file':'파일','event':'이벤트/선거',
         'voice':'음성채널','punishment':'처벌','server':'서버변경'}
BITS = {key:1 << index for index,key in enumerate(KINDS)}
PATH = Path(__file__).resolve().parents[1] / 'config/logs.json'
PRIVATE_KEYS = ('token','secret','password','passwd','authorization','credential','api_key',
                '비밀번호','인증','비밀투표','candidate_id','support','vote_choice','선택후보')
BODY_KEYS = ('content','before_content','after_content','message_content')


def settings():
    """공개 로그 설정의 본문 보관 기간과 길이를 검사한다."""
    value = json.loads(PATH.read_text(encoding='utf-8-sig'))
    for key,minimum,maximum in [('message_content_retention_days',0,3650),('message_content_max_chars',0,4000)]:
        if type(value.get(key)) is not int or not minimum <= value[key] <= maximum:
            raise ValueError(f'config/logs.json의 {key} 범위를 확인하세요.')
    return value


def clean(value, token=None):
    """중첩 비밀 키와 인증 문자열을 저장 전에 제거하고 자료 크기를 제한한다."""
    if isinstance(value,dict):
        return {str(key)[:100]:clean(item,token) for key,item in list(value.items())[:100]
                if not any(word in str(key).casefold() for word in PRIVATE_KEYS)}
    if isinstance(value,(list,tuple)):
        return [clean(item,token) for item in value[:1000]]
    if value is None or isinstance(value,(bool,int,float)):
        return value
    return redact_content(str(value),token)[:4000]


def mask(kinds):
    """종합 또는 여러 종류를 중복 없는 비트 집합으로 정규화한다."""
    selected = set(kinds)
    if 'all' in selected:
        return sum(BITS.values())
    if not selected or selected - KINDS.keys():
        raise ValueError('조회할 로그 종류를 선택해주세요.')
    return sum(BITS[key] for key in selected)


def migrate_logs(db):
    """기존 테이블을 지우지 않고 통합 로그와 이관 진행표만 추가한다."""
    with db:
        db.executescript('''CREATE TABLE IF NOT EXISTS system_log_entries(
            id INTEGER PRIMARY KEY AUTOINCREMENT,event_key TEXT NOT NULL UNIQUE,categories INTEGER NOT NULL,
            occurred_at INTEGER NOT NULL,title TEXT NOT NULL,actor_id TEXT,target_id TEXT,channel_id INTEGER,
            details TEXT NOT NULL DEFAULT '{}',result TEXT,body TEXT NOT NULL DEFAULT '{}');
            CREATE INDEX IF NOT EXISTS system_log_time ON system_log_entries(occurred_at DESC,id DESC);
            CREATE INDEX IF NOT EXISTS system_log_kind ON system_log_entries(categories,id);
            CREATE TABLE IF NOT EXISTS system_log_imports(source TEXT PRIMARY KEY,last_row INTEGER NOT NULL DEFAULT 0);''')


def exists(cursor, table):
    """운영 초기화 이전의 테스트 DB에서도 있는 표만 연결한다."""
    return cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone() is not None


def append(cursor,key,kinds,title,*,at=None,actor=None,target=None,channel=None,details=None,result=None,body=None,token=None):
    """호출자의 거래에 단일 사건을 한 번만 저장하며 다중 종류도 한 행으로 유지한다."""
    if not exists(cursor,'system_log_entries'):
        return False
    values = clean(details or {},token)
    contents = clean(body or {},token)
    if contents:
        policy=settings()
        stamp=int(time.time()) if at is None else int(at)
        if stamp<=int(time.time())-policy['message_content_retention_days']*86400:
            contents={}
        else:
            contents={key:str(value)[:policy['message_content_max_chars']] for key,value in contents.items()}
    return cursor.execute('''INSERT OR IGNORE INTO system_log_entries
        (event_key,categories,occurred_at,title,actor_id,target_id,channel_id,details,result,body)
        VALUES (?,?,?,?,?,?,?,?,?,?)''',
        (str(key),mask(kinds),int(time.time()) if at is None else int(at),redact_content(title,token)[:200],
         str(actor) if actor is not None else None,str(target) if target is not None else None,channel,
         json.dumps(values,ensure_ascii=False),redact_content(result,token)[:300] if result else None,
         json.dumps(contents,ensure_ascii=False))).rowcount == 1


def from_audit(cursor,key,kind,payload):
    """기존 메시지·명령 로그를 파일 메타데이터와 함께 같은 사건으로 연결한다."""
    user,channel = payload.get('user_id'),payload.get('channel_id')
    if kind == 'command':
        path = payload.get('command','')
        arguments = payload.get('arguments') if path != '선거 투표' else '비밀투표 인자는 기록하지 않습니다.'
        return append(cursor,key,['command'],'명령어 실행',at=payload.get('at'),actor=user,channel=channel,
            details={'명령어':'/'+path,'입력 인자':arguments,'오류 종류':payload.get('error_type')},
            result={'started':'실행 시작','completed':'성공','failed':'실패','partial':'일부 처리','confirmation':'확인 대기'}.get(payload.get('phase'),payload.get('phase')))
    attachments = payload.get('attachments') or []
    if isinstance(attachments,str):
        attachments = json.loads(attachments)
    previous = payload.get('before_attachments') or []
    if isinstance(previous,str):
        previous = json.loads(previous)
    files = [{key: item.get(key) for key in ('id','filename','size','content_type') if item.get(key) is not None}
             for item in attachments if isinstance(item,dict)]
    removed = [{key:item.get(key) for key in ('id','filename','size','content_type') if item.get(key) is not None}
               for item in previous if isinstance(item,dict) and item.get('id',item.get('filename')) not in
               {other.get('id',other.get('filename')) for other in files}]
    kinds = ['message'] + (['file'] if files or removed or payload.get('attachment_count') else [])
    body = {key:payload[key] for key in BODY_KEYS if payload.get(key) is not None}
    event = payload.get('event','create')
    return append(cursor,key,kinds,{'create':'메시지 전송','edit':'메시지 수정','delete':'메시지 삭제','bulk_delete':'메시지 일괄 삭제'}.get(event,event),
        at=payload.get('source_created_at') if event=='create' else payload.get('at'),actor=user,target=payload.get('message_id'),channel=channel,
        details={'첨부파일':files or None,'삭제된 첨부파일':removed or None,'메시지 ID 목록':payload.get('message_ids'),
                 '삭제 수':payload.get('deleted_count'),'원문 확인 가능':payload.get('content_available')},result='기록',body=body)


def from_moderation(cursor,row):
    """기존 처벌 로그와 집행 원장을 연결하고 처벌 종류·사유·결과를 보존한다."""
    action = None
    if row.get('action_id') and exists(cursor,'moderation_actions'):
        saved = cursor.execute('SELECT * FROM moderation_actions WHERE id=?',(row['action_id'],)).fetchone()
        action = dict(saved) if saved else None
    action = action or {}
    return append(cursor,f"moderation:{row['id']}",['punishment'],row.get('event','처벌 기록'),at=row.get('created_at'),
        actor=row.get('actor_id') or action.get('executor_id'),target=action.get('user_id'),channel=action.get('channel_id'),
        details={'처벌 번호':row.get('action_id'),'종류':action.get('punishment_type'),'사유':action.get('reason'),
                 '처리 내용':row.get('detail')},result=row.get('result'))


def from_admin(cursor,row):
    """기존 운영 변경 기록을 사건 이름에 따라 분류하고 민감한 투표 내용은 제외한다."""
    action = row.get('action','운영 변경')
    event = any(word in action for word in ('이벤트','선거','후보','개표','당선'))
    punishment=any(word in action for word in ('처벌','제재','벌금','감옥','형기','몰수','밴'))
    kinds=['event'] if event else ['punishment','server'] if punishment and '권한' in action else ['punishment'] if punishment else ['server']
    if punishment and exists(cursor,'moderation_logs'):
        duplicate=cursor.execute('''SELECT 1 FROM moderation_logs WHERE event=? AND detail=? AND actor_id IS ?
            AND created_at BETWEEN ? AND ? LIMIT 1''',(action,row.get('details'),row.get('admin_id'),
                row.get('created_at',0)-2,row.get('created_at',0)+2)).fetchone()
        if duplicate:return False
    channel=None
    if '이벤트' in action and row.get('target_id') and exists(cursor,'irregular_events'):
        record=cursor.execute('SELECT channel_id FROM irregular_events WHERE id=?',(row['target_id'],)).fetchone()
        channel=record[0] if record else None
    return append(cursor,f"admin:{row['id']}",kinds,action,at=row.get('created_at'),
        actor=row.get('admin_id'),target=row.get('target_id'),channel=channel,details={'변경 내용':row.get('details') if '투표' not in action else '비밀투표 내용 비공개'},result='기록')


def import_legacy(db,limit=300):
    """기존 로그를 작은 묶음으로 재개 가능하게 이관하며 원본 행은 유지한다."""
    from util.moderation import transaction
    imported = 0
    with transaction(db) as cursor:
        for table,handler in [('audit_log_outbox',None),('moderation_logs',from_moderation),('admin_logs',from_admin)]:
            if not exists(cursor,table):
                continue
            checkpoint = cursor.execute('SELECT last_row FROM system_log_imports WHERE source=?',(table,)).fetchone()
            rows = cursor.execute(f'SELECT rowid AS source_row,* FROM {table} WHERE rowid>? ORDER BY rowid LIMIT ?',
                                  (checkpoint[0] if checkpoint else 0,limit)).fetchall()
            for saved in rows:
                row = dict(saved)
                try:
                    if handler:
                        handler(cursor,row)
                    else:
                        from_audit(cursor,row['event_key'],row['kind'],json.loads(row['payload']))
                except (ValueError,TypeError,KeyError,AttributeError):
                    append(cursor,f'legacy-format:{table}:{row["source_row"]}',
                        ['punishment' if table=='moderation_logs' else 'command' if row.get('kind')=='command' else 'message' if table=='audit_log_outbox' else 'server'],
                        '기존 로그 형식 확인 필요',details={'원본 표':table,'원본 행':row['source_row']},result='원본 기록 보존')
            if rows:
                imported += len(rows)
                cursor.execute('INSERT INTO system_log_imports VALUES (?,?) ON CONFLICT(source) DO UPDATE SET last_row=excluded.last_row',
                               (table,rows[-1]['source_row']))
        if exists(cursor,'punishments'):
            saved=cursor.execute("SELECT last_row FROM system_log_imports WHERE source='punishments'").fetchone()
            rows=cursor.execute('SELECT * FROM punishments WHERE id>? ORDER BY id LIMIT ?',(saved[0] if saved else 0,limit)).fetchall()
            for old in rows:
                row=dict(old)
                linked=exists(cursor,'moderation_actions') and cursor.execute('SELECT 1 FROM moderation_actions WHERE punishment_id=?',(row['id'],)).fetchone()
                if linked:continue
                append(cursor,f"legacy-punishment:{row['id']}",['punishment'],'기존 처벌 기록',at=row['created_at'],
                    actor=row.get('admin_id'),target=row.get('user_id'),details={'종류':row.get('punishment_type'),
                    '사유':row.get('reason'),'벌금':row.get('fine'),'형기':row.get('duration'),'취소 여부':row.get('is_revoked')},result='기존 기록')
            if rows:
                imported+=len(rows)
                cursor.execute("INSERT INTO system_log_imports VALUES ('punishments',?) ON CONFLICT(source) DO UPDATE SET last_row=excluded.last_row",(rows[-1]['id'],))
    return imported


async def shared_command(bot,interaction,phase,error=None):
    """ORBIT 명령도 Nexus의 로그 표에만 저장하고 경제 원장은 변경하지 않는다."""
    import asyncio
    from util.audit_logs import command_name,command_arguments
    from util.database_runtime import open_database
    root=Path(__file__).resolve().parents[1]
    path=Path(getattr(getattr(bot,'radio',None),'nexus_db',root/'data/nexus.db'))
    if not path.is_absolute():path=root/path
    if not path.exists():return
    payload=dict(command=command_name(interaction),arguments=command_arguments(interaction,getattr(bot.http,'token',None)),
                 user_id=interaction.user.id,channel_id=interaction.channel_id,at=int(time.time()),phase=phase,error_type=error)
    def record():
        """공유 DB는 이 작업에서 열고 닫아 비동기 루프를 막지 않는다."""
        db=open_database(path)
        try:
            migrate_logs(db)
            with db:from_audit(db.cursor(),f"command:{interaction.id}:{'start' if phase=='started' else 'result'}",'command',payload)
        finally:db.close()
    await asyncio.to_thread(record)


def prune_bodies(db,now=None):
    """기간이 지난 메시지 원문만 제거하고 사건 메타데이터와 기존 장부는 남긴다."""
    now = int(time.time()) if now is None else now
    cutoff = now - settings()['message_content_retention_days'] * 86400
    with db:
        db.execute("UPDATE system_log_entries SET body='{}' WHERE occurred_at<=? AND body<>'{}'",(cutoff,))
        if exists(db.cursor(),'audit_message_cache'):
            db.execute("UPDATE audit_message_cache SET content='' WHERE source_created_at<=?",(cutoff,))
        if exists(db.cursor(),'audit_log_outbox'):
            db.execute("""UPDATE audit_log_outbox SET payload=json_remove(payload,'$.content','$.before_content','$.after_content')
                WHERE created_at<=? AND kind='message' AND (json_type(payload,'$.content') IS NOT NULL OR json_type(payload,'$.before_content') IS NOT NULL)""",(cutoff,))


class LogReader:
    """최대 로그 ID를 고정하여 새 사건이 열람 페이지를 밀어내지 않도록 한다."""

    def __init__(self,db,kinds):
        """선택한 종류와 최신 스냅샷을 보관한다."""
        self.db,self.kinds,self.anchor = db,list(kinds),0
        self.refresh()

    def refresh(self):
        """명시적인 새로고침 때에만 새 로그를 조회 범위에 포함한다."""
        self.anchor = self.db.execute('SELECT COALESCE(max(id),0) FROM system_log_entries').fetchone()[0]

    def count(self):
        """종류가 중복되는 사건도 한 번만 센다."""
        return self.db.execute('SELECT count(*) FROM system_log_entries WHERE id<=? AND categories & ? <> 0',
                               (self.anchor,mask(self.kinds))).fetchone()[0]

    def page(self,index):
        """고정된 범위에서 발생 시각 내림차순으로 최대 다섯 행을 가져온다."""
        count = self.count()
        pages = max(1,(count+4)//5)
        index = max(0,min(index,pages-1))
        rows = self.db.execute('''SELECT * FROM system_log_entries WHERE id<=? AND categories & ? <> 0
            ORDER BY occurred_at DESC,id DESC LIMIT 5 OFFSET ?''',(self.anchor,mask(self.kinds),index*5)).fetchall()
        return [dict(row) for row in rows],index,pages,count
