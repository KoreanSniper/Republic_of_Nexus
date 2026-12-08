"""기존 선거·후보 원장에 러닝메이트·공약·납부자별 반환을 연결한다."""

from datetime import datetime
import json

from util.db_utils import add_column
from util.economy import KST,active_account,move_money,prior_request,save_request
from util.moderation import transaction,audit_change
from util.civic_runtime import has_active_prison_sentence
from util.election_schedule import KINDS,upcoming_schedule
from util.parties import membership
from util.election_residence import registered_region

OFFICES={'president':('president','vice_president'),'parliament':('speaker','deputy_speaker'),'governor':('governor',)}


def migrate_candidates(db):
    """기존 선거와 후보를 삭제하지 않고 새 등록·반환·동의 기록을 추가한다."""
    with transaction(db) as cursor:
        for name,definition in dict(cycle_key='TEXT',registration_start='INTEGER',registration_end='INTEGER',campaign_end='INTEGER',
            debate_at='INTEGER',result_at='INTEGER',term_start='INTEGER',term_end='INTEGER',winner_candidate_id='INTEGER REFERENCES candidates(id)',
            finalized_at='INTEGER',schedule_json='TEXT').items():
            add_column(cursor,'elections',name,definition)
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS regular_contest_once ON elections(cycle_key,election_type,COALESCE(department,0)) WHERE cycle_key IS NOT NULL')
        for name,definition in dict(running_mate_id='INTEGER REFERENCES citizens(user_id)',candidate_status="TEXT NOT NULL DEFAULT 'registered'",
            pledge_updated_day='TEXT',ineligibility_reason='TEXT',inactive_at='INTEGER',protocol_version='INTEGER NOT NULL DEFAULT 0').items():
            add_column(cursor,'candidates',name,definition)
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS active_party_candidate ON candidates(election_id,party_id) WHERE party_id IS NOT NULL AND is_active=1 AND protocol_version=1')
        old_index=cursor.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='unique_candidate'").fetchone()
        if old_index and 'WHERE' not in old_index[0].upper():
            cursor.execute('DROP INDEX unique_candidate')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS unique_candidate ON candidates(election_id,user_id) WHERE is_active=1')
        for name in ('election_cycle','election_office'):
            add_column(cursor,'officials',name,'TEXT')
        cursor.execute('''CREATE TABLE IF NOT EXISTS candidate_requests(id INTEGER PRIMARY KEY AUTOINCREMENT,
            election_id INTEGER NOT NULL REFERENCES elections(id),actor_id INTEGER NOT NULL REFERENCES citizens(user_id),
            partner_id INTEGER REFERENCES citizens(user_id),actor_fee INTEGER NOT NULL CHECK(actor_fee>=0),
            total_fee INTEGER NOT NULL CHECK(total_fee>=0),party_id INTEGER REFERENCES parties(id),pledges TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',candidate_id INTEGER REFERENCES candidates(id),created_at INTEGER NOT NULL,
            decided_at INTEGER,request_key TEXT NOT NULL UNIQUE)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_participants(cycle_key TEXT NOT NULL,user_id INTEGER NOT NULL,
            candidate_id INTEGER NOT NULL REFERENCES candidates(id),PRIMARY KEY(cycle_key,user_id))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS candidate_fee_payments(candidate_id INTEGER NOT NULL REFERENCES candidates(id),
            user_id INTEGER NOT NULL REFERENCES citizens(user_id),amount INTEGER NOT NULL CHECK(amount>=0),paid_at INTEGER NOT NULL,
            refunded_tenths INTEGER,paid_refund INTEGER,refunded_at INTEGER,PRIMARY KEY(candidate_id,user_id))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_refund_fractions(user_id INTEGER PRIMARY KEY REFERENCES citizens(user_id),
            tenths INTEGER NOT NULL DEFAULT 0 CHECK(tenths BETWEEN 0 AND 9))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_pledge_history(id INTEGER PRIMARY KEY AUTOINCREMENT,
            candidate_id INTEGER NOT NULL REFERENCES candidates(id),author_id INTEGER NOT NULL,content TEXT NOT NULL,
            created_at INTEGER NOT NULL,request_key TEXT NOT NULL UNIQUE)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_candidacy_bans(id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,starts_at INTEGER NOT NULL,ends_at INTEGER NOT NULL,reason TEXT NOT NULL,
            source_key TEXT NOT NULL UNIQUE,revoked_at INTEGER)''')
        add_column(cursor,'mailbox_messages','candidate_request_id','INTEGER REFERENCES candidate_requests(id)')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS candidate_mail_once ON mailbox_messages(candidate_request_id,recipient_id) WHERE candidate_request_id IS NOT NULL')


