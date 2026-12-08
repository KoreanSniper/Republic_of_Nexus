"""선거 일정 사건과 공지 대기열을 시간순·개정별로 영구 저장한다."""

from datetime import datetime,timedelta
import json
from discord.utils import escape_mentions,escape_markdown

from util.db_utils import add_column
from util.economy import KST
from util.moderation import transaction,audit_change
from util.election_schedule import upcoming_schedule,monthly_schedule,KINDS
from util.election_candidates import ensure_elections

PHASES=[('notice','notice'),('registration_open','registration_start'),('campaign_open','registration_end'),
    ('debate','debate'),('campaign_close','campaign_end'),('vote_open','vote_start'),('vote_close','vote_end'),
    ('result_due','result'),('inauguration_due','term_start')]
PHASE_NAMES={'notice':'선거 공고','registration_open':'후보 등록','campaign_open':'선거운동',
    'debate':'토론회 예정일','campaign_close':'선거운동 종료','vote_open':'투표 일정 진행',
    'vote_close':'투표 종료','result_due':'개표 처리 대기','inauguration_due':'취임 처리 일정 도달'}


def migrate_election_runtime(db):
    """기존 선거를 유지하면서 사건·권한 스냅샷·공공 공지 대기열을 추가한다."""
    with transaction(db) as cursor:
        for name,definition in dict(clock_phase="TEXT NOT NULL DEFAULT 'scheduled'",revision='INTEGER NOT NULL DEFAULT 1',
            review_pending='INTEGER NOT NULL DEFAULT 0',review_reason='TEXT',runoff_start='INTEGER',runoff_end='INTEGER').items():
            add_column(cursor,'elections',name,definition)
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_clock_events(id INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_key TEXT NOT NULL,revision INTEGER NOT NULL,phase TEXT NOT NULL,sequence INTEGER NOT NULL,
            due_at INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',processed_at INTEGER,payload TEXT NOT NULL,
            UNIQUE(cycle_key,revision,phase))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_news_outbox(id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_key TEXT NOT NULL UNIQUE,cycle_key TEXT NOT NULL,revision INTEGER NOT NULL,payload TEXT NOT NULL,
            created_at INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',attempt_at INTEGER,
            next_attempt_at INTEGER NOT NULL DEFAULT 0,channel_id INTEGER,message_id INTEGER,error TEXT)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_channel_policies(channel_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,target_kind TEXT NOT NULL,permission TEXT NOT NULL,baseline INTEGER,
            installed INTEGER,active INTEGER NOT NULL DEFAULT 1,PRIMARY KEY(channel_id,target_id,target_kind,permission))''')
        cursor.execute('CREATE INDEX IF NOT EXISTS election_event_due ON election_clock_events(status,due_at,sequence)')
        add_column(cursor,'election_clock_events','effect_status',"TEXT NOT NULL DEFAULT 'done'")
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_voice_ads(id INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_key TEXT NOT NULL,candidate_id INTEGER REFERENCES candidates(id),owner_id INTEGER,
            channel_id INTEGER UNIQUE,starts_at INTEGER NOT NULL,expires_at INTEGER NOT NULL,
            price INTEGER NOT NULL DEFAULT 0,status TEXT NOT NULL DEFAULT 'active',request_key TEXT UNIQUE,
            next_run INTEGER NOT NULL DEFAULT 0,error TEXT)''')


def news(cursor,key,cycle,revision,title,description,stamp):
    """공개 일정 공지 한 건을 고유 사건 키로 한 번만 예약한다."""
    payload=json.dumps(dict(title=title,description=description),ensure_ascii=False)
    cursor.execute('INSERT OR IGNORE INTO election_news_outbox(event_key,cycle_key,revision,payload,created_at) VALUES (?,?,?,?,?)',(key,cycle,revision,payload,stamp))


