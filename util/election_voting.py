"""비공개 투표·확인 초안·선거구 고정을 기존 SQLite 원장에 연결한다."""

import json
import uuid

from util.db_utils import add_column
from util.economy import active_account
from util.election_residence import registered_region
from util.moderation import transaction


def migrate_voting(db):
    """기존 표를 보존하며 회차·찬반·명부·비공개 확인 상태만 확장한다."""
    with transaction(db) as cursor:
        add_column(cursor,'votes','round_no','INTEGER NOT NULL DEFAULT 1')
        add_column(cursor,'votes','support','INTEGER NOT NULL DEFAULT 1 CHECK(support IN (0,1))')
        index=cursor.execute("SELECT sql FROM sqlite_master WHERE name='unique_vote' AND type='index'").fetchone()
        if index and 'round_no' not in index[0]:
            cursor.execute('DROP INDEX unique_vote')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS unique_vote ON votes(election_id,voter_id,round_no)')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_roll_snapshots(cycle_key TEXT NOT NULL,revision INTEGER NOT NULL,
            frozen_at INTEGER NOT NULL,PRIMARY KEY(cycle_key,revision))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_voter_roll(cycle_key TEXT NOT NULL,revision INTEGER NOT NULL,
            voter_id INTEGER NOT NULL,department INTEGER NOT NULL,joined_at INTEGER NOT NULL,
            PRIMARY KEY(cycle_key,revision,voter_id))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_voting_rounds(election_id INTEGER NOT NULL REFERENCES elections(id),
            round_no INTEGER NOT NULL,revision INTEGER NOT NULL,starts_at INTEGER NOT NULL,ends_at INTEGER NOT NULL,
            mode TEXT NOT NULL,prepared_at INTEGER NOT NULL,PRIMARY KEY(election_id,round_no))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_ballot_options(election_id INTEGER NOT NULL,round_no INTEGER NOT NULL,
            candidate_id INTEGER NOT NULL REFERENCES candidates(id),position INTEGER NOT NULL,public_data TEXT NOT NULL,
            PRIMARY KEY(election_id,round_no,candidate_id))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_ballot_sessions(id TEXT PRIMARY KEY,election_id INTEGER NOT NULL,
            round_no INTEGER NOT NULL,voter_id INTEGER NOT NULL,created_at INTEGER NOT NULL,
            UNIQUE(election_id,round_no,voter_id))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_ballot_drafts(id TEXT PRIMARY KEY,election_id INTEGER NOT NULL,
            round_no INTEGER NOT NULL,voter_id INTEGER NOT NULL,candidate_id INTEGER,support INTEGER,
            status TEXT NOT NULL DEFAULT 'pending',created_at INTEGER NOT NULL,finished_at INTEGER,request_key TEXT NOT NULL UNIQUE)''')
        add_column(cursor,'election_ballot_sessions','revision','INTEGER NOT NULL DEFAULT 1')
        add_column(cursor,'election_ballot_drafts','revision','INTEGER NOT NULL DEFAULT 1')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_round_archives(election_id INTEGER NOT NULL,round_no INTEGER NOT NULL,
            revision INTEGER NOT NULL,public_snapshot TEXT NOT NULL,archived_at INTEGER NOT NULL,
            PRIMARY KEY(election_id,round_no,revision))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_ballot_panels(id INTEGER PRIMARY KEY AUTOINCREMENT,cycle_key TEXT NOT NULL,
            group_key TEXT NOT NULL,channel_id INTEGER,message_id INTEGER,fingerprint TEXT,state TEXT NOT NULL DEFAULT 'pending',
            attempt_at INTEGER,next_run INTEGER NOT NULL DEFAULT 0,error TEXT,UNIQUE(cycle_key,group_key))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_ballot_panel_history(panel_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,message_id INTEGER,changed_at INTEGER NOT NULL)''')
        tables={r[0] for r in cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'audit_log_outbox' in tables:
            for row in cursor.execute("SELECT event_key,payload FROM audit_log_outbox WHERE kind='command'").fetchall():
                try:
                    data=json.loads(row['payload'])
                except (ValueError,TypeError):
                    continue
                if not isinstance(data,dict):
                    continue
                if data.get('command')=='선거 투표':
                    data['arguments']='비밀투표 인자는 기록하지 않습니다.'
                    cursor.execute('UPDATE audit_log_outbox SET payload=? WHERE event_key=?',(json.dumps(data,ensure_ascii=False),row['event_key']))


def freeze_roll(cursor,election,stamp):
    """선거 시작 시점의 등록 거주지와 재적 기록을 개정별로 한 번 고정한다."""
    key=(election['cycle_key'],election['revision'])
    if cursor.execute('SELECT 1 FROM election_roll_snapshots WHERE cycle_key=? AND revision=?',key).fetchone():
        return
    start=election['vote_start']
    rows=cursor.execute('''SELECT c.user_id,c.joined_at FROM citizens c WHERE c.joined_at<=?
        AND EXISTS(SELECT 1 FROM economy_account_periods p WHERE p.user_id=c.user_id AND p.starts_at<=?
        AND (p.ends_at IS NULL OR p.ends_at>?))''',(start,start,start)).fetchall()
    for row in rows:
        cursor.execute('INSERT INTO election_voter_roll VALUES (?,?,?,?,?)',(*key,row['user_id'],registered_region(cursor,row['user_id'],start),row['joined_at']))
    cursor.execute('INSERT INTO election_roll_snapshots VALUES (?,?,?)',(*key,start))


def prepare_round(cursor,election,number,start,end,stamp,candidate_ids=None):
    """개표 회차의 후보 목록과 단독 후보 찬반 방식만 고정한다."""
    existing=cursor.execute('SELECT * FROM election_voting_rounds WHERE election_id=? AND round_no=?',(election['id'],number)).fetchone()
    if existing and existing['revision']==election['revision']:
        return
    if existing:
        if cursor.execute('SELECT 1 FROM votes WHERE election_id=? AND round_no=?',(election['id'],number)).fetchone():
            raise ValueError('투표 기록이 있는 회차의 명부를 다시 만들 수 없습니다.')
        old_options=[dict(r) for r in cursor.execute('SELECT * FROM election_ballot_options WHERE election_id=? AND round_no=?',(election['id'],number))]
        cursor.execute('INSERT OR IGNORE INTO election_round_archives VALUES (?,?,?,?,?)',(election['id'],number,existing['revision'],json.dumps({'round':dict(existing),'options':old_options}),stamp))
        cursor.execute('DELETE FROM election_ballot_options WHERE election_id=? AND round_no=?',(election['id'],number))
        cursor.execute('DELETE FROM election_voting_rounds WHERE election_id=? AND round_no=?',(election['id'],number))
    rows=cursor.execute('''SELECT c.*,p.name AS party_name FROM candidates c LEFT JOIN parties p ON p.id=c.party_id
        WHERE c.election_id=? AND c.protocol_version=1 AND c.registered_at<?
        AND (c.is_active=1 OR c.inactive_at>?) ORDER BY c.candidate_number''',(election['id'],start,start)).fetchall()
    if candidate_ids is not None:
        rows=[r for r in rows if r['id'] in candidate_ids]
        if len(rows)!=len(set(candidate_ids)):
            raise ValueError('결선 후보 목록이 유효하지 않습니다.')
    mode='approval' if len(rows)==1 else ('plurality' if rows else 'empty')
    cursor.execute('INSERT INTO election_voting_rounds VALUES (?,?,?,?,?,?,?)',(election['id'],number,election['revision'],start,end,mode,stamp))
    for position,row in enumerate(rows):
        data={key:row[key] for key in ('id','user_id','running_mate_id','candidate_number','party_name','pledges')}
        cursor.execute('INSERT INTO election_ballot_options VALUES (?,?,?,?,?)',(election['id'],number,row['id'],position,json.dumps(data,ensure_ascii=False)))


def prepare_voting(db,stamp):
    """도달한 정기 투표와 공개 패널 원장을 준비하되 지난 투표함을 새로 게시하지 않는다."""
    with transaction(db) as cursor:
        rows=cursor.execute("SELECT * FROM elections WHERE cycle_key IS NOT NULL AND vote_start<=? AND status NOT IN ('void','cancelled') ORDER BY vote_start,id",(stamp,)).fetchall()
        for election in rows:
            freeze_roll(cursor,election,stamp)
            prepare_round(cursor,election,1,election['vote_start'],election['vote_end'],stamp)
            group='governors' if election['election_type']=='governor' else 'national'
            cursor.execute('INSERT OR IGNORE INTO election_ballot_panels(cycle_key,group_key) VALUES (?,?)',(election['cycle_key'],group))
        cursor.execute("UPDATE election_ballot_drafts SET status='expired',candidate_id=NULL,support=NULL,finished_at=? WHERE status='pending' AND EXISTS(SELECT 1 FROM election_voting_rounds r WHERE r.election_id=election_ballot_drafts.election_id AND r.round_no=election_ballot_drafts.round_no AND r.ends_at<=?)",(stamp,stamp))


def prepare_runoff(db,election_id,candidate_ids,start,end,stamp):
    """후속 개표 처리기가 동률 후보만 별도 결선 회차로 연결할 수 있게 한다."""
    if type(start) is not int or type(end) is not int or start>=end or len(set(candidate_ids))<2:
        raise ValueError('결선 후보와 시간을 확인하세요.')
    with transaction(db) as cursor:
        election=cursor.execute('SELECT * FROM elections WHERE id=?',(election_id,)).fetchone()
        if election is None:
            raise ValueError('선거가 없습니다.')
        freeze_roll(cursor,election,stamp)
        prepare_round(cursor,election,2,start,end,stamp,candidate_ids)
        cursor.execute("UPDATE elections SET status='runoff',runoff_start=?,runoff_end=? WHERE id=?",(start,end,election_id))


def voting_context(cursor,election_id,round_no,user,stamp,config):
    """현재 시민·고정 선거구·경과일·기한·중단 검토·회차를 매번 재검사한다."""
    if not config['enabled']:
        raise ValueError('현재 선거 기능이 중지되어 있습니다.')
    active_account(cursor,user)
    election=cursor.execute('SELECT * FROM elections WHERE id=? AND cycle_key IS NOT NULL',(election_id,)).fetchone()
    ballot=cursor.execute('SELECT * FROM election_voting_rounds WHERE election_id=? AND round_no=?',(election_id,round_no)).fetchone()
    if election is None or ballot is None or ballot['revision']!=election['revision']:
        raise ValueError('현재 선거 회차를 확인하세요.')
    expected=2 if election['status']=='runoff' else 1
    if round_no!=expected or election['status'] in ('cancelled','void','finalized') or election['review_pending']:
        raise ValueError('현재 접수 중인 투표가 아니거나 관리자 검토 중입니다.')
    if not ballot['starts_at']<=stamp<ballot['ends_at']:
        raise ValueError('현재 투표 시간이 아닙니다. 마감 후 투표와 변경은 불가능합니다.')
    roll=cursor.execute('SELECT * FROM election_voter_roll WHERE cycle_key=? AND revision=? AND voter_id=?',(election['cycle_key'],election['revision'],user)).fetchone()
    if roll is None or stamp<roll['joined_at']+config['voter_min_citizenship_days']*86400:
        raise ValueError('선거 시작 명부와 시민 등록 후 투표권 경과일을 확인하세요.')
    if election['department'] is not None and roll['department']!=election['department']:
        raise ValueError('고정된 등록 거주지의 도지사 선거에만 투표할 수 있습니다.')
    return election,ballot,roll


def voter_contest(db,kind,user,stamp,config):
    """이동·거주지 변경 후에도 해당 선거의 고정 선거구를 명령어에 연결한다."""
    from util.election_candidates import ensure_elections
    cycle=ensure_elections(db,stamp,config)
    prepare_voting(db,stamp)
    active=db.execute('''SELECT e.* FROM elections e JOIN election_voting_rounds r ON r.election_id=e.id
        WHERE e.election_type=? AND r.round_no=CASE WHEN e.status='runoff' THEN 2 ELSE 1 END
        AND r.starts_at<=? AND r.ends_at>? AND e.status NOT IN ('finalized','void','cancelled') ORDER BY e.vote_start DESC,e.id''',(kind,stamp,stamp)).fetchall()
    for election in active:
        roll=db.execute('SELECT department FROM election_voter_roll WHERE cycle_key=? AND revision=? AND voter_id=?',(election['cycle_key'],election['revision'],user)).fetchone()
        if roll and (election['department'] is None or election['department']==roll[0]):
            return election
    row=db.execute('SELECT revision FROM elections WHERE cycle_key=? ORDER BY id LIMIT 1',(cycle,)).fetchone()
    roll=db.execute('SELECT department FROM election_voter_roll WHERE cycle_key=? AND revision=? AND voter_id=?',(cycle,row['revision'],user)).fetchone()
    if roll is None:
        raise ValueError('현재 투표 명부가 없습니다. 투표 일정과 시민 등록 상태를 확인하세요.')
    election=db.execute('SELECT * FROM elections WHERE cycle_key=? AND election_type=? AND COALESCE(department,0)=?',(cycle,kind,roll['department'] if kind=='governor' else 0)).fetchone()
    if election is None:
        raise ValueError('고정 선거구를 찾을 수 없습니다.')
    return election


def create_session(db,election_id,number,user,stamp,config):
    """비공개 후보 열람 화면에는 표 대신 본인 전용 무작위 세션만 저장한다."""
    with transaction(db) as cursor:
        election,ballot,roll=voting_context(cursor,election_id,number,user,stamp,config)
        row=cursor.execute('SELECT id,revision FROM election_ballot_sessions WHERE election_id=? AND round_no=? AND voter_id=?',(election_id,number,user)).fetchone()
        if row and row['revision']==election['revision']:
            return row[0]
        ident=uuid.uuid4().hex
        if row:
            cursor.execute('UPDATE election_ballot_sessions SET id=?,revision=?,created_at=? WHERE id=?',(ident,election['revision'],stamp,row['id']))
        else:
            cursor.execute('INSERT INTO election_ballot_sessions(id,election_id,round_no,voter_id,created_at,revision) VALUES (?,?,?,?,?,?)',(ident,election_id,number,user,stamp,election['revision']))
        return ident


def proposal(db,election_id,number,user,candidate,support,key,stamp,config):
    """최종 확인용 비공개 초안만 만들고 실제 투표 원장은 바꾸지 않는다."""
    if type(candidate) is not int or type(support) is not bool:
        raise ValueError('선택 내용을 확인하세요.')
    with transaction(db) as cursor:
        election,ballot,roll=voting_context(cursor,election_id,number,user,stamp,config)
        old=cursor.execute('SELECT * FROM election_ballot_drafts WHERE request_key=?',(key,)).fetchone()
        if old:
            if (old['voter_id'],old['election_id'],old['round_no'])!=(user,election_id,number):
                raise ValueError('본인의 확인 요청이 아닙니다.')
            return old['id']
        option=cursor.execute('SELECT 1 FROM election_ballot_options o JOIN candidates c ON c.id=o.candidate_id WHERE o.election_id=? AND o.round_no=? AND o.candidate_id=? AND c.is_active=1',(election_id,number,candidate)).fetchone()
        if not option or (ballot['mode']!='approval' and not support):
            raise ValueError('현재 선택할 수 있는 후보 또는 찬반 항목이 아닙니다.')
        cursor.execute("UPDATE election_ballot_drafts SET status='superseded',candidate_id=NULL,support=NULL,finished_at=? WHERE voter_id=? AND election_id=? AND round_no=? AND status='pending'",(stamp,user,election_id,number))
        ident=uuid.uuid4().hex
        cursor.execute('INSERT INTO election_ballot_drafts(id,election_id,round_no,voter_id,candidate_id,support,created_at,request_key,revision) VALUES (?,?,?,?,?,?,?,?,?)',(ident,election_id,number,user,candidate,int(support),stamp,key,election['revision']))
        return ident


def finish_vote(db,ident,user,confirm,stamp,config):
    """본인 최종 확인만 한 표로 갱신하고 완료된 초안의 선택 내용은 지운다."""
    with transaction(db) as cursor:
        row=cursor.execute('SELECT * FROM election_ballot_drafts WHERE id=?',(ident,)).fetchone()
        if row is None or row['voter_id']!=user:
            raise ValueError('본인의 투표 확인 화면이 아닙니다.')
        if row['status']=='cast':
            return 'already_cast'
        if row['status']=='cancelled':
            return 'cancelled'
        if row['status']!='pending':
            raise ValueError('새 확인 화면에서 진행하세요.')
        if not confirm:
            cursor.execute("UPDATE election_ballot_drafts SET status='cancelled',candidate_id=NULL,support=NULL,finished_at=? WHERE id=?",(stamp,ident))
            return 'cancelled'
        election,ballot,roll=voting_context(cursor,row['election_id'],row['round_no'],user,stamp,config)
        if row['revision']!=election['revision']:
            raise ValueError('일정이 개정되었습니다. 새 투표 화면을 이용하세요.')
        if not cursor.execute('SELECT 1 FROM election_ballot_options o JOIN candidates c ON c.id=o.candidate_id WHERE o.candidate_id=? AND o.election_id=? AND o.round_no=? AND c.is_active=1',(row['candidate_id'],row['election_id'],row['round_no'])).fetchone() or (not row['support'] and ballot['mode']!='approval'):
            raise ValueError('선택한 후보의 자격이 변경되었습니다. 다시 확인하세요.')
        cursor.execute('''INSERT INTO votes(election_id,voter_id,candidate_id,department,is_early_vote,voted_at,round_no,support)
            VALUES (?,?,?,?,0,?,?,?) ON CONFLICT(election_id,voter_id,round_no) DO UPDATE SET
            candidate_id=excluded.candidate_id,department=excluded.department,is_early_vote=0,voted_at=excluded.voted_at,support=excluded.support''',
            (row['election_id'],user,row['candidate_id'],roll['department'],stamp,row['round_no'],row['support']))
        cursor.execute("UPDATE election_ballot_drafts SET status='cast',candidate_id=NULL,support=NULL,finished_at=? WHERE id=?",(stamp,ident))
        return 'cast'
