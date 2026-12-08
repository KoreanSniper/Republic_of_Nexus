"""마감된 선거의 집계·결선·추첨과 공직 임기를 보존형 원장으로 처리한다."""

import json
import random

from util.db_utils import add_column
from util.moderation import transaction, audit_change
from util.election_candidates import OFFICES
from util.election_runtime import news
from util.election_voting import freeze_roll, prepare_round

OFFICE_NAMES = {'president':'대통령', 'vice_president':'부통령', 'speaker':'국회의장',
    'deputy_speaker':'국회부의장', 'governor':'도지사'}


def migrate_results(db):
    """기존 개표·공직 이력을 보존하며 회차별 확정과 임기 사건을 추가한다."""
    with transaction(db) as cursor:
        for name, definition in dict(round_no='INTEGER NOT NULL DEFAULT 1', revision='INTEGER NOT NULL DEFAULT 1').items():
            add_column(cursor, 'election_results', name, definition)
        for name, definition in dict(contest_kind="TEXT NOT NULL DEFAULT 'regular'", regular_cycle='TEXT',
                source_election_id='INTEGER REFERENCES elections(id)').items():
            add_column(cursor, 'elections', name, definition)
        for name, definition in dict(election_id='INTEGER REFERENCES elections(id)',
                scheduled_term_end='INTEGER', ended_reason='TEXT', ended_at='INTEGER').items():
            add_column(cursor, 'officials', name, definition)
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_counts(election_id INTEGER NOT NULL,
            round_no INTEGER NOT NULL, revision INTEGER NOT NULL, outcome TEXT NOT NULL,
            winner_candidate_id INTEGER, summary TEXT NOT NULL, counted_at INTEGER NOT NULL,
            PRIMARY KEY(election_id,round_no,revision))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_office_transitions(election_id INTEGER PRIMARY KEY,
            due_at INTEGER NOT NULL, processed_at INTEGER, status TEXT NOT NULL DEFAULT 'pending')''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_role_sync(user_id INTEGER NOT NULL, role_id INTEGER NOT NULL,
            desired INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'pending',
            next_run INTEGER NOT NULL DEFAULT 0, error TEXT, PRIMARY KEY(user_id,role_id))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_office_events(id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_key TEXT NOT NULL UNIQUE, event_type TEXT NOT NULL, user_id INTEGER, office TEXT,
            department INTEGER, effective_at INTEGER NOT NULL, details TEXT NOT NULL)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_acting_officials(office TEXT PRIMARY KEY,
            user_id INTEGER, source_official_id INTEGER, starts_at INTEGER NOT NULL, ends_at INTEGER)''')
        add_column(cursor,'election_acting_officials','role_id','INTEGER')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS elected_official_once ON officials(election_id,election_office) WHERE election_id IS NOT NULL')
        cursor.execute('CREATE INDEX IF NOT EXISTS elected_official_time ON officials(term_start,term_end,election_office)')
        cursor.execute('UPDATE officials SET scheduled_term_end=term_end WHERE scheduled_term_end IS NULL AND term_end IS NOT NULL')
        for office,label in OFFICE_NAMES.items():
            cursor.execute('UPDATE officials SET election_office=? WHERE election_office IS NULL AND position=?',(office,label))


def office_event(cursor, key, kind, user, office, region, stamp, details):
    """공직 변동을 고유 사건으로 저장하고 국가 역사와 운영 원장에 연결한다."""
    cursor.execute('''INSERT OR IGNORE INTO election_office_events(event_key,event_type,user_id,office,
        department,effective_at,details) VALUES (?,?,?,?,?,?,?)''', (key,kind,user,office,region,stamp,details))
    if cursor.rowcount:
        cursor.execute('''INSERT INTO history(event_type,title,description,department,related_id,created_at)
            VALUES (?,?,?,?,?,?)''', ('election',kind,details,region,user,stamp))
        audit_change(cursor,0,kind,details)


def eligible_at(cursor, election, user, stamp, minimum_days):
    """투표 시점의 고정 명부·선거구·시민 경과일과 당시 재적 기간을 검사한다."""
    roll=cursor.execute('SELECT * FROM election_voter_roll WHERE cycle_key=? AND revision=? AND voter_id=?',
        (election['cycle_key'],election['revision'],user)).fetchone()
    return bool(roll and roll['joined_at']+minimum_days*86400<=stamp
        and (election['department'] is None or roll['department']==election['department'])
        and cursor.execute('''SELECT 1 FROM economy_account_periods WHERE user_id=? AND starts_at<=?
            AND (ends_at IS NULL OR ends_at>?)''',(user,stamp,stamp)).fetchone())


def count_round(cursor, election, number, stamp, config):
    """마감 이후에만 회차를 집계하며 개별 투표 선택을 공개 원장에 남기지 않는다."""
    prior=cursor.execute('SELECT * FROM election_counts WHERE election_id=? AND round_no=? AND revision=?',
        (election['id'],number,election['revision'])).fetchone()
    if prior:
        return dict(prior)
    ballot=cursor.execute('SELECT * FROM election_voting_rounds WHERE election_id=? AND round_no=?',
        (election['id'],number)).fetchone()
    if ballot is None or ballot['revision']!=election['revision'] or stamp<ballot['ends_at']:
        raise ValueError('마감된 현재 회차만 개표할 수 있습니다.')
    options=cursor.execute('''SELECT o.*,c.candidate_number,c.is_active,c.inactive_at FROM election_ballot_options o
        JOIN candidates c ON c.id=o.candidate_id WHERE o.election_id=? AND o.round_no=? ORDER BY o.position''',
        (election['id'],number)).fetchall()
    valid={r['candidate_id']:r for r in options if r['is_active'] or (r['inactive_at'] is not None and r['inactive_at']>ballot['ends_at'])}
    totals={ident:0 for ident in valid}
    voters=0
    yes=no=0
    for vote in cursor.execute('SELECT * FROM votes WHERE election_id=? AND round_no=?',(election['id'],number)).fetchall():
        if not ballot['starts_at']<=vote['voted_at']<ballot['ends_at']:
            continue
        if not eligible_at(cursor,election,vote['voter_id'],vote['voted_at'],config['voter_min_citizenship_days']):
            continue
        if vote['candidate_id'] not in valid or (ballot['mode']!='approval' and not vote['support']):
            continue
        voters+=1
        if vote['support']:
            totals[vote['candidate_id']]+=1
            yes+=1
        else:
            no+=1
    electors=cursor.execute('''SELECT COUNT(*) FROM election_voter_roll WHERE cycle_key=? AND revision=?
        AND joined_at+?<=? AND (? IS NULL OR department=?)''',
        (election['cycle_key'],election['revision'],config['voter_min_citizenship_days']*86400,ballot['ends_at'],election['department'],election['department'])).fetchone()[0]
    winner=None
    tied=[]
    if voters==0 or not valid:
        outcome='vacant'
    elif ballot['mode']=='approval':
        winner=next(iter(valid)) if yes>voters/2 else None
        outcome='elected' if winner else 'vacant'
    else:
        most=max(totals.values())
        tied=[ident for ident,value in totals.items() if value==most]
        if len(tied)==1:
            winner=tied[0]
            outcome='elected'
        elif number==1:
            outcome='runoff'
        else:
            winner=random.choice(tied)
            outcome='lottery'
    summary=dict(election_id=election['id'],round_no=number,mode=ballot['mode'],valid_votes=voters,
        eligible_voters=electors,turnout=(voters/electors*100 if electors else 0),yes=yes,no=no,
        tied=tied if len(tied)>1 else [],winner=winner,outcome=outcome,candidates=[])
    for option in options:
        ident=option['candidate_id']
        count=totals.get(ident,0)
        percentage=count/voters*100 if voters else 0
        summary['candidates'].append(dict(id=ident,number=option['candidate_number'],public=json.loads(option['public_data']),
            valid=ident in valid,votes=count,percentage=percentage))
        cursor.execute('''INSERT INTO election_results(election_id,candidate_id,department,vote_count,
            vote_percentage,is_winner,counted_at,round_no,revision) VALUES (?,?,?,?,?,?,?,?,?)''',
            (election['id'],ident,election['department'],count,percentage,int(winner==ident),stamp,number,election['revision']))
    encoded=json.dumps(summary,ensure_ascii=False)
    cursor.execute('INSERT INTO election_counts VALUES (?,?,?,?,?,?,?)',
        (election['id'],number,election['revision'],outcome,winner,encoded,stamp))
    audit_change(cursor,0,'선거 회차 개표',f'선거 #{election["id"]} / {number}회차 / {outcome} / 유효표 {voters}')
    return dict(election_id=election['id'],round_no=number,revision=election['revision'],outcome=outcome,
        winner_candidate_id=winner,summary=encoded,counted_at=stamp)


def announce_count(cursor, election, result, stamp):
    """확정된 집계만 길이 제한을 지켜 국가 공지 대기열에 한 번 예약한다."""
    data=json.loads(result['summary'])
    winner=data['winner']
    status={'elected':'당선 확정','vacant':'공석','runoff':'동률 · 결선 진행','lottery':'결선 동률 · 추첨 당선 확정'}[result['outcome']]
    lines=[f'{election["name"]} · {data["round_no"]}회차 · **{status}**',
        f'유효투표 {data["valid_votes"]:,}표 / 선거인 {data["eligible_voters"]:,}명 · 투표율 {data["turnout"]:.2f}%']
    for candidate in data['candidates']:
        public=candidate['public']
        ticket=f'<@{public["user_id"]}>'+(f' / <@{public["running_mate_id"]}>' if public['running_mate_id'] else '')
        lines.append(f'기호 {candidate["number"]} · {ticket} · {candidate["votes"]:,}표 ({candidate["percentage"]:.2f}%)'
            +(' · 당선' if candidate['id']==winner else '')+(' · 자격 상실로 무효' if not candidate['valid'] else ''))
    if data['mode']=='approval':
        lines.append(f'찬성 {data["yes"]:,}표 · 반대 {data["no"]:,}표 · 찬성 과반수 기준')
    if result['outcome']=='lottery':
        lines.append('추첨 대상 후보 ID: '+', '.join(map(str,data['tied']))+f' / 확정 후보 ID: {winner} · 재추첨 불가')
    chunks=['']
    for line in lines:
        if len(chunks[-1])+len(line)>3300:
            chunks.append('')
        chunks[-1]+=line+'\n'
    for index,chunk in enumerate(chunks):
        news(cursor,f'count:{election["id"]}:{election["revision"]}:{data["round_no"]}:{index}',
            election['cycle_key'],election['revision'],f'🗳️ 개표 결과 · {index+1}/{len(chunks)}',chunk,stamp)


def settle_contest(db, ident, stamp, config):
    """정기 발표 또는 결선 마감 후 한 번만 집계·결선 생성·최종 확정을 처리한다."""
    with transaction(db) as cursor:
        election=cursor.execute('SELECT * FROM elections WHERE id=?',(ident,)).fetchone()
        if not election or election['review_pending'] or election['status'] in ('void','cancelled','finalized'):
            return False
        number=2 if election['status']=='runoff' else 1
        due=election['runoff_end'] if number==2 else election['result_at']
        if stamp<due:
            return False
        freeze_roll(cursor,election,stamp)
        if number==1:
            prepare_round(cursor,election,1,election['vote_start'],election['vote_end'],stamp)
        result=count_round(cursor,election,number,stamp,config)
        announce_count(cursor,election,result,stamp)
        if result['outcome']=='runoff':
            tied=json.loads(result['summary'])['tied']
            start=due
            end=start+config['schedule']['runoff_hours']*3600
            prepare_round(cursor,election,2,start,end,stamp,tied)
            review=int(stamp>=end)
            cursor.execute("UPDATE elections SET status='runoff',runoff_start=?,runoff_end=?,review_pending=?,review_reason=? WHERE id=?",
                (start,end,review,'결선 투표 기간 전체 중단' if review else None,ident))
            news(cursor,f'runoff:{ident}:{election["revision"]}',election['cycle_key'],election['revision'],'🗳️ 결선투표 안내',
                f'{election["name"]}\n최다 득표 동률 후보만 결선에 진출합니다.\n<t:{start}:F> ~ <t:{end}:F>\n'
                '추가 선거운동은 허용하지 않습니다. 해당 직책의 기존 공직자는 최종 확정까지 임시 연임합니다.'
                +('\n⚠️ 결선 전체 중단으로 소유자 일정 검토가 필요합니다.' if review else ''),stamp)
        else:
            winner=result['winner_candidate_id']
            candidate=cursor.execute('SELECT user_id FROM candidates WHERE id=?',(winner,)).fetchone() if winner else None
            cursor.execute("UPDATE elections SET status='finalized',winner_candidate_id=?,winner_id=?,finalized_at=? WHERE id=?",
                (winner,candidate[0] if candidate else None,due,ident))
            cursor.execute("UPDATE candidates SET candidate_status=CASE WHEN id=? THEN 'winner' ELSE 'loser' END WHERE election_id=? AND candidate_status='registered'",(winner,ident))
            transition=max(election['term_start'],due)
            cursor.execute('INSERT OR IGNORE INTO election_office_transitions(election_id,due_at) VALUES (?,?)',(ident,transition))
            office_event(cursor,f'final:{ident}:{election["revision"]}','선거 결과 확정',candidate[0] if candidate else None,
                election['election_type'],election['department'],due,f'{election["name"]} / {result["outcome"]} / 당선 후보 {winner}')
        return True


def role_for(config, office, region):
    """공개 선거 설정의 직책 역할 ID를 읽으며 미설정은 자동 생성하지 않는다."""
    value=config['roles']['governors'].get(str(region),'') if office=='governor' else config['roles'].get(office,'')
    return int(value) if str(value).isdigit() and int(value)>0 else None


def role_desire(cursor, user, role, desired):
    """역할 변경 의도를 영구 저장하며 같은 상태의 완료 건은 다시 실행하지 않는다."""
    if not role:
        return
    cursor.execute('''INSERT INTO election_role_sync(user_id,role_id,desired) VALUES (?,?,?)
        ON CONFLICT(user_id,role_id) DO UPDATE SET desired=excluded.desired,version=version+1,
        status='pending',next_run=0,error=NULL WHERE election_role_sync.desired!=excluded.desired''',(user,role,int(desired)))


def end_official(cursor, official, stamp, reason):
    """공직 종료 시각을 보존하고 해당 직책의 역할 제거만 예약한다."""
    cursor.execute('UPDATE officials SET is_active=0,ended_at=?,ended_reason=?,term_end=? WHERE id=? AND is_active=1',
        (stamp,reason,stamp,official['id']))
    if cursor.rowcount:
        role_desire(cursor,official['user_id'],official['role_id'],False)
        office_event(cursor,f'office-end:{official["id"]}','공직 종료',official['user_id'],official['election_office'],
            official['department'],stamp,f'{official["position"]} / {official["user_id"]} / {reason}')


def install_terms(db, stamp, config):
    """도달한 취임을 시간순 처리하고 결선 직책의 임시 연임과 공석을 구분한다."""
    with transaction(db) as cursor:
        transitions=cursor.execute('''SELECT t.due_at,e.* FROM election_office_transitions t JOIN elections e ON e.id=t.election_id
            WHERE t.status='pending' AND t.due_at<=? AND e.status='finalized' AND e.review_pending=0 ORDER BY t.due_at,e.id''',(stamp,)).fetchall()
        for election in transitions:
            due=election['due_at']
            winner=cursor.execute('SELECT * FROM candidates WHERE id=?',(election['winner_candidate_id'],)).fetchone()
            users=(winner['user_id'],winner['running_mate_id']) if winner else ()
            for index,office in enumerate(OFFICES[election['election_type']]):
                incumbents=cursor.execute('''SELECT * FROM officials WHERE is_active=1 AND election_office=?
                    AND COALESCE(department,0)=?''',(office,election['department'] or 0)).fetchall()
                for old in incumbents:
                    end_official(cursor,old,due,'다음 선거 임기 전환')
                if winner is None or due>=election['term_end']:
                    continue
                user=users[index]
                other=cursor.execute('SELECT * FROM officials WHERE is_active=1 AND user_id=? AND election_office IS NOT NULL',(user,)).fetchall()
                for old in other:
                    end_official(cursor,old,due,'새 선출직 취임에 따른 겸임 해소')
                role=role_for(config,office,election['department'])
                cursor.execute('''INSERT OR IGNORE INTO officials(user_id,position,department,role_id,salary,term_start,term_end,
                    election_cycle,election_office,election_id,scheduled_term_end) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                    (user,OFFICE_NAMES[office],election['department'],role,config['daily_salaries'][office],due,election['term_end'],
                    election['regular_cycle'] or election['cycle_key'],office,election['id'],election['term_end']))
                role_desire(cursor,user,role,True)
                office_event(cursor,f'office-start:{election["id"]}:{office}','공직 취임',user,office,election['department'],due,
                    f'{election["name"]} / {OFFICE_NAMES[office]} / {user} / 종료 {election["term_end"]}')
            cursor.execute("UPDATE election_office_transitions SET status='done',processed_at=? WHERE election_id=?",(stamp,election['id']))
            news(cursor,f'inauguration:{election["id"]}',election['cycle_key'],election['revision'],'🏛️ 선출직 임기 전환',
                f'{election["name"]}\n'+('당선된 러닝메이트·후보자의 임기를 시작합니다.' if winner and due<election['term_end'] else '해당 직책을 공석으로 처리합니다.')
                +f'\n임기 종료: <t:{election["term_end"]}:F>\n직책 역할은 설정·서버 권한에 따라 별도로 동기화합니다.',stamp)
        expired=cursor.execute('''SELECT * FROM officials WHERE is_active=1 AND election_id IS NOT NULL
            AND COALESCE(term_end,scheduled_term_end)<=?''',(stamp,)).fetchall()
        for old in expired:
            hold=cursor.execute('''SELECT 1 FROM elections WHERE election_type=? AND COALESCE(department,0)=?
                AND term_start<=? AND term_start>=? AND status='runoff' ''',
                (next(kind for kind,offices in OFFICES.items() if old['election_office'] in offices),old['department'] or 0,stamp,old['scheduled_term_end'])).fetchone()
            if hold:
                cursor.execute('UPDATE officials SET term_end=NULL WHERE id=?',(old['id'],))
            else:
                end_official(cursor,old,old['term_end'] or old['scheduled_term_end'],'정규 임기 종료')
        refresh_acting(cursor,stamp)