def seed_election_clock(db,stamp,config):
    """최초 연결 이후 누락된 월별 선거와 개정별 예정 사건을 생성한다."""
    existing=db.execute('SELECT MIN(cycle_key) FROM elections WHERE cycle_key IS NOT NULL').fetchone()[0]
    upcoming=upcoming_schedule(stamp,config)
    end=datetime.fromtimestamp(upcoming['vote_start'],KST)
    start=existing or end.strftime('%Y-%m')
    year,month=map(int,start.split('-'))
    present={r[0] for r in db.execute('SELECT DISTINCT cycle_key FROM elections WHERE cycle_key IS NOT NULL')}
    for index in range(year*12+month-1,end.year*12+end.month):
        cycle=f'{index//12:04d}-{index%12+1:02d}'
        if cycle not in present:
            ensure_elections(db,stamp,config,monthly_schedule(index//12,index%12+1,config))
    rows=db.execute('SELECT cycle_key,revision,schedule_json FROM elections WHERE cycle_key IS NOT NULL GROUP BY cycle_key,revision').fetchall()
    with transaction(db) as cursor:
        for row in rows:
            schedule=json.loads(row['schedule_json'])
            for sequence,(phase,key) in enumerate(PHASES):
                cursor.execute('INSERT OR IGNORE INTO election_clock_events(cycle_key,revision,phase,sequence,due_at,payload) VALUES (?,?,?,?,?,?)',
                    (row['cycle_key'],row['revision'],phase,sequence,schedule[key],json.dumps(schedule)))
        cursor.execute("UPDATE election_clock_events SET effect_status='pending' WHERE phase IN ('result_due','inauguration_due') AND status='pending'")
        refresh_clock_scheduler(cursor)


def refresh_clock_scheduler(cursor):
    """마지막 처리 예정 시각과 다음 예정 시각을 기존 스케줄러에 기록한다."""
    last=cursor.execute("SELECT MAX(due_at) FROM election_clock_events WHERE status='done'").fetchone()[0]
    next_at=cursor.execute("SELECT MIN(due_at) FROM election_clock_events WHERE status='pending'").fetchone()[0]
    cursor.execute("INSERT INTO scheduler(task_name,last_run,next_run,interval_seconds,enabled) VALUES ('election.clock',?,?,NULL,1) ON CONFLICT(task_name) DO UPDATE SET last_run=excluded.last_run,next_run=excluded.next_run",(last,next_at))


def capture_outage_review(db,last_seen,stamp):
    """등록·투표 기간 전체가 중단 구간에 포함되면 자동 진행을 검토 대상으로 둔다."""
    count=0
    with transaction(db) as cursor:
        runoffs=cursor.execute("SELECT * FROM elections WHERE status='runoff' AND review_pending=0 AND runoff_end<=?",(stamp,)).fetchall()
        for row in runoffs:
            if last_seen is not None and last_seen<row['runoff_start']:
                reason='결선 투표 기간 전체 중단'
                cursor.execute('UPDATE elections SET review_pending=1,review_reason=? WHERE id=?',(reason,row['id']))
                news(cursor,f'runoff-review:{row["id"]}:{row["revision"]}',row['cycle_key'],row['revision'],
                    '⚠️ 결선 일정 관리자 검토',f'{row["name"]}\n{reason}\n`/선거 정보`에서 원래 결선 승인 또는 결선 시간 조정을 검토하세요.',stamp)
                audit_change(cursor,0,'결선 중단 검토 요청',f'선거 #{row["id"]} / {reason}')
                count+=1
        rows=cursor.execute('SELECT * FROM elections WHERE cycle_key IS NOT NULL AND review_pending=0 AND status NOT IN (\'finalized\',\'cancelled\',\'void\') GROUP BY cycle_key,revision').fetchall()
        for row in rows:
            missing=[]
            registration_gap=(last_seen is not None and last_seen<row['registration_start']) or (last_seen is None and row['created_at']>=row['registration_end'])
            voting_gap=(last_seen is not None and last_seen<row['vote_start']) or (last_seen is None and row['created_at']>=row['vote_end'])
            if registration_gap and stamp>=row['registration_end']:
                missing.append('후보 등록 기간 전체 중단')
            if voting_gap and stamp>=row['vote_end']:
                missing.append('투표 기간 전체 중단')
            if missing:
                reason=' · '.join(missing)
                cursor.execute('UPDATE elections SET review_pending=1,review_reason=? WHERE cycle_key=? AND revision=?',(reason,row['cycle_key'],row['revision']))
                news(cursor,f'review:{row["cycle_key"]}:{row["revision"]}',row['cycle_key'],row['revision'],'⚠️ 선거 일정 관리자 검토',f'{row["cycle_key"]} 정기 선거\n{reason}\n서버 소유자는 `/선거 정보`에서 원래 일정 유지 또는 투표 전 일정 조정을 검토해주세요.',stamp)
                audit_change(cursor,0,'선거 중단 검토 요청',f'{row["cycle_key"]} / {reason}')
                count+=1
    return count


def record_clock_heartbeat(db,stamp):
    """정상적으로 실행 중인 시각을 저장하며 과거 값을 단조 증가시킨다."""
    with transaction(db) as cursor:
        old=cursor.execute("SELECT value FROM settings WHERE key='election.clock.heartbeat'").fetchone()
        stamp=max(stamp,int(old[0]) if old else stamp)
        cursor.execute("INSERT INTO settings VALUES ('election.clock.heartbeat',?,'선거 처리기 마지막 정상 작동 시각') ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(stamp),))


def advance_election_clock(db,stamp,limit=100):
    """누락된 사건을 예정 시각 순서로 처리하고 공지를 같은 거래에 예약한다."""
    with transaction(db) as cursor:
        rows=cursor.execute("SELECT * FROM election_clock_events WHERE status='pending' AND due_at<=? ORDER BY due_at,sequence,id LIMIT ?",(stamp,limit)).fetchall()
        for event in rows:
            cycle,revision,phase=event['cycle_key'],event['revision'],event['phase']
            elections=cursor.execute('SELECT * FROM elections WHERE cycle_key=? AND revision=? ORDER BY id',(cycle,revision)).fetchall()
            if not elections or all(row['status'] in ('cancelled','void') for row in elections):
                cursor.execute("UPDATE election_clock_events SET status='superseded',effect_status='done',processed_at=? WHERE id=?",(stamp,event['id']))
                continue
            schedule=json.loads(event['payload'])
            cursor.execute('UPDATE elections SET clock_phase=? WHERE cycle_key=? AND revision=?',(phase,cycle,revision))
            states={'registration_open':'registration','campaign_open':'campaign','campaign_close':'quiet','vote_open':'voting','vote_close':'closed','result_due':'awaiting_count'}
            if phase in states:
                cursor.execute("UPDATE elections SET status=? WHERE cycle_key=? AND revision=? AND status NOT IN ('finalized','cancelled','void','runoff')",(states[phase],cycle,revision))
            title,body=None,None
            if phase=='notice':
                title='🗳️ 정기 선거 공고'
                body=f'{cycle} 대통령·부통령, 국회의장·국회부의장, 10개 지역 도지사 선거입니다.\n\n후보 등록: <t:{schedule["registration_start"]}:F> ~ <t:{schedule["registration_end"]}:F>\n투표: <t:{schedule["vote_start"]}:F> ~ <t:{schedule["vote_end"]}:F>\n\n`/선거 출마`에서 자격·등록비 분담·동의를 확인하세요.'
            elif phase=='campaign_open':
                candidates=cursor.execute('''SELECT c.*,e.election_type,e.department,p.name AS party_name FROM candidates c JOIN elections e ON e.id=c.election_id LEFT JOIN parties p ON p.id=c.party_id
                    WHERE e.cycle_key=? AND e.status NOT IN ('void','cancelled') AND c.registered_at<? AND (c.is_active=1 OR c.inactive_at>?)
                    ORDER BY e.id,c.candidate_number''',(cycle,event['due_at'],event['due_at'])).fetchall()
                snapshot=[dict(r) for r in candidates]
                cursor.execute('UPDATE election_clock_events SET payload=? WHERE id=?',(json.dumps({**schedule,'candidates':snapshot},ensure_ascii=False),event['id']))
                lines=[]
                for candidate in candidates:
                    region=f' · 지역 {candidate["department"]:02d}' if candidate['department'] else ''
                    ticket=f'<@{candidate["user_id"]}>'+(f' / <@{candidate["running_mate_id"]}>' if candidate['running_mate_id'] else '')
                    affiliation=escape_markdown(escape_mentions(candidate['party_name'] or '무소속'))
                    lines.append(f'{KINDS[candidate["election_type"]]}{region} · 기호 {candidate["candidate_number"]} · {affiliation} · {ticket}')
                chunks=['']
                for line in lines or ['등록된 후보가 없습니다.']:
                    if len(chunks[-1])+len(line)>3400:
                        chunks.append('')
                    chunks[-1]+=line+'\n'
                for index,chunk in enumerate(chunks):
                    news(cursor,f'clock:{event["id"]}:candidates:{index}',cycle,revision,f'🗳️ 최종 후보 명단 · {index+1}/{len(chunks)}',f'{cycle} 정기 선거\n{chunk}\n공식 선거운동은 <t:{schedule["campaign_end"]}:F>까지입니다.\n상세 공약은 `/선거 후보자`에서 확인하세요.',stamp)
            elif phase=='debate':
                title='🎙️ 후보 공약 발표·토론회 예정일'
                body=f'{cycle} 정기 선거 토론회 예정일입니다.\n세부 시작 시각·순서·발언 시간은 별도 공지합니다. 직접 음성과 텍스트 TTS는 지정된 같은 음성채널에서 진행합니다.'
            elif phase=='campaign_close':
                title='📢 공식 선거운동 종료'
                body=f'{cycle} 정기 선거의 선거운동이 종료되었습니다.\n홍보 채널의 메시지 전송을 중단하며, 이 선거에 연결된 유료 음성 광고를 정리합니다. 기간 외 선거운동은 선거법상 검토 대상입니다.'
            elif phase=='vote_open':
                title='🗳️ 정기 선거 투표 일정 시작'
                body=f'{cycle} 투표 예정 시간이 시작되었습니다.\n마감: <t:{schedule["vote_end"]}:F>\n시민권 경과일과 선거구는 실제 투표 시 별도로 검사합니다. 투표함의 서버 안내를 확인하세요.'
            elif phase=='vote_close':
                title='🔒 정기 선거 투표 종료'
                body=f'{cycle} 투표 시간이 종료되었습니다.\n이후 투표와 변경은 접수하지 않습니다. 개표 발표 예정: <t:{schedule["result"]}:F>'
            if title:
                if elections[0]['review_pending']:
                    body+='\n\n⚠️ 장기 중단 검토 중입니다. 실제 진행은 서버 소유자의 검토 결과를 따릅니다.'
                suffix=f':extension:{schedule["extension_id"]}' if schedule.get('extension_id') else ''
                news(cursor,f'clock:{event["id"]}'+suffix,cycle,revision,title,body,stamp)
            cursor.execute("UPDATE election_clock_events SET status='done',processed_at=? WHERE id=?",(stamp,event['id']))
            audit_change(cursor,0,'선거 일정 처리',f'{cycle} / 개정 {revision} / {phase} / 예정 {event["due_at"]}')
        refresh_clock_scheduler(cursor)
        return len(rows)


def permission_modes(db,stamp,enabled=True):
    """과거 복구 사건이 아닌 현재 유효한 일정으로 실제 채널 권한을 결정한다."""
    if not enabled:
        return None,None
    rows=db.execute("SELECT * FROM elections WHERE cycle_key IS NOT NULL AND review_pending=0 AND status NOT IN ('cancelled','void','finalized')").fetchall()
    voting=any(r['vote_start']<=stamp<r['vote_end'] or (r['runoff_start'] is not None and r['runoff_end'] is not None and r['runoff_start']<=stamp<r['runoff_end']) for r in rows)
    campaign=any(r['campaign_start']<=stamp<r['campaign_end'] for r in rows)
    return voting,campaign


def extend_voting(db,cycle,new_end,new_result,actor,stamp):
    """개표 전 투표의 표·명부·확인 토큰을 보존하고 마감과 후속 일정만 연장한다."""
    if type(new_end) is not int or type(new_result) is not int or not stamp<new_end<new_result:
        raise ValueError('현재 이후 투표 마감과 그 뒤의 개표 시각을 지정하세요.')
    with transaction(db) as cursor:
        rows=cursor.execute("SELECT * FROM elections WHERE cycle_key=? AND status NOT IN ('void','cancelled') ORDER BY id",(cycle,)).fetchall()
        if not rows or any(row['status'] in ('finalized','runoff') for row in rows):
            raise ValueError('개표 확정·결선 이전의 투표만 이 화면에서 연장할 수 있습니다.')
        if new_end<=max(row['vote_end'] for row in rows) or new_result>=min(row['term_end'] for row in rows):
            raise ValueError('기존 마감보다 연장하고 원래 임기 종료 전에 개표해야 합니다.')
        if cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='election_counts'").fetchone():
            if cursor.execute('SELECT 1 FROM election_counts c JOIN elections e ON e.id=c.election_id WHERE e.cycle_key=?',(cycle,)).fetchone():
                raise ValueError('이미 개표한 회차는 연장할 수 없습니다. 기록 보존 재선거를 이용하세요.')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_schedule_extensions(id INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_key TEXT NOT NULL,actor_id INTEGER NOT NULL,created_at INTEGER NOT NULL,
            previous_schedule TEXT NOT NULL,previous_events TEXT NOT NULL,new_vote_end INTEGER NOT NULL,new_result INTEGER NOT NULL)''')
        events=[dict(row) for row in cursor.execute('SELECT * FROM election_clock_events WHERE cycle_key=? ORDER BY id',(cycle,))]
        cursor.execute('INSERT INTO election_schedule_extensions(cycle_key,actor_id,created_at,previous_schedule,previous_events,new_vote_end,new_result) VALUES (?,?,?,?,?,?,?)',
            (cycle,actor,stamp,json.dumps([dict(row) for row in rows],ensure_ascii=False),json.dumps(events,ensure_ascii=False),new_end,new_result))
        ident=cursor.lastrowid
        for row in rows:
            schedule=json.loads(row['schedule_json'])
            start=max(row['term_start'],new_result)
            schedule.update(vote_end=new_end,result=new_result,term_start=start,extension_id=ident)
            encoded=json.dumps(schedule,ensure_ascii=False)
            cursor.execute('''UPDATE elections SET vote_end=?,result_at=?,term_start=?,schedule_json=?,review_pending=0,
                review_reason=NULL,status=CASE WHEN vote_start<=? THEN 'voting' ELSE status END WHERE id=?''',
                (new_end,new_result,start,encoded,stamp,row['id']))
            if cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='election_voting_rounds'").fetchone():
                cursor.execute('UPDATE election_voting_rounds SET ends_at=? WHERE election_id=? AND round_no=1 AND revision=?',(new_end,row['id'],row['revision']))
            if row['id']==rows[0]['id']:
                for phase,due in (('vote_close',new_end),('result_due',new_result),('inauguration_due',start)):
                    event=cursor.execute('SELECT id FROM election_clock_events WHERE cycle_key=? AND revision=? AND phase=?',(cycle,row['revision'],phase)).fetchone()
                    if event:
                        cursor.execute("UPDATE election_news_outbox SET status='superseded' WHERE (event_key=? OR event_key LIKE ?) AND status IN ('pending','sending','uncertain')",(f'clock:{event[0]}',f'clock:{event[0]}:extension:%'))
                    cursor.execute("UPDATE election_clock_events SET due_at=?,payload=?,status='pending',processed_at=NULL,effect_status=? WHERE cycle_key=? AND revision=? AND phase=?",
                        (due,encoded,'pending' if phase!='vote_close' else 'done',cycle,row['revision'],phase))
                cursor.execute("UPDATE election_clock_events SET payload=? WHERE cycle_key=? AND revision=? AND status='pending'",(encoded,cycle,row['revision']))
        news(cursor,f'voting-extension:{ident}',cycle,rows[0]['revision'],'🗳️ 투표 기간 연장',
            f'새 마감: <t:{new_end}:F>\n개표 발표: <t:{new_result}:F>\n기존 표·고정 선거구·후보·납부 원장을 유지합니다. 마감 전 투표 변경이 가능합니다.\n후보 등록·선거운동은 다시 열지 않습니다. 원래 임기 종료일은 유지합니다.',stamp)
        audit_change(cursor,actor,'선거 투표 기간 연장',f'{cycle} / 연장 #{ident} / 표·명부·개정 유지')
        refresh_clock_scheduler(cursor)
        return ident


def approve_original_schedule(db,cycle,actor,stamp):
    """소유자가 검토 후 원래 일정을 유지하기로 한 결정을 기록한다."""
    with transaction(db) as cursor:
        if cursor.execute('UPDATE elections SET review_pending=0,review_reason=NULL WHERE cycle_key=? AND review_pending=1',(cycle,)).rowcount==0:
            raise ValueError('검토 대기 중인 선거가 없습니다.')
        audit_change(cursor,actor,'선거 원래 일정 유지 승인',cycle)


def revise_schedule(db,cycle,schedule,actor,stamp):
    """투표 전 일정만 개정하고 기존 사건·후보·납부·원래 임기 종료일을 보존한다."""
    order=['registration_start','registration_end','debate','campaign_end','vote_start','vote_end','result']
    if any(type(schedule.get(key)) is not int for key in order) or not all(schedule[a]<schedule[b] for a,b in zip(order,order[1:])):
        raise ValueError('등록·토론·운동 종료·투표·개표의 순서를 확인하세요.')
    if schedule['vote_end']<=stamp:
        raise ValueError('투표 마감은 현재보다 뒤여야 합니다.')
    with transaction(db) as cursor:
        row=cursor.execute('SELECT * FROM elections WHERE cycle_key=? ORDER BY id LIMIT 1',(cycle,)).fetchone()
        if row is None:
            raise ValueError('정기 선거가 없습니다.')
        if cursor.execute('SELECT 1 FROM votes WHERE election_id IN (SELECT id FROM elections WHERE cycle_key=?) LIMIT 1',(cycle,)).fetchone():
            raise ValueError('이미 투표 기록이 있습니다. 기록 보존형 재선거 절차를 먼저 진행해야 합니다.')
        if cursor.execute("SELECT 1 FROM elections WHERE cycle_key=? AND status IN ('finalized','cancelled','void','runoff')",(cycle,)).fetchone():
            raise ValueError('이미 확정·취소·결선 처리된 선거는 이 화면에서 변경할 수 없습니다.')
        if schedule['result']>=row['term_end']:
            raise ValueError('개표는 원래 정규 임기 종료보다 빨라야 합니다.')
        original=json.loads(row['schedule_json'])
        updated={**original,**{key:schedule[key] for key in order}}
        updated.update(notice=updated['registration_start'],campaign_start=updated['registration_end'],term_start=max(original['term_start'],updated['result']),term_end=original['term_end'])
        revision=row['revision']+1
        cursor.execute("UPDATE election_clock_events SET status='superseded' WHERE cycle_key=? AND status='pending'",(cycle,))
        cursor.execute("UPDATE election_news_outbox SET status='superseded' WHERE cycle_key=? AND status IN ('pending','sending','uncertain')",(cycle,))
        cursor.execute('''UPDATE elections SET registration_start=?,registration_end=?,campaign_start=?,campaign_end=?,debate_at=?,
            vote_start=?,vote_end=?,early_vote_start=?,result_at=?,term_start=?,schedule_json=?,revision=?,review_pending=0,
            review_reason=NULL,status='scheduled',clock_phase='scheduled' WHERE cycle_key=?''',
            (updated['registration_start'],updated['registration_end'],updated['campaign_start'],updated['campaign_end'],updated['debate'],
             updated['vote_start'],updated['vote_end'],updated['vote_start'],updated['result'],updated['term_start'],json.dumps(updated),revision,cycle))
        for sequence,(phase,key) in enumerate(PHASES):
            cursor.execute('INSERT INTO election_clock_events(cycle_key,revision,phase,sequence,due_at,payload) VALUES (?,?,?,?,?,?)',
                (cycle,revision,phase,sequence,updated[key],json.dumps(updated)))
        cursor.execute("UPDATE election_clock_events SET effect_status='pending' WHERE cycle_key=? AND revision=? AND phase IN ('result_due','inauguration_due')",(cycle,revision))
        news(cursor,f'revision:{cycle}:{revision}',cycle,revision,'📅 정기 선거 일정 조정',f'{cycle} 선거 일정이 서버 소유자 검토로 조정되었습니다.\n등록: <t:{updated["registration_start"]}:F> ~ <t:{updated["registration_end"]}:F>\n투표: <t:{updated["vote_start"]}:F> ~ <t:{updated["vote_end"]}:F>\n기존 후보·공약·납부·사퇴 기록은 유지하며 원래 임기 종료일은 변경하지 않습니다.',stamp)
        audit_change(cursor,actor,'선거 일정 개정',f'{cycle} / {revision} / {updated}')
        refresh_clock_scheduler(cursor)
        return revision
