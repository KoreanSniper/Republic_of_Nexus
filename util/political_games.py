"""개인 대통령 선거와 가상 혁명을 공유 트랜잭션으로 처리한다."""

import json
from pathlib import Path
import random
import time
import uuid
from util.config_values import read_config

from util.civic_runtime import has_active_prison_sentence
from util.economy import active_account, move_money,MAX_BALANCE
from util.moderation import transaction
from util.national_history import record_history
from util.nation import nation_labels
from util.election_calendar import monthly,validate_calendar,schedule_for,phase_at

PHASES=('REGISTRATION','CAMPAIGN','DEBATE','SILENCE','VOTING','RESULT')
PHASE_TITLES={'REGISTRATION':'후보 등록','CAMPAIGN':'선거 활동','DEBATE':'공식 토론회','SILENCE':'선거 활동 종료','VOTING':'투표 시작','RESULT':'개표'}
ROOT=Path(__file__).resolve().parents[1]


def configuration():
    """구 정당·복수 선거를 포함하지 않는 개발용 정책을 읽는다."""
    config=read_config(ROOT/'config/elections.json')
    validate_calendar(config)
    if any(type(config['phases'].get(phase)) is not int or config['phases'][phase]<1 for phase in PHASES):
        raise ValueError('선거 단계별 진행 시간은 양의 정수 초여야 합니다.')
    for key in ('registration_fee','candidate_days','voter_days'):
        if type(config[key]) is not int or not 0<=config[key]<=1000000:raise ValueError('선거 등록금·자격 설정을 확인하세요.')
    if not 1<=config['term_seconds']<=31536000 or not 1<=config['retry_seconds']<=31536000:
        raise ValueError('임기와 재개설 대기시간 범위를 확인하세요.')
    revolution=config['revolution'];advertising=config['advertising']
    if not 0<=revolution['chance_per_person_bps']<=10000 or not 1<=revolution['duration']<=31536000 or not 0<=revolution['fee']<=1000000 or not 0<=revolution['cooldown']<=31536000:
        raise ValueError('가상 혁명 확률·기간·비용·쿨타임을 확인하세요.')
    if not 1<=advertising['message_interval']<=1000000 or not 0<=advertising['voice_price_per_hour']<=1000000:
        raise ValueError('광고 집계 간격과 가격을 확인하세요.')
    return config


def enqueue(cursor,key,kind,payload,now):
    """선거 결과와 별도로 재시도할 외부 작업을 고유키로 저장한다."""
    payload=dict(payload)
    payload.setdefault('_created_at',now)
    if kind=='news' and len(payload.get('description',''))>3500:
        text=payload['description']
        for index in range(0,len(text),3500):
            part=dict(payload,title=payload['title']+f' ({index//3500+1})',description=text[index:index+3500])
            enqueue(cursor,key+f':page:{index//3500}',kind,part,now)
        return
    cursor.execute('INSERT OR IGNORE INTO nexus_game_outbox(event_key,kind,payload,next_at) VALUES (?,?,?,?)',
        (key,kind,json.dumps(payload,ensure_ascii=False),now))


def current_election(cursor):
    """동시에 하나만 존재하는 진행 선거를 반환한다."""
    return cursor.execute('SELECT * FROM nexus_president_elections WHERE active=1').fetchone()