def refresh_acting(cursor, stamp):
    """원직을 유지한 대행자를 갱신하고 종료된 대행의 임시 역할만 회수한다."""
    for office,deputy in (('president','vice_president'),('speaker','deputy_speaker')):
        occupied=cursor.execute('SELECT 1 FROM officials WHERE is_active=1 AND election_office=?',(office,)).fetchone()
        source=cursor.execute('SELECT * FROM officials WHERE is_active=1 AND election_office=? ORDER BY term_start DESC,id DESC LIMIT 1',(deputy,)).fetchone()
        acting=source if not occupied else None
        old=cursor.execute('SELECT * FROM election_acting_officials WHERE office=?',(office,)).fetchone()
        user=acting['user_id'] if acting else None
        if old and old['user_id']==user and old['source_official_id']==(acting['id'] if acting else None):
            continue
        if old and old['user_id'] is not None and old['role_id']:
            formal=cursor.execute('SELECT 1 FROM officials WHERE user_id=? AND role_id=? AND is_active=1',(old['user_id'],old['role_id'])).fetchone()
            if not formal:
                role_desire(cursor,old['user_id'],old['role_id'],False)
        cursor.execute('''INSERT INTO election_acting_officials(office,user_id,source_official_id,starts_at,ends_at)
            VALUES (?,?,?,?,?) ON CONFLICT(office) DO UPDATE SET user_id=excluded.user_id,
            source_official_id=excluded.source_official_id,starts_at=excluded.starts_at,ends_at=excluded.ends_at,role_id=NULL''',
            (office,user,acting['id'] if acting else None,stamp,None if acting else stamp))
        if user is not None:
            office_event(cursor,f'acting:{office}:{acting["id"]}:{stamp}','직무대행 시작',user,office,None,stamp,
                f'{OFFICE_NAMES[office]} 직무대행 / {user} / 원직 유지, 새 정규 임기 아님')