def ensure_elections(db,stamp,config,schedule=None):
    """다음 정기 선거의 열두 선거구를 한 번 만들고 확정된 일정을 보존한다."""
    schedule=upcoming_schedule(stamp,config) if schedule is None else schedule
    cycle=datetime.fromtimestamp(schedule['vote_start'],KST).strftime('%Y-%m')
    with transaction(db) as cursor:
        for kind in KINDS:
            for region in (range(1,11) if kind=='governor' else [None]):
                cursor.execute('''INSERT OR IGNORE INTO elections(name,election_type,department,campaign_start,early_vote_start,
                    vote_start,vote_end,created_at,cycle_key,registration_start,registration_end,campaign_end,debate_at,
                    result_at,term_start,term_end,schedule_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (f'{cycle} {KINDS[kind]}'+(f' · {region:02d}' if region else ''),kind,region,schedule['campaign_start'],schedule['vote_start'],
                    schedule['vote_start'],schedule['vote_end'],stamp,cycle,schedule['registration_start'],schedule['registration_end'],
                    schedule['campaign_end'],schedule['debate'],schedule['result'],schedule['term_start'],schedule['term_end'],json.dumps(schedule)))
    return cycle


def contest(cursor,ident):
    """신규 선거 절차가 연결된 선거만 반환한다."""
    row=cursor.execute('SELECT * FROM elections WHERE id=? AND cycle_key IS NOT NULL',(ident,)).fetchone()
    if row is None:
        raise ValueError('연결된 선거가 없습니다.')
    return row


def select_contest(db,kind,user,stamp,config,purpose='registration'):
    """도지사는 방문지가 아닌 등록 거주지의 선거를 선택한다."""
    if kind not in KINDS:
        raise ValueError('알 수 없는 선거 유형입니다.')
    cycle=ensure_elections(db,stamp,config)
    account=active_account(db.cursor(),user)
    region=registered_region(db.cursor(),user) if kind=='governor' else 0
    if purpose=='active' and db.execute("SELECT 1 FROM pragma_table_info('elections') WHERE name='runoff_end'").fetchone():
        active=db.execute('''SELECT e.* FROM elections e WHERE e.election_type=? AND e.status='runoff'
            AND e.runoff_end>? AND (e.department IS NULL OR e.department=? OR EXISTS(
            SELECT 1 FROM candidates c WHERE c.election_id=e.id AND c.is_active=1 AND (c.user_id=? OR c.running_mate_id=?)))
            ORDER BY e.vote_start DESC,e.id DESC LIMIT 1''',(kind,stamp,region,user,user)).fetchone()
        if active:
            return active
    if db.execute("SELECT 1 FROM pragma_table_info('elections') WHERE name='contest_kind'").fetchone():
        deadline='COALESCE(runoff_end,vote_end)' if purpose=='active' else 'campaign_end'
        special=db.execute(f'''SELECT * FROM elections WHERE election_type=? AND COALESCE(department,0)=?
            AND contest_kind IN ('by_election','rerun') AND registration_start<=? AND {deadline}>?
            AND status NOT IN ('finalized','void','cancelled') ORDER BY vote_start,id LIMIT 1''',(kind,region,stamp,stamp)).fetchone()
        if special:
            return special
    row=db.execute('SELECT * FROM elections WHERE cycle_key=? AND election_type=? AND COALESCE(department,0)=?',
        (cycle,kind,registered_region(db.cursor(),user) if kind=='governor' else 0)).fetchone()
    if row is None:
        raise ValueError('해당 지역의 선거를 찾을 수 없습니다.')
    return row


def registration_open(row,stamp):
    """저장된 등록 시작·마감 시각으로 신규 신청과 최종 동의 기한을 검사한다."""
    if row['status'] in ('cancelled','finalized','void') or not row['registration_start']<=stamp<row['registration_end']:
        raise ValueError('현재 후보 등록 기간이 아닙니다. `/선거 일정`을 확인하세요.')


def candidate_eligible(cursor,user,election,office,stamp,config):
    """시민권 경과·형기·출마 제한·연임·지역·동일 선거 중복을 검사한다."""
    account=active_account(cursor,user)
    if stamp<account['joined_at']+config['candidate_min_citizenship_days']*86400:
        raise ValueError(f"시민 등록 후 {config['candidate_min_citizenship_days']}일이 지나야 출마할 수 있습니다.")
    if has_active_prison_sentence(cursor,user,stamp):
        raise ValueError('유효한 감옥 형기가 있는 시민은 출마할 수 없습니다.')
    if cursor.execute('SELECT 1 FROM election_candidacy_bans WHERE user_id=? AND starts_at<=? AND ends_at>? AND revoked_at IS NULL',(user,stamp,stamp)).fetchone():
        raise ValueError('현재 선거법상 출마 제한 기간입니다.')
    if election['election_type']=='governor' and registered_region(cursor,user)!=election['department']:
        raise ValueError('등록 거주지의 도지사 선거에만 출마할 수 있습니다.')
    if cursor.execute('SELECT 1 FROM election_participants WHERE cycle_key=? AND user_id=?',(election['cycle_key'],user)).fetchone():
        raise ValueError('같은 정기 선거에서 여러 직책에 출마할 수 없습니다.')
    if 'contest_kind' in election.keys() and election['contest_kind']!='by_election':
        cycle=election['regular_cycle'] or election['cycle_key'][:7]
        other=cursor.execute('''SELECT 1 FROM candidates c JOIN elections e ON e.id=c.election_id
            WHERE c.is_active=1 AND c.election_id!=? AND (c.user_id=? OR c.running_mate_id=?)
            AND e.contest_kind!='by_election' AND COALESCE(e.regular_cycle,SUBSTR(e.cycle_key,1,7))=?
            AND e.status NOT IN ('void','cancelled')''',(election['id'],user,user,cycle)).fetchone()
        if other:
            raise ValueError('같은 정기 주기의 다른 직책 후보는 이 재선거에 중복 출마할 수 없습니다.')
    year,month=map(int,election['cycle_key'][:7].split('-'))
    index=year*12+month-1
    limit=config['maximum_consecutive_terms']
    previous=[f'{(index-offset)//12:04d}-{(index-offset)%12+1:02d}' for offset in range(1,limit+1)]
    terms={r[0] for r in cursor.execute('SELECT DISTINCT election_cycle FROM officials WHERE user_id=? AND election_office=?',(user,office))}
    if all(cycle in terms for cycle in previous):
        raise ValueError('동일 직책의 연속 재임 제한에 도달했습니다. 정규 임기를 한 번 건너뛰어야 합니다.')
    return account


def ticket_party(cursor,actor,partner):
    """러닝메이트의 정당이 같거나 두 사람 모두 무소속인지 확인한다."""
    current=membership(cursor,actor)
    if partner is not None:
        other=membership(cursor,partner)
        if (current['id'] if current else None)!=(other['id'] if other else None):
            raise ValueError('러닝메이트는 같은 정당 소속이거나 두 사람 모두 무소속이어야 합니다.')
    return current['id'] if current else None


def validate_ticket(cursor,election,actor,partner,stamp,config):
    """대표·러닝메이트 자격과 정당별 한 조 제한을 최종 검사한다."""
    if (election['election_type']=='governor')!=(partner is None) or partner==actor:
        raise ValueError('선거 유형에 맞는 러닝메이트를 선택하세요.')
    candidate_eligible(cursor,actor,election,OFFICES[election['election_type']][0],stamp,config)
    if partner is not None:
        candidate_eligible(cursor,partner,election,OFFICES[election['election_type']][1],stamp,config)
    party_id=ticket_party(cursor,actor,partner)
    if party_id is not None and cursor.execute('SELECT 1 FROM candidates WHERE election_id=? AND party_id=? AND is_active=1',(election['id'],party_id)).fetchone():
        raise ValueError('해당 정당은 이 선거구에 이미 후보를 등록했습니다.')
    return party_id


def propose_candidate(db,election_id,actor,partner,actor_fee,pledges,key,stamp,config):
    """양측 분담금과 공동 공약을 동의 요청으로 저장하고 아직 결제하지 않는다."""
    if type(actor_fee) is not int or actor_fee<0:
        raise ValueError('본인 분담금은 0 이상의 정수 Nex로 입력하세요.')
    pledges=pledges.strip()
    if len(pledges)>3000:
        raise ValueError('공약은 3,000자 이하로 입력하세요.')
    with transaction(db) as cursor:
        previous=cursor.execute('SELECT * FROM candidate_requests WHERE request_key=?',(key,)).fetchone()
        if previous:
            if (previous['actor_id'],previous['election_id'],previous['partner_id'],previous['actor_fee'],previous['pledges'])!=(actor,election_id,partner,actor_fee,pledges):
                raise ValueError('동일 요청 ID가 다른 후보 등록에 사용되었습니다.')
            return previous['id']
        election=contest(cursor,election_id)
        registration_open(election,stamp)
        party_id=validate_ticket(cursor,election,actor,partner,stamp,config)
        fee=config['fees'][election['election_type']]
        if actor_fee>fee or (partner is None and actor_fee!=fee):
            raise ValueError('본인 분담금은 등록비 이하여야 하며 단독 후보는 전액을 납부해야 합니다.')
        ident=cursor.execute('INSERT INTO candidate_requests(election_id,actor_id,partner_id,actor_fee,total_fee,party_id,pledges,created_at,request_key) VALUES (?,?,?,?,?,?,?,?,?)',
            (election_id,actor,partner,actor_fee,fee,party_id,pledges,stamp,key)).lastrowid
        for user in {actor,partner}-{None}:
            cursor.execute("INSERT INTO mailbox_messages(recipient_id,kind,payload,created_at,candidate_request_id) VALUES (?,'candidate_request',?,?,?)",
                (user,json.dumps({'request_id':ident}),stamp,ident))
        audit_change(cursor,actor,'후보 등록 동의 요청',f'#{ident} / 선거 {election_id} / 분담 {actor_fee}+{fee-actor_fee}')
        return ident


def decide_candidate(db,ident,user,accept,stamp,config):
    """마지막 동의 시 두 계좌 결제와 한 조 등록을 단일 트랜잭션으로 처리한다."""
    with transaction(db) as cursor:
        row=cursor.execute('SELECT * FROM candidate_requests WHERE id=?',(ident,)).fetchone()
        if row is None or user not in (row['actor_id'],row['partner_id']):
            raise ValueError('본인의 후보 동의 요청이 아닙니다.')
        if row['status']!='pending':
            return row['status']
        if row['partner_id'] is not None and user!=row['partner_id'] and accept:
            raise ValueError('러닝메이트의 동의가 필요합니다. 본인은 신청 시 이미 동의했습니다.')
        if not accept:
            cursor.execute("UPDATE candidate_requests SET status='rejected',decided_at=? WHERE id=?",(stamp,ident))
            audit_change(cursor,user,'후보 등록 거절',f'#{ident}')
            return 'rejected'
        election=contest(cursor,row['election_id'])
        registration_open(election,stamp)
        party_id=validate_ticket(cursor,election,row['actor_id'],row['partner_id'],stamp,config)
        if party_id!=row['party_id']:
            raise ValueError('동의 요청 후 소속 정당이 변경되었습니다. 다시 신청하세요.')
        number=cursor.execute('SELECT COALESCE(MAX(candidate_number),0)+1 FROM candidates WHERE election_id=?',(election['id'],)).fetchone()[0]
        candidate=cursor.execute('INSERT INTO candidates(election_id,user_id,party_id,candidate_number,department,pledges,registered_at,running_mate_id,protocol_version) VALUES (?,?,?,?,?,?,?,?,1)',
            (election['id'],row['actor_id'],party_id,number,election['department'],row['pledges'],stamp,row['partner_id'])).lastrowid
        payments=[(row['actor_id'],row['actor_fee'])]
        if row['partner_id'] is not None:
            payments.append((row['partner_id'],row['total_fee']-row['actor_fee']))
        for payer,amount in payments:
            cursor.execute('INSERT INTO election_participants VALUES (?,?,?)',(election['cycle_key'],payer,candidate))
            move_money(cursor,f'user:{payer}','sink',amount,'election_registration',f'candidate:{ident}:fee:{payer}',stamp,election['name'])
            cursor.execute('INSERT INTO candidate_fee_payments(candidate_id,user_id,amount,paid_at) VALUES (?,?,?,?)',(candidate,payer,amount,stamp))
        if row['pledges']:
            cursor.execute('INSERT INTO election_pledge_history(candidate_id,author_id,content,created_at,request_key) VALUES (?,?,?,?,?)',(candidate,row['actor_id'],row['pledges'],stamp,f'candidate:{ident}:initial-pledge'))
        cursor.execute("UPDATE candidate_requests SET status='accepted',candidate_id=?,decided_at=? WHERE id=?",(candidate,stamp,ident))
        audit_change(cursor,user,'후보 등록 확정',f'후보 #{candidate} / 선거 {election["id"]} / 기호 {number}')
        return 'accepted'


def own_candidate(cursor,election_id,user):
    """본인이 주후보 또는 러닝메이트인 유효한 후보 조를 반환한다."""
    row=cursor.execute('SELECT * FROM candidates WHERE election_id=? AND (user_id=? OR running_mate_id=?) AND is_active=1 AND protocol_version=1',(election_id,user,user)).fetchone()
    if row is None:
        raise ValueError('해당 선거에 등록된 본인 후보가 없습니다.')
    return row


def stop_candidate(cursor,candidate_id,status,reason,actor,stamp):
    """조 전체를 사퇴·자격 상실 처리하고 납부·공약·과거 등록 이력은 보존한다."""
    row=cursor.execute('SELECT * FROM candidates WHERE id=?',(candidate_id,)).fetchone()
    if row is None or not row['is_active']:
        return False
    cursor.execute('UPDATE candidates SET is_active=0,candidate_status=?,ineligibility_reason=?,inactive_at=? WHERE id=?',(status,reason,stamp,candidate_id))
    cursor.execute('DELETE FROM election_participants WHERE candidate_id=?',(candidate_id,))
    audit_change(cursor,actor,'후보 조 자격 종료',f'#{candidate_id} / {status} / {reason}')
    return True


def withdraw_candidate(db,election_id,user,key,stamp,candidate_id):
    """한 명의 사퇴로 조 전체를 취소하고 등록비 반환 대상에서 제외한다."""
    with transaction(db) as cursor:
        parameters={'election':election_id,'candidate':candidate_id}
        old=prior_request(cursor,key,'candidate-withdraw',user,parameters)
        if old is not None:
            return old
        election=contest(cursor,election_id)
        deadline=election['runoff_end'] if 'runoff_end' in election.keys() and election['status']=='runoff' else election['vote_end']
        if stamp>=deadline or election['status'] in ('finalized','cancelled','void'):
            raise ValueError('투표가 종료된 선거에서는 사퇴할 수 없습니다.')
        row=own_candidate(cursor,election_id,user)
        if row['id']!=candidate_id:
            raise ValueError('이전 후보의 사퇴 화면입니다. 새 화면에서 확인하세요.')
        if election['status']=='runoff' and not cursor.execute('SELECT 1 FROM election_ballot_options WHERE election_id=? AND round_no=2 AND candidate_id=?',(election_id,row['id'])).fetchone():
            raise ValueError('현재 결선에 진출한 후보만 사퇴할 수 있습니다.')
        stop_candidate(cursor,row['id'],'withdrawn','본인 또는 러닝메이트 사퇴',user,stamp)
        result={'candidate_id':row['id']}
        save_request(cursor,key,'candidate-withdraw',user,parameters,result,stamp)
        return result


def set_pledges(db,election_id,user,content,key,stamp):
    """최초 공약 제출과 한국 날짜당 한 번의 실제 수정을 구분하여 보관한다."""
    content=content.strip()
    if not 1<=len(content)<=3000:
        raise ValueError('공약은 1~3,000자로 입력하세요.')
    with transaction(db) as cursor:
        old=prior_request(cursor,key,'candidate-pledge',user,{'election':election_id,'content':content})
        if old is not None:
            return old
        election=contest(cursor,election_id)
        if stamp<election['registration_start'] or stamp>=election['campaign_end'] or election['status'] in ('finalized','cancelled','void'):
            raise ValueError('공약 제출·수정 기간이 아닙니다.')
        row=own_candidate(cursor,election_id,user)
        day=datetime.fromtimestamp(stamp,KST).strftime('%Y-%m-%d')
        changed=bool((row['pledges'] or '').strip()) and content!=row['pledges']
        if changed and row['pledge_updated_day']==day:
            raise ValueError('이 후보 조는 오늘 이미 공약을 제출·수정했습니다. KST 기준 하루 한 번 가능합니다.')
        if content!=row['pledges']:
            cursor.execute('UPDATE candidates SET pledges=?,pledge_updated_day=? WHERE id=?',(content,day if changed else row['pledge_updated_day'],row['id']))
            cursor.execute('INSERT INTO election_pledge_history(candidate_id,author_id,content,created_at,request_key) VALUES (?,?,?,?,?)',(row['id'],user,content,stamp,key))
        result={'candidate_id':row['id']}
        save_request(cursor,key,'candidate-pledge',user,{'election':election_id,'content':content},result,stamp)
        audit_change(cursor,user,'선거 공동 공약 수정',f'후보 #{row["id"]} / {day}')
        return result


def reconcile_candidates(db,stamp):
    """마감된 동의와 공약 미제출·시민 자격 상실을 중복 없이 복구한다."""
    changed=0
    with transaction(db) as cursor:
        cursor.execute("UPDATE candidate_requests SET status='expired',decided_at=? WHERE status='pending' AND election_id IN (SELECT id FROM elections WHERE registration_end<=?)",(stamp,stamp))
        has_runoff=cursor.execute("SELECT 1 FROM pragma_table_info('elections') WHERE name='runoff_end'").fetchone()
        deadline='COALESCE(e.runoff_end,e.vote_end)' if has_runoff else 'e.vote_end'
        runoff_filter=''
        if has_runoff and cursor.execute("SELECT 1 FROM sqlite_master WHERE name='election_ballot_options' AND type='table'").fetchone():
            runoff_filter=" AND (e.status!='runoff' OR EXISTS(SELECT 1 FROM election_ballot_options o WHERE o.election_id=e.id AND o.round_no=2 AND o.candidate_id=c.id))"
        rows=cursor.execute(f'SELECT c.*,e.election_type,e.campaign_end,{deadline} AS vote_deadline FROM candidates c JOIN elections e ON e.id=c.election_id WHERE c.is_active=1 AND c.protocol_version=1 AND e.finalized_at IS NULL AND e.status NOT IN (\'cancelled\',\'void\')'+runoff_filter).fetchall()
        for row in rows:
            if not (row['pledges'] or '').strip() and stamp>=row['campaign_end']:
                changed+=stop_candidate(cursor,row['id'],'no_pledge','선거운동 종료까지 공약 미제출',0,row['campaign_end'])
                continue
            if stamp>=row['vote_deadline']:
                continue
            for user in (row['user_id'],row['running_mate_id']):
                if user is None:
                    continue
                account=cursor.execute('SELECT is_active,department FROM citizens WHERE user_id=?',(user,)).fetchone()
                current=membership(cursor,user)
                party_id=current['id'] if current else None
                banned=cursor.execute('SELECT 1 FROM election_candidacy_bans WHERE user_id=? AND starts_at<=? AND ends_at>? AND revoked_at IS NULL',(user,stamp,stamp)).fetchone()
                wrong_region=account and row['election_type']=='governor' and registered_region(cursor,user)!=row['department']
                if not account or not account['is_active'] or wrong_region or party_id!=row['party_id'] or has_active_prison_sentence(cursor,user,stamp) or banned:
                    changed+=stop_candidate(cursor,row['id'],'disqualified','시민권·거주지·정당·형기·출마 제한 자격 상실',0,stamp)
                    break
    return changed


def refund_registration_fees(db,election_id,stamp):
    """최종 확정된 선거에서 실제 납부자별 비율과 소수분을 한 번만 신규 발행한다."""
    with transaction(db) as cursor:
        election=contest(cursor,election_id)
        if election['status']!='finalized' or election['finalized_at'] is None:
            raise ValueError('결선을 포함한 최종 결과 확정 이후에만 반환할 수 있습니다.')
        rows=cursor.execute('SELECT f.*,c.candidate_status,c.is_active FROM candidate_fee_payments f JOIN candidates c ON c.id=f.candidate_id WHERE c.election_id=? AND f.refunded_at IS NULL ORDER BY f.candidate_id,f.user_id',(election_id,)).fetchall()
        total=0
        for row in rows:
            ratio=(10 if row['candidate_id']==election['winner_candidate_id'] else 5) if row['candidate_status'] in ('registered','winner','loser') else 0
            earned=row['amount']*ratio
            cursor.execute('INSERT OR IGNORE INTO election_refund_fractions(user_id) VALUES (?)',(row['user_id'],))
            carry=cursor.execute('SELECT tenths FROM election_refund_fractions WHERE user_id=?',(row['user_id'],)).fetchone()[0]
            paid,remainder=divmod(carry+earned,10)
            move_money(cursor,'mint',f'user:{row["user_id"]}',paid,'election_fee_refund',f'candidate:{row["candidate_id"]}:refund:{row["user_id"]}',stamp,election['name'])
            cursor.execute('UPDATE election_refund_fractions SET tenths=? WHERE user_id=?',(remainder,row['user_id']))
            cursor.execute('UPDATE candidate_fee_payments SET refunded_tenths=?,paid_refund=?,refunded_at=? WHERE candidate_id=? AND user_id=?',(earned,paid,stamp,row['candidate_id'],row['user_id']))
            total+=paid
        if rows:
            audit_change(cursor,0,'후보 등록비 반환',f'선거 {election_id} / {len(rows)}건 / {total} Nex 발행')
        return total