def create_election(cursor,now,config):
    """혁명이 없고 진행 선거가 없을 때만 새 대통령 선거를 생성한다."""
    current=current_election(cursor)
    if current:
        return current['id']
    if cursor.execute("SELECT 1 FROM nexus_game_revolutions WHERE state IN ('RECRUITING','RESOLVING')").fetchone():
        return None
    ident=uuid.uuid4().hex
    if monthly(config):
        waiting=cursor.execute("SELECT * FROM nexus_president_elections WHERE active=0 AND outcome='scheduled' ORDER BY starts_at LIMIT 1").fetchone()
        if waiting:
            saved=json.loads(waiting['schedule_json'])
            if now<saved['REGISTRATION']['start']:return None
            phase=phase_at(saved,now);entry=saved[phase]
            cursor.execute('UPDATE nexus_president_elections SET active=1,outcome=NULL,phase=?,starts_at=?,ends_at=?,revision=revision+1 WHERE id=?',(phase,entry['start'],entry['end'],waiting['id']))
            opening=cursor.execute('SELECT status FROM nexus_game_outbox WHERE event_key=?',(f'election:{waiting["id"]}:open',)).fetchone()
            if phase!='REGISTRATION':cursor.execute("UPDATE nexus_game_outbox SET status='DONE',completed_at=? WHERE event_key=? AND status='PENDING'",(now,f'election:{waiting["id"]}:open'))
            if not opening or opening[0]!='PENDING' or phase!='REGISTRATION':
                enqueue(cursor,f'election:{waiting["id"]}:monthly-open:{saved["REGISTRATION"]["start"]}','news',dict(title='🗳️ 대통령 정기 선거 시작',description=f'투표 <t:{saved["VOTING"]["start"]}:F> ~ <t:{saved["VOTING"]["end"]}:F>'),now)
            return waiting['id']
        previous=cursor.execute("SELECT MAX(CAST(json_extract(schedule_json,'$.VOTING.start') AS INTEGER)) FROM nexus_president_elections WHERE completed_at IS NOT NULL AND json_extract(policy_json,'$.calendar.mode')='monthly'").fetchone()[0]
        schedule=schedule_for(now,config,previous)
        if now>=schedule['REGISTRATION']['end']:schedule=schedule_for(now,config,schedule['VOTING']['start'])
        if now<schedule['REGISTRATION']['start']:return None
    else:
        schedule={};stamp=now
        for phase in PHASES:
            schedule[phase]=dict(start=stamp,end=stamp+config['phases'][phase]);stamp+=config['phases'][phase]
    cursor.execute('''INSERT INTO nexus_president_elections
        (id,phase,starts_at,ends_at,schedule_json,policy_json,created_at)
        VALUES (?,'REGISTRATION',?,?,?,?,?)''',
        (ident,schedule['REGISTRATION']['start'],schedule['REGISTRATION']['end'],json.dumps(schedule),json.dumps(config),now))
    enqueue(cursor,f'election:{ident}:open','news',dict(title='🗳️ 대통령 후보자 등록 시작',description=
        f'개인 후보로 등록할 수 있습니다. 등록금 {config["registration_fee"]:,} Nex\n'
        f'등록 마감 <t:{schedule["REGISTRATION"]["end"]}:F>\n투표 <t:{schedule["VOTING"]["start"]}:F> ~ <t:{schedule["VOTING"]["end"]}:F>\n동률은 1회 무작위 추첨으로 결정합니다. 확정 투표는 변경할 수 없습니다.'),max(now,schedule['REGISTRATION']['start']))
    return ident