def sync_acting_roles(cursor,config):
    """대행 중인 주직책 역할을 임시 부여하고 변경된 설정의 옛 역할을 회수한다."""
    for acting in cursor.execute('SELECT * FROM election_acting_officials').fetchall():
        desired=role_for(config,acting['office'],None) if acting['user_id'] is not None else None
        if acting['role_id'] and acting['role_id']!=desired and acting['user_id'] is not None:
            formal=cursor.execute('SELECT 1 FROM officials WHERE user_id=? AND role_id=? AND is_active=1',(acting['user_id'],acting['role_id'])).fetchone()
            if not formal:
                role_desire(cursor,acting['user_id'],acting['role_id'],False)
        if desired:
            role_desire(cursor,acting['user_id'],desired,True)
        cursor.execute('UPDATE election_acting_officials SET role_id=? WHERE office=?',(desired,acting['office']))


def vacate_member(db, user, stamp, reason):
    """사퇴·시민권 상실 시 기존 공직을 종료하고 이력·후속 직무대행을 보존한다."""
    with transaction(db) as cursor:
        rows=cursor.execute('SELECT * FROM officials WHERE user_id=? AND is_active=1 AND election_id IS NOT NULL',(user,)).fetchall()
        for row in rows:
            end_official(cursor,row,stamp,reason)
            election=cursor.execute('SELECT * FROM elections WHERE id=?',(row['election_id'],)).fetchone()
            news(cursor,f'vacancy:{row["id"]}',election['cycle_key'],election['revision'],'🏛️ 선출직 공석',
                f'{row["position"]} · <@{user}>\n사유: {reason}\n보궐선거는 서버 소유자가 원래 임기 종료 전 일정으로 개설할 수 있습니다.',stamp)
        refresh_acting(cursor,stamp)
        return len(rows)


