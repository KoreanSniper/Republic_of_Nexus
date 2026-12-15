"""비밀투표를 읽지 않는 화이트리스트 SQL로 이벤트·선거 상태 변화를 기록한다."""

from util.log_store import BITS, exists


def install_sources(db):
    """사용자 원문 대신 ID·단계·숫자만 같은 트랜잭션의 통합 로그에 기록한다."""
    definitions = [
        ('event_join','irregular_event_members','INSERT','1',
         "'event-member:'||NEW.event_id||':'||NEW.user_id||':'||NEW.revision", "'이벤트 참가'",'NEW.updated_at','NEW.user_id','NEW.event_id',
         "json_object('이벤트 ID',NEW.event_id,'참가',NEW.joined)"),
        ('event_member_change','irregular_event_members','UPDATE','NEW.joined<>OLD.joined',
         "'event-member:'||NEW.event_id||':'||NEW.user_id||':'||NEW.revision", "CASE WHEN NEW.joined=1 THEN '이벤트 참가' ELSE '이벤트 참가 취소' END",'NEW.updated_at','NEW.user_id','NEW.event_id',
         "json_object('이벤트 ID',NEW.event_id,'참가',NEW.joined)"),
        ('event_closed','irregular_events','UPDATE',"NEW.status='CLOSED' AND OLD.status<>'CLOSED'",
         "'event-close:'||NEW.id||':'||NEW.revision","'이벤트 접수 종료'",'NEW.deadline','NULL','NEW.id',
         "json_object('이벤트 ID',NEW.id,'상태',NEW.status)"),
        ('candidate_create','nexus_president_candidates','INSERT','1',
         "'candidate:'||NEW.id||':'||NEW.status","'선거 후보자 등록'",'NEW.created_at','NEW.user_id','NEW.id',
         "json_object('선거 ID',NEW.election_id,'후보 기호',NEW.number,'상태',NEW.status)"),
        ('candidate_status','nexus_president_candidates','UPDATE','NEW.status<>OLD.status',
         "'candidate:'||NEW.id||':'||NEW.status","'선거 후보자 상태 변경'","CAST(strftime('%s','now') AS INTEGER)",'NULL','NEW.id',
         "json_object('선거 ID',NEW.election_id,'이전 상태',OLD.status,'현재 상태',NEW.status)"),
        ('election_create','nexus_president_elections','INSERT','1',
         "'election:'||NEW.id||':phase:'||NEW.revision","'선거 개설'",'NEW.created_at','NULL','NEW.id',
         "json_object('단계',NEW.phase,'시작',NEW.starts_at,'종료',NEW.ends_at)"),
        ('election_phase','nexus_president_elections','UPDATE','NEW.phase<>OLD.phase OR NEW.active<>OLD.active',
         "'election:'||NEW.id||':phase:'||NEW.revision","'선거 단계 변경'","CAST(strftime('%s','now') AS INTEGER)",'NULL','NEW.id',
         "json_object('이전 단계',OLD.phase,'현재 단계',NEW.phase,'진행 중',NEW.active,'결과',NEW.outcome,'유효표',json_extract(NEW.result_json,'$.valid'),'투표율',json_extract(NEW.result_json,'$.turnout'),'득표 집계',json_extract(NEW.result_json,'$.counts'),'당선 후보',json_extract(NEW.result_json,'$.winner'))"),
        ('election_transition','nexus_president_transitions','INSERT','1',
         "'election-transition:'||NEW.election_id||':'||NEW.phase","'선거 단계 정산·개표'",'NEW.processed_at','NULL','NEW.election_id',
         "json_object('처리 단계',NEW.phase,'예정 시각',NEW.due_at)"),
        ('election_term','nexus_president_terms','INSERT','1',
         "'election-term:'||NEW.id","'당선인 임기 확정'",'NEW.starts_at','NULL','NEW.user_id',
         "json_object('선거 ID',NEW.election_id,'임기 시작',NEW.starts_at,'임기 종료',NEW.ends_at)"),
    ]
    with db:
        for name,table,operation,condition,key,title,stamp,actor,target,detail in definitions:
            if not exists(db.cursor(),table):
                continue
            channel='NEW.channel_id' if table=='irregular_events' else '(SELECT channel_id FROM irregular_events WHERE id=NEW.event_id)' if table=='irregular_event_members' else 'NULL'
            db.execute(f'''CREATE TRIGGER IF NOT EXISTS system_log_{name} AFTER {operation} ON {table}
                WHEN {condition} BEGIN INSERT OR IGNORE INTO system_log_entries
                (event_key,categories,occurred_at,title,actor_id,target_id,channel_id,details,result)
                VALUES ({key},{BITS['event']},{stamp},{title},{actor},{target},{channel},{detail},'기록'); END''')


def import_current(db):
    """과거 이력이 없는 자료는 현재 상태임을 표시하고 비밀투표 표는 접근하지 않는다."""
    specifications = [
        ('irregular_event_members',"'event-member:'||event_id||':'||user_id||':'||revision",'updated_at','user_id','event_id',
         "CASE WHEN joined=1 THEN '이벤트 참가' ELSE '이벤트 참가 취소' END","json_object('기존 기록',1,'참가',joined)"),
        ('nexus_president_candidates',"'candidate:'||id||':'||status",'created_at','user_id','id',
         "'후보자 기존 상태'","json_object('기존 기록',1,'선거 ID',election_id,'후보 기호',number,'상태',status)"),
        ('nexus_president_elections',"'election:'||id||':phase:'||revision",'created_at','NULL','id',
         "'선거 기존 상태'","json_object('기존 기록',1,'단계',phase,'결과',outcome)"),
        ('nexus_president_transitions',"'election-transition:'||election_id||':'||phase",'processed_at','NULL','election_id',
         "'선거 단계 정산·개표'","json_object('처리 단계',phase,'예정 시각',due_at)"),
        ('nexus_president_terms',"'election-term:'||id",'starts_at','NULL','user_id',
         "'당선인 임기 확정'","json_object('선거 ID',election_id,'임기 시작',starts_at,'임기 종료',ends_at)"),
    ]
    with db:
        for table,key,stamp,actor,target,title,details in specifications:
            if not exists(db.cursor(),table):
                continue
            saved = db.execute('SELECT last_row FROM system_log_imports WHERE source=?',(table,)).fetchone()
            rows = db.execute(f'SELECT rowid FROM {table} WHERE rowid>? ORDER BY rowid LIMIT 300',(saved[0] if saved else 0,)).fetchall()
            if not rows:
                continue
            upper = rows[-1][0]
            db.execute(f'''INSERT OR IGNORE INTO system_log_entries(event_key,categories,occurred_at,title,actor_id,target_id,details,result)
                SELECT {key},{BITS['event']},{stamp},{title},{actor},{target},{details},'기존 기록'
                FROM {table} WHERE rowid>? AND rowid<=?''',(saved[0] if saved else 0,upper))
            db.execute('INSERT INTO system_log_imports VALUES (?,?) ON CONFLICT(source) DO UPDATE SET last_row=excluded.last_row',(table,upper))