def align_monthly_election(cursor,election,now,config):
    """기존 임시 선거의 기록을 보존하면서 다음 정기 투표일에 일정을 재배치한다."""
    if election is None or not monthly(config):return election
    policy=json.loads(election['policy_json'])
    if policy.get('calendar')==config['calendar']:return election
    new_policy=dict(policy,calendar=dict(config['calendar']))
    schedule=schedule_for(now,new_policy);phase=phase_at(schedule,now);entry=schedule[phase]
    pending=now<schedule['REGISTRATION']['start']
    cursor.execute('UPDATE nexus_president_elections SET phase=?,starts_at=?,ends_at=?,schedule_json=?,policy_json=?,active=?,outcome=?,revision=revision+1 WHERE id=?',
        (phase,entry['start'],entry['end'],json.dumps(schedule),json.dumps(new_policy),int(not pending),'scheduled' if pending else None,election['id']))
    # 과거 일정으로 아직 전송하지 않은 공지만 대체 처리하고 원문과 전송 완료 기록은 남긴다.
    for suffix in ('candidates','CAMPAIGN','DEBATE','SILENCE','VOTING'):
        cursor.execute("UPDATE nexus_game_outbox SET status='DONE',completed_at=?,last_error='정기 일정 변경으로 대체' WHERE event_key=? AND status='PENDING'",(now,f'election:{election["id"]}:{suffix}'))
    opening=dict(title='🗳️ 대통령 후보자 등록 시작',description=f'등록 마감 <t:{schedule["REGISTRATION"]["end"]}:F>\n투표 <t:{schedule["VOTING"]["start"]}:F> ~ <t:{schedule["VOTING"]["end"]}:F>')
    cursor.execute("UPDATE nexus_game_outbox SET payload=?,next_at=? WHERE event_key=? AND status='PENDING'",(json.dumps(dict(opening,_created_at=now)),max(now,schedule['REGISTRATION']['start']),f'election:{election["id"]}:open'))
    enqueue(cursor,f'election:{election["id"]}:calendar:{schedule["VOTING"]["start"]}','news',dict(title='🗓️ 대통령 정기 선거 일정 변경',description=
        f'투표일을 매월 2일로 변경했습니다.\n다음 투표: <t:{schedule["VOTING"]["start"]}:F> ~ <t:{schedule["VOTING"]["end"]}:F>\n'
        f'개표 발표: <t:{schedule["RESULT"]["end"]}:F>\n후보 등록: <t:{schedule["REGISTRATION"]["start"]}:F> ~ <t:{schedule["REGISTRATION"]["end"]}:F>'),now)
    return current_election(cursor)


