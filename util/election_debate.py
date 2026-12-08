"""동일 발언 기회·개별 동의·텍스트 발언 원문을 선거 원장에 보존한다."""

from util.moderation import transaction,audit_change
from util.election_runtime import news


def migrate_debate(db):
    """기존 선거·후보·재산을 보존하며 토론 일정과 참여 선택만 추가한다."""
    with transaction(db) as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_debates(id INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_key TEXT NOT NULL UNIQUE,voice_id INTEGER NOT NULL,starts_at INTEGER NOT NULL,ends_at INTEGER NOT NULL,
            speaking_seconds INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'planned',created_by INTEGER NOT NULL,created_at INTEGER NOT NULL)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_debate_slots(id INTEGER PRIMARY KEY AUTOINCREMENT,
            debate_id INTEGER NOT NULL REFERENCES election_debates(id),candidate_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
            position INTEGER NOT NULL,starts_at INTEGER NOT NULL,ends_at INTEGER NOT NULL,mode TEXT NOT NULL DEFAULT 'unanswered',
            consent_at INTEGER,UNIQUE(debate_id,user_id),UNIQUE(debate_id,position))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_debate_speeches(id INTEGER PRIMARY KEY AUTOINCREMENT,
            slot_id INTEGER NOT NULL REFERENCES election_debate_slots(id),user_id INTEGER NOT NULL,content TEXT NOT NULL,
            request_key TEXT NOT NULL UNIQUE,created_at INTEGER NOT NULL,bridge_job_id INTEGER,
            status TEXT NOT NULL DEFAULT 'pending',error TEXT)''')


def plan_debate(db,cycle,voice,start,seconds,actor,stamp):
    """소유자가 정한 시작·공통 발언 시간으로 전체 후보의 동일한 슬롯을 예약한다."""
    if type(start) is not int or start<=stamp or type(seconds) is not int or not 1<=seconds<=2**31-1:
        raise ValueError('현재 이후 시작 시각과 양수 정수의 공통 발언 시간을 입력하세요.')
    with transaction(db) as cursor:
        existing=cursor.execute('SELECT * FROM election_debates WHERE cycle_key=?',(cycle,)).fetchone()
        if existing:
            raise ValueError('이 선거의 토론 일정은 이미 확정되었습니다. 일정 변경은 운영 검토를 통해 처리하세요.')
        elections=cursor.execute("SELECT * FROM elections WHERE cycle_key=? AND status NOT IN ('cancelled','void') ORDER BY CASE election_type WHEN 'president' THEN 0 WHEN 'parliament' THEN 1 ELSE 2 END,department,id",(cycle,)).fetchall()
        if not elections or any(e['review_pending'] for e in elections):
            raise ValueError('해당 선거가 없거나 중단 검토 중입니다.')
        if stamp<max(e['registration_end'] for e in elections):
            raise ValueError('최종 후보 등록 마감 이후에 토론 순서를 확정하세요.')
        debate_day=elections[0]['debate_at']
        if not debate_day<=start<debate_day+86400:
            raise ValueError('저장된 공식 토론회 날짜(KST) 안에 시작을 지정하세요.')
        participants=[]
        for election in elections:
            candidates=cursor.execute('SELECT * FROM candidates WHERE election_id=? AND is_active=1 AND protocol_version=1 ORDER BY candidate_number',(election['id'],)).fetchall()
            for candidate in candidates:
                for user in (candidate['user_id'],candidate['running_mate_id']):
                    if user is not None:
                        participants.append((candidate['id'],user))
        if not participants:
            raise ValueError('토론에 초대할 등록 후보자가 없습니다.')
        end=start+seconds*len(participants)
        if end>min(e['campaign_end'] for e in elections):
            raise ValueError('전체 후보의 동일한 발언 시간이 선거운동 종료를 넘습니다.')
        cursor.execute('INSERT INTO election_debates(cycle_key,voice_id,starts_at,ends_at,speaking_seconds,created_by,created_at) VALUES (?,?,?,?,?,?,?)',
            (cycle,voice,start,end,seconds,actor,stamp))
        ident=cursor.lastrowid
        lines=[]
        for position,(candidate,user) in enumerate(participants):
            begins=start+position*seconds
            cursor.execute('INSERT INTO election_debate_slots(debate_id,candidate_id,user_id,position,starts_at,ends_at) VALUES (?,?,?,?,?,?)',
                (ident,candidate,user,position,begins,begins+seconds))
            lines.append(f'{position+1}. <@{user}> · <t:{begins}:t> ~ <t:{begins+seconds}:t>')
        chunks=['']
        for line in lines:
            if len(chunks[-1])+len(line)>2700:
                chunks.append('')
            chunks[-1]+=line+'\n'
        for index,chunk in enumerate(chunks):
            news(cursor,f'debate-plan:{ident}:{index}',cycle,elections[0]['revision'],'🎙️ 공식 토론회 순서',
                f'<#{voice}> · <t:{start}:F>\n모든 후보에게 {seconds}초씩 동일하게 배정합니다.\n'+chunk+
                '\n직접 음성은 각자 동의 후 같은 음성채널에서 진행합니다. 텍스트는 ORBIT TTS로 송출합니다. 음성 수신·녹음·복제는 하지 않습니다.\n`/선거 정보`에서 참여 방식을 선택하세요. 불참으로 후보 자격을 박탈하지 않습니다.',stamp)
        audit_change(cursor,actor,'공식 토론회 일정 확정',f'토론 #{ident} / {len(participants)}명 / 공통 {seconds}초')
        return ident


def choose_mode(db,cycle,user,mode,stamp):
    """각 후보가 본인의 직접 음성 동의 또는 텍스트 참여를 독립적으로 선택한다."""
    if mode not in ('voice','text'):
        raise ValueError('직접 음성 또는 텍스트 참여를 선택하세요.')
    with transaction(db) as cursor:
        slot=cursor.execute('''SELECT s.*,d.status AS debate_status FROM election_debate_slots s JOIN election_debates d ON d.id=s.debate_id
            JOIN candidates c ON c.id=s.candidate_id WHERE d.cycle_key=? AND s.user_id=? AND c.is_active=1''',(cycle,user)).fetchone()
        if slot is None or slot['ends_at']<=stamp or slot['debate_status']=='ended':
            raise ValueError('참여 가능한 본인 토론 발언 일정이 없습니다.')
        cursor.execute('UPDATE election_debate_slots SET mode=?,consent_at=? WHERE id=?',(mode,stamp,slot['id']))
        audit_change(cursor,user,'토론 참여 방식 선택',f'슬롯 #{slot["id"]} / {mode}')
        return slot['id']


def advance_debates(db,stamp):
    """지난 일정은 현재 시각으로 복원하고 종료된 음성을 다시 예약하지 않는다."""
    with transaction(db) as cursor:
        rows=cursor.execute("SELECT * FROM election_debates WHERE status!='ended'").fetchall()
        for debate in rows:
            status='ended' if stamp>=debate['ends_at'] else 'active' if stamp>=debate['starts_at'] else 'planned'
            if status==debate['status']:
                continue
            cursor.execute('UPDATE election_debates SET status=? WHERE id=?',(status,debate['id']))
            election=cursor.execute('SELECT revision FROM elections WHERE cycle_key=? ORDER BY id LIMIT 1',(debate['cycle_key'],)).fetchone()
            if election:
                news(cursor,f'debate-state:{debate["id"]}:{status}',debate['cycle_key'],election[0],
                    '🎙️ 공식 토론회 '+('예정 시간 종료' if status=='ended' else '시작'),
                    f'<#{debate["voice_id"]}>\n기록된 동일 발언 순서와 개별 음성/텍스트 동의에 따라 진행합니다.\n불참은 후보 자격 박탈 사유가 아닙니다.',stamp)


def enqueue_speech(db,cycle,user,text,key,stamp):
    """본인에게 배정된 현재 텍스트 발언 원문만 원자적으로 예약한다."""
    from util.economy import active_account
    text=text.strip()
    if not 1<=len(text)<=3000:
        raise ValueError('발언 내용은 1~3,000자로 입력하세요.')
    with transaction(db) as cursor:
        active_account(cursor,user)
        old=cursor.execute('SELECT id FROM election_debate_speeches WHERE request_key=?',(key,)).fetchone()
        if old:
            return old[0]
        slot=cursor.execute('''SELECT s.* FROM election_debate_slots s JOIN election_debates d ON d.id=s.debate_id
            JOIN candidates c ON c.id=s.candidate_id JOIN elections e ON e.id=c.election_id WHERE d.cycle_key=?
            AND s.user_id=? AND s.mode='text' AND s.starts_at<=? AND s.ends_at>? AND c.is_active=1
            AND e.review_pending=0 AND e.status NOT IN ('void','cancelled','finalized','runoff')''',(cycle,user,stamp,stamp)).fetchone()
        if slot is None:
            raise ValueError('본인의 현재 발언 시간에 텍스트 참여를 선택해야 합니다.')
        if cursor.execute("SELECT 1 FROM election_debate_speeches WHERE slot_id=? AND status='pending'",(slot['id'],)).fetchone():
            raise ValueError('이미 연동 대기 중인 본인 발언이 있습니다.')
        cursor.execute('INSERT INTO election_debate_speeches(slot_id,user_id,content,request_key,created_at) VALUES (?,?,?,?,?)',
            (slot['id'],user,text,key,stamp))
        ident=cursor.lastrowid
        audit_change(cursor,user,'토론 텍스트 발언 예약',f'발언 #{ident} / 슬롯 #{slot["id"]}')
        return ident