def create_by_election(db, source_id, schedule, actor, stamp):
    """공석 선거구에 소유자가 입력한 일정으로 잔여 임기의 보궐선거를 한 번 개설한다."""
    keys=['registration_start','registration_end','debate','campaign_end','vote_start','vote_end','result']
    if any(type(schedule.get(key)) is not int for key in keys) or any(schedule[a]>=schedule[b] for a,b in zip(keys,keys[1:])):
        raise ValueError('등록·토론·선거운동 종료·투표·개표 순서를 확인하세요.')
    if schedule['registration_start']<stamp:
        raise ValueError('보궐선거 등록 시작은 현재 이후로 지정하세요.')
    with transaction(db) as cursor:
        source=cursor.execute("SELECT * FROM elections WHERE id=? AND status='finalized'",(source_id,)).fetchone()
        if not source or schedule['result']>=source['term_end']:
            raise ValueError('확정된 기존 선거의 원래 임기 종료 전에 개표해야 합니다.')
        offices=OFFICES[source['election_type']]
        occupied={row[0] for row in cursor.execute('SELECT election_office FROM officials WHERE COALESCE(department,0)=? AND is_active=1',(source['department'] or 0,))}
        if all(office in occupied for office in offices):
            raise ValueError('해당 선거구에 공석인 직책이 없습니다.')
        existing=cursor.execute("SELECT id FROM elections WHERE election_type=? AND COALESCE(department,0)=? AND contest_kind='by_election' AND term_end=? AND status NOT IN ('void','cancelled','finalized')",(source['election_type'],source['department'] or 0,source['term_end'])).fetchone()
        if existing:
            raise ValueError('해당 공석의 보궐선거가 이미 진행 중입니다.')
        if cursor.execute('SELECT 1 FROM election_office_transitions WHERE election_id=? AND status=\'pending\'',(source_id,)).fetchone():
            raise ValueError('먼저 기존 선거의 취임·공석 처리를 완료하세요.')
        cycle=f'{source["cycle_key"][:7]}-b{source_id}-{stamp}'
        schedule={**schedule,'notice':stamp,'campaign_start':schedule['registration_end'],
            'term_start':schedule['result'],'term_end':source['term_end']}
        cursor.execute('''INSERT INTO elections(name,election_type,department,campaign_start,early_vote_start,vote_start,vote_end,
            created_at,cycle_key,registration_start,registration_end,campaign_end,debate_at,result_at,term_start,term_end,
            schedule_json,contest_kind,regular_cycle,source_election_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (f'{source["name"]} 보궐',source['election_type'],source['department'],schedule['campaign_start'],schedule['vote_start'],
             schedule['vote_start'],schedule['vote_end'],stamp,cycle,schedule['registration_start'],schedule['registration_end'],
             schedule['campaign_end'],schedule['debate'],schedule['result'],schedule['term_start'],source['term_end'],json.dumps(schedule),
             'by_election',source['regular_cycle'] or source['cycle_key'][:7],source_id))
        ident=cursor.lastrowid
        audit_change(cursor,actor,'보궐선거 개설',f'선거 #{ident} / 원선거 #{source_id} / 잔여 임기 종료 {source["term_end"]}')
        return ident