class PoliticalGames:
    """시민 재산·정치 이벤트·국가 역사의 원자적 변경을 담당한다."""

    def __init__(self,db,public):
        """실제 봇 호출과 분리된 DB·공개 설정만 주입받는다."""
        self.db,self.public=db,public

    def eligible(self,cursor,user,now,days=0,candidate=False):
        """시민 경과일과 수감 상태를 출마 또는 투표 조건으로 검사한다."""
        row=active_account(cursor,user)
        if now-row['joined_at']<days*86400:
            raise ValueError(f'시민권 취득 후 {days}일이 지나야 합니다.')
        if candidate and has_active_prison_sentence(self.db,user,now):
            raise ValueError('현재 수감 중에는 출마할 수 없습니다.')
        return row

    def register(self,user,introduction,pledges,slogan,election_id,revision):
        """등록금 소각과 개인 후보 등록을 같은 트랜잭션에서 실행한다."""
        now=int(time.time())
        with transaction(self.db) as cursor:
            election=self.require_election(cursor,election_id,revision,'REGISTRATION',now)
            config=json.loads(election['policy_json'])
            self.eligible(cursor,user,now,config['candidate_days'],True)
            if not pledges.strip():raise ValueError('최소 한 개의 공약이 필요합니다.')
            if cursor.execute('SELECT 1 FROM nexus_president_candidates WHERE election_id=? AND user_id=?',(election_id,user)).fetchone():
                raise ValueError('한 선거에 한 번만 등록할 수 있습니다.')
            number=cursor.execute('SELECT COALESCE(MAX(number),0)+1 FROM nexus_president_candidates WHERE election_id=?',(election_id,)).fetchone()[0]
            ident=uuid.uuid4().hex
            move_money(cursor,f'user:{user}','sink',config['registration_fee'],'election_registration',f'president-register:{election_id}:{user}',now,'개인 대통령 후보 등록금')
            cursor.execute('INSERT INTO nexus_president_candidates VALUES (?,?,?, ?,\'REGISTERED\',?,?,?,?,?)',
                (ident,election_id,user,number,introduction[:1000],pledges[:3000],slogan[:200],config['registration_fee'],now))
            return ident

    def require_election(self,cursor,ident,revision,phase,now):
        """오래된 화면·마감된 단계·다른 선거의 요청을 차단한다."""
        row=cursor.execute('SELECT * FROM nexus_president_elections WHERE id=? AND active=1',(ident,)).fetchone()
        if not row or row['revision']!=revision or row['phase']!=phase or now<row['starts_at'] or now>=row['ends_at']:
            raise ValueError('선거 단계가 변경되었거나 마감되었습니다. 다시 확인하세요.')
        return row

    def vote(self,user,election_id,revision,candidate_id,support):
        """최종 확인된 비밀투표를 유권자당 한 번만 저장한다."""
        now=int(time.time())
        with transaction(self.db) as cursor:
            election=self.require_election(cursor,election_id,revision,'VOTING',now)
            config=json.loads(election['policy_json'])
            self.eligible(cursor,user,now,config['voter_days'])
            if not cursor.execute('SELECT 1 FROM nexus_president_electorate WHERE election_id=? AND user_id=?',(election_id,user)).fetchone():
                raise ValueError('투표 개시 시점에 확정한 유권자 명부에 없습니다.')
            candidates=cursor.execute("SELECT * FROM nexus_president_candidates WHERE election_id=? AND status='REGISTERED'",(election_id,)).fetchall()
            if not any(row['id']==candidate_id for row in candidates):raise ValueError('유효한 후보자가 아닙니다.')
            if len(candidates)>1 and not support:raise ValueError('여러 후보 선거에서는 후보 한 명에게 투표하세요.')
            if cursor.execute('SELECT 1 FROM nexus_president_votes WHERE election_id=? AND voter_id=?',(election_id,user)).fetchone():
                raise ValueError('이미 투표했습니다. 확정된 투표는 변경할 수 없습니다.')
            cursor.execute('INSERT INTO nexus_president_votes VALUES (?,?,?,?,?)',(election_id,user,candidate_id,int(support),now))

    def refund(self,cursor,election,winner,now,cancel=False):
        """실납부 등록금의 반환액과 소수 잔여를 후보별 한 번만 정산한다."""
        for candidate in cursor.execute('SELECT * FROM nexus_president_candidates WHERE election_id=?',(election['id'],)).fetchall():
            if cursor.execute('SELECT 1 FROM nexus_president_refunds WHERE election_id=? AND candidate_id=?',(election['id'],candidate['id'])).fetchone():continue
            rate=10 if cancel or candidate['id']==winner else 5 if candidate['status']=='REGISTERED' else 0
            earned=candidate['fee']*rate
            key=f'president-refund:{election["id"]}:{candidate["id"]}'
            fraction_key=f'president.refund.remainder:{candidate["user_id"]}'
            prior=cursor.execute('SELECT value FROM settings WHERE key=?',(fraction_key,)).fetchone()
            amount,remainder=divmod(earned+(int(prior[0]) if prior else 0),10)
            balance=cursor.execute('SELECT balance FROM citizens WHERE user_id=?',(candidate['user_id'],)).fetchone()[0]
            paid=min(amount,max(0,MAX_BALANCE-balance))
            move_money(cursor,'mint',f'user:{candidate["user_id"]}',paid,'election_fee_refund',key,now,'대통령 후보 등록금 반환')
            cursor.execute('INSERT INTO settings(key,value,description) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(fraction_key,str(remainder),'대통령 등록금 반환 소수 누적'))
            cursor.execute('''INSERT INTO nexus_president_refunds
                (election_id,candidate_id,request_key,amount,fraction_tenths,settled_at) VALUES (?,?,?,?,?,?)''',
                (election['id'],candidate['id'],key,amount,remainder,now))
            cursor.execute('INSERT INTO nexus_president_refund_payments VALUES (?,?,?)',(election['id'],candidate['id'],paid))
            if paid<amount:
                enqueue(cursor,key+':deferred','refund',dict(election=election['id'],candidate=candidate['id'],user=candidate['user_id']),now)

    def end_president(self,cursor,term,reason,now):
        """현재 임기만 종료하고 대통령 역할 회수를 외부 작업으로 예약한다."""
        cursor.execute('UPDATE nexus_president_terms SET active=0,ended_at=?,ended_reason=? WHERE id=? AND active=1',(now,reason,term['id']))
        enqueue(cursor,f'term:{term["id"]}:remove','role',dict(user=term['user_id']),now)
        record_history(cursor,f'term:{term["id"]}:end','president',reason,f'<@{term["user_id"]}>의 대통령 임기가 종료되었습니다.',now)

    def settle(self,cursor,election,now):
        """개표·동률 추첨·반환·임기를 한 번 확정하고 외부 실패와 분리한다."""
        if election['result_json'] is not None:return
        config=json.loads(election['policy_json'])
        candidates=cursor.execute("SELECT c.* FROM nexus_president_candidates c JOIN citizens u ON u.user_id=c.user_id WHERE election_id=? AND status='REGISTERED' AND u.is_active=1",(election['id'],)).fetchall()
        totals={c['id']:0 for c in candidates};yes=no=0
        for vote in cursor.execute('SELECT * FROM nexus_president_votes WHERE election_id=?',(election['id'],)).fetchall():
            if vote['candidate_id'] not in totals:continue
            if vote['support']:totals[vote['candidate_id']]+=1;yes+=1
            else:no+=1
        valid=yes+no;winner=None;tied=[]
        if len(candidates)==1:
            if yes>no:winner=candidates[0]['id']
        elif valid and candidates:
            top=max(totals.values());tied=[key for key,value in totals.items() if value==top]
            winner=random.SystemRandom().choice(tied)
        electorate=cursor.execute('SELECT count(*) FROM nexus_president_electorate WHERE election_id=?',(election['id'],)).fetchone()[0]
        result=dict(winner=winner,counts=totals,yes=yes,no=no,valid=valid,eligible=electorate,tied=tied,turnout=round(valid/max(1,electorate)*100,2))
        # 원장 확정과 후속 작업 예약은 같은 거래에 포함된다.
        cursor.execute('UPDATE nexus_president_elections SET result_json=?,outcome=?,active=0,completed_at=?,revision=revision+1 WHERE id=?',(json.dumps(result),'elected' if winner else 'vacant',now,election['id']))
        self.refund(cursor,election,winner,now)
        winner_user=next((c['user_id'] for c in candidates if c['id']==winner),None)
        if winner_user:
            old=cursor.execute('SELECT * FROM nexus_president_terms WHERE active=1').fetchone()
            if old:self.end_president(cursor,old,'새 대통령 취임',now)
            term=uuid.uuid4().hex
            cursor.execute('INSERT INTO nexus_president_terms VALUES (?,?,?,?,?,1,NULL,NULL)',(term,winner_user,election['id'],now,now+config['term_seconds']))
            enqueue(cursor,f'term:{term}:add','role',dict(user=winner_user),now)
        else:
            cursor.execute('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',('president.next_election_at',str(now+config['retry_seconds'])))
        lines=[f'기호 {c["number"]} <@{c["user_id"]}> · {totals[c["id"]]}표 · {totals[c["id"]]/max(1,valid)*100:.1f}%' for c in candidates]
        text='\n'.join(lines)+f'\n찬성 {yes} · 반대 {no}\n투표율 {result["turnout"]}%\n'+(f'당선: <@{winner_user}>' if winner_user else '당선자 없음')
        if len(tied)>1:text+='\n동률 후보 사이에서 저장된 1회 추첨으로 당선자를 결정했습니다.'
        enqueue(cursor,f'election:{election["id"]}:result','news',dict(title='🗳️ 대통령 선거 결과',description=text),now)
        record_history(cursor,f'election:{election["id"]}:result','election','대통령 선거 결과',text,now)

    def tick(self,now=None):
        """중단 시간을 현재 참여 단계에 보정하고 누락된 확정 사건을 복구한다."""
        now=int(time.time()) if now is None else now;config=configuration()
        if not config['enabled']:return
        with transaction(self.db) as cursor:
            election=current_election(cursor)
            election=align_monthly_election(cursor,election,now,config)
            last=cursor.execute("SELECT value FROM settings WHERE key='political_games.heartbeat'").fetchone()
            if election and last and now-int(last[0])>90 and election['phase']!='RESULT' and not monthly(json.loads(election['policy_json'])):
                delta=now-int(last[0]);schedule=json.loads(election['schedule_json']);index=PHASES.index(election['phase'])
                schedule[election['phase']]['end']+=delta
                for phase in PHASES[index+1:]:schedule[phase]['start']+=delta;schedule[phase]['end']+=delta
                cursor.execute('UPDATE nexus_president_elections SET ends_at=ends_at+?,schedule_json=?,revision=revision+1 WHERE id=?',(delta,json.dumps(schedule),election['id']))
                election=current_election(cursor)
            cursor.execute("INSERT INTO settings(key,value) VALUES ('political_games.heartbeat',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(now),))
            cursor.execute("UPDATE nexus_president_candidates SET status='DISQUALIFIED' WHERE status='REGISTERED' AND user_id IN (SELECT user_id FROM citizens WHERE is_active=0)")
            term=cursor.execute('SELECT t.*,c.is_active FROM nexus_president_terms t JOIN citizens c ON c.user_id=t.user_id WHERE active=1').fetchone()
            if term and (not term['is_active'] or term['ends_at']<=now):
                self.end_president(cursor,term,'시민권 상실 또는 임기 종료',min(now,term['ends_at']))
                cursor.execute("UPDATE nexus_game_revolutions SET state='CANCELLED',resolved_at=? WHERE state IN ('RECRUITING','RESOLVING')",(now,))
                term=None
            revolution=cursor.execute("SELECT * FROM nexus_game_revolutions WHERE state IN ('RECRUITING','RESOLVING')").fetchone()
            if revolution and revolution['ends_at']<=now:self.resolve_revolution(cursor,revolution,now,config)
            election=current_election(cursor)
            if election and election['ends_at']<=now:
                phase=election['phase'];index=PHASES.index(phase)
                if phase=='REGISTRATION' and not monthly(config) and not cursor.execute("SELECT 1 FROM nexus_president_candidates WHERE election_id=? AND status='REGISTERED'",(election['id'],)).fetchone():
                    cursor.execute("UPDATE nexus_president_elections SET phase='RESULT' WHERE id=?",(election['id'],))
                    self.settle(cursor,election,now)
                elif phase=='RESULT':self.settle(cursor,election,now)
                else:
                    next_phase=PHASES[index+1];schedule=json.loads(election['schedule_json']);entry=schedule[next_phase]
                    cursor.execute('INSERT OR IGNORE INTO nexus_president_transitions VALUES (?,?,?,?,?)',(election['id'],next_phase,entry['start'],now,'{}'))
                    cursor.execute('UPDATE nexus_president_elections SET phase=?,starts_at=?,ends_at=?,revision=revision+1 WHERE id=?',(next_phase,entry['start'],entry['end'],election['id']))
                    if next_phase=='VOTING':
                        cursor.execute('''INSERT OR IGNORE INTO nexus_president_electorate
                            SELECT ?,user_id,? FROM citizens WHERE is_active=1 AND joined_at<=?''',
                            (election['id'],entry['start'],entry['start']-json.loads(election['policy_json'])['voter_days']*86400))
                    if next_phase=='CAMPAIGN':
                        candidates=cursor.execute("SELECT number,user_id FROM nexus_president_candidates WHERE election_id=? AND status='REGISTERED' ORDER BY number",(election['id'],)).fetchall()
                        enqueue(cursor,f'election:{election["id"]}:candidates','news',dict(title='대통령 최종 후보 · 선거 활동 시작',description='\n'.join(f'기호 {c["number"]} <@{c["user_id"]}>' for c in candidates) or '등록 후보자가 없습니다.'),now)
                    if next_phase in ('SILENCE','VOTING','DEBATE'):
                        enqueue(cursor,f'election:{election["id"]}:{next_phase}','news',dict(title=f'대통령 선거 · {PHASE_TITLES[next_phase]}',description=f'진행 기간: <t:{entry["start"]}:F> ~ <t:{entry["end"]}:F>\n/선거 정보에서 확인하세요.'),now)
            if monthly(config):
                if not current_election(cursor):create_election(cursor,now,config)
            elif not current_election(cursor) and not cursor.execute('SELECT 1 FROM nexus_president_terms WHERE active=1').fetchone():
                due=cursor.execute("SELECT value FROM settings WHERE key='president.next_election_at'").fetchone()
                if not due or now>=int(due[0]):create_election(cursor,now,config)
            elif not current_election(cursor):
                term=cursor.execute('SELECT ends_at FROM nexus_president_terms WHERE active=1').fetchone()
                if term and term[0]-now<=sum(config['phases'].values()):create_election(cursor,now,config)

    def withdraw(self,user):
        """본인의 후보 등록을 종료하고 규정상 반환 없이 사퇴한다."""
        with transaction(self.db) as cursor:
            election=current_election(cursor)
            if not election or election['phase'] in ('VOTING','RESULT') or time.time()>=election['ends_at']:raise ValueError('현재는 사퇴할 수 없습니다.')
            changed=cursor.execute("UPDATE nexus_president_candidates SET status='WITHDRAWN' WHERE election_id=? AND user_id=? AND status='REGISTERED'",(election['id'],user)).rowcount
            if not changed:raise ValueError('유효한 본인 후보 등록이 없습니다.')

    def resign(self,user):
        """자진 사임 시 혁명을 취소하고 일반 선거를 준비한다."""
        now=int(time.time())
        with transaction(self.db) as cursor:
            term=cursor.execute('SELECT * FROM nexus_president_terms WHERE user_id=? AND active=1',(user,)).fetchone()
            if not term:raise ValueError('현직 대통령만 사임할 수 있습니다.')
            self.end_president(cursor,term,'대통령 자진 사임',now)
            cursor.execute("UPDATE nexus_game_revolutions SET state='CANCELLED',resolved_at=? WHERE state IN ('RECRUITING','RESOLVING')",(now,))
            create_election(cursor,now,configuration())

    def cancel_election(self,election_id,revision):
        """운영상 취소한 선거의 실납부 등록금을 전액 반환하고 대기시간을 저장한다."""
        now=int(time.time())
        with transaction(self.db) as cursor:
            row=current_election(cursor)
            if not row or row['id']!=election_id or row['revision']!=revision:raise ValueError('현재 선거가 변경되었습니다.')
            cursor.execute("UPDATE nexus_president_elections SET active=0,outcome='cancelled',completed_at=?,revision=revision+1 WHERE id=?",(now,row['id']))
            self.refund(cursor,row,None,now,cancel=True)
            config=json.loads(row['policy_json'])
            cursor.execute("INSERT INTO settings(key,value) VALUES ('president.next_election_at',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(now+config['retry_seconds']),))
            enqueue(cursor,f'election:{row["id"]}:cancel','news',dict(title='대통령 선거 운영상 취소',description='등록금 전액 반환을 처리했습니다. 다음 선거는 설정된 대기시간 이후 진행합니다.'),now)
            record_history(cursor,f'election:{row["id"]}:cancel','election','대통령 선거 취소','운영상 선거 취소와 실납부 등록금 전액 반환을 처리했습니다.',now)

    def open_revolution(self,user,name,description):
        """현재 대통령이 있고 선거가 없을 때만 시민 혁명을 개최한다."""
        now=int(time.time());config=configuration()['revolution']
        with transaction(self.db) as cursor:
            self.eligible(cursor,user,now)
            term=cursor.execute('SELECT * FROM nexus_president_terms WHERE active=1').fetchone()
            if not term or term['ends_at']<=now:raise ValueError('대통령이 공석이거나 임기가 종료된 경우에는 혁명을 개최할 수 없습니다.')
            previous=cursor.execute('SELECT max(created_at) FROM nexus_game_revolutions').fetchone()[0]
            if previous and now<previous+config['cooldown']:raise ValueError('혁명 개최 대기시간입니다.')
            ident=uuid.uuid4().hex
            cursor.execute("INSERT INTO nexus_game_revolutions(id,creator_id,president_term_id,name,description,state,created_at,ends_at,policy_json) VALUES (?,?,?,?,?,'RECRUITING',?,?,?)",(ident,user,term['id'],name[:100],description[:2000],now,now+config['duration'],json.dumps(config)))
            move_money(cursor,f'user:{user}','sink',config['fee'],'revolution_fee',f'revolution:{ident}:fee',now,'가상 혁명 개최')
            cursor.execute('INSERT INTO nexus_game_revolution_members VALUES (?,?,?)',(ident,user,now))
            enqueue(cursor,f'revolution:{ident}:open','news',dict(title='가상 혁명 참가자 모집',description=f'{name[:100]}\n{description[:2000]}\n모집 종료 <t:{now+config["duration"]}:F>'),now)

    def participate(self,user,join):
        """유효한 시민의 혁명 참가·탈퇴를 고유 제약으로 처리한다."""
        now=int(time.time())
        with transaction(self.db) as cursor:
            self.eligible(cursor,user,now)
            row=cursor.execute("SELECT * FROM nexus_game_revolutions WHERE state='RECRUITING'").fetchone()
            if not row or now>=row['ends_at']:raise ValueError('모집 중인 혁명이 없습니다.')
            if join:cursor.execute('INSERT OR IGNORE INTO nexus_game_revolution_members VALUES (?,?,?)',(row['id'],user,now))
            else:cursor.execute('DELETE FROM nexus_game_revolution_members WHERE revolution_id=? AND user_id=?',(row['id'],user))

    def resolve_revolution(self,cursor,row,now,config):
        """참가자·성공 결과를 고정하고 성공 시에만 공화국과 대통령 임기를 변경한다."""
        term=cursor.execute('SELECT * FROM nexus_president_terms WHERE id=? AND active=1',(row['president_term_id'],)).fetchone()
        if not term:
            cursor.execute("UPDATE nexus_game_revolutions SET state='CANCELLED',resolved_at=? WHERE id=?",(now,row['id']))
            return
        count=cursor.execute('SELECT count(*) FROM nexus_game_revolution_members m JOIN citizens c ON c.user_id=m.user_id WHERE revolution_id=? AND c.is_active=1',(row['id'],)).fetchone()[0]
        rules=json.loads(row['policy_json']);chance=min(10000,count*rules['chance_per_person_bps'])
        draw=random.SystemRandom().randrange(10000);success=draw<chance
        result=dict(participants=count,chance_bps=chance,draw=draw,success=success)
        cursor.execute('UPDATE nexus_game_revolutions SET state=?,result_json=?,resolved_at=?,revision=revision+1 WHERE id=?',('SUCCESS' if success else 'FAILED',json.dumps(result),now,row['id']))
        if success:
            self.end_president(cursor,term,'가상 혁명 성공',now)
            republic=cursor.execute('SELECT * FROM republics WHERE is_active=1').fetchone()
            generation=republic['generation']+1
            label=nation_labels(self.public,generation)
            cursor.execute('UPDATE republics SET is_active=0,ended_at=?,end_reason=? WHERE id=?',(now,'가상 혁명 성공',republic['id']))
            cursor.execute('INSERT INTO republics(generation,name,king_id,established_at,is_active) VALUES (?,?,?,?,1)',(generation,label['title'],republic['king_id'],now))
            create_election(cursor,now,config)
        text=f'{row["name"]} · {"성공" if success else "실패"}\n참가 {count}명 · 성공률 {chance/100:.1f}%\n가상 이벤트이며 실제 서버 소유권·관리 권한은 변경하지 않습니다.'
        enqueue(cursor,f'revolution:{row["id"]}:result','news',dict(title='가상 혁명 결과',description=text),now)
        record_history(cursor,f'revolution:{row["id"]}:result','revolution',row['name']+(' 성공' if success else ' 실패'),text,now)
