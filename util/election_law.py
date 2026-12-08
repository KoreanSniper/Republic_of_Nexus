"""선거법 신고·증거 검토·확정 처분을 기존 신고·제재·경제 원장에 보존한다."""

import calendar
from datetime import datetime
import hashlib
import json
import re
from urllib.parse import urlsplit,urlunsplit

from util.db_utils import add_column,insert_data
from util.economy import KST,move_money
from util.moderation import transaction,audit_change,log_result
from util.election_candidates import stop_candidate

LAW_NAMES={'out_of_period':'기간 외 선거운동','unsolicited_dm':'무단 DM 선거 홍보',
    'campaign_spam':'선거 홍보 도배','intentional_falsehood':'고의 허위 사실 유포',
    'bribery':'유권자 매수','vote_abuse':'투표권 악용','ballot_disclosure':'비공개 투표 정보 공개',
    'result_manipulation':'선거 결과 조작','registration_fraud':'등록 자격·동의 위조',
    'party_fraud':'정당 활동 조작','false_report':'고의 허위 신고·증거 조작'}


def migrate_law(db):
    """기존 신고·이의제기·벌금·제재를 보존하며 선거법 사건 필드를 확장한다."""
    with transaction(db) as cursor:
        for name,definition in dict(election_id='INTEGER REFERENCES elections(id)',law_code='TEXT',incident_key='TEXT',
            review_facts='TEXT',review_evidence='TEXT',verdict='TEXT',verdict_at='INTEGER',verdict_actor='INTEGER',
            appeal_reason='TEXT',appeal_evidence='TEXT',appeal_status='TEXT',appeal_review='TEXT',overturned_at='INTEGER').items():
            add_column(cursor,'reports',name,definition)
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS election_law_incident_once ON reports(incident_key) WHERE incident_key IS NOT NULL')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_law_effects(id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_id INTEGER NOT NULL REFERENCES reports(id),effect_key TEXT NOT NULL UNIQUE,kind TEXT NOT NULL,
            payload TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',next_run INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,error TEXT,finished_at INTEGER)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_law_actions(report_id INTEGER NOT NULL,
            action_id INTEGER NOT NULL REFERENCES moderation_actions(id),purpose TEXT NOT NULL,
            PRIMARY KEY(report_id,action_id))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_law_goods(report_id INTEGER NOT NULL,
            product_id TEXT NOT NULL,department INTEGER NOT NULL,assessed INTEGER NOT NULL,collected INTEGER NOT NULL,
            refunded INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(report_id,product_id,department))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS election_law_audit(id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_id INTEGER,actor_id INTEGER NOT NULL,event TEXT NOT NULL,details TEXT NOT NULL,
            created_at INTEGER NOT NULL)''')
        add_column(cursor,'mailbox_messages','law_report_id','INTEGER REFERENCES reports(id)')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS law_notice_mail_once ON mailbox_messages(recipient_id,kind,law_report_id) WHERE law_report_id IS NOT NULL')


def law_audit(cursor,report,actor,event,detail,stamp):
    """증거 원문과 개별 투표 선택을 일반 운영 로그에 복사하지 않고 심사 이력을 저장한다."""
    cursor.execute('INSERT INTO election_law_audit(report_id,actor_id,event,details,created_at) VALUES (?,?,?,?,?)',
        (report,actor,event,detail,stamp))
    audit_change(cursor,actor,event,f'선거법 사건 #{report} / {detail}')


def evidence_links(value):
    """대화 전체 화면·자료가 있는 HTTPS 증거 참조를 정규화한다."""
    links=[]
    for item in re.findall(r'https://[^\s<>]+',value):
        parsed=urlsplit(item.rstrip('.,)'))
        if parsed.hostname and not parsed.username and not parsed.password:
            links.append(urlunsplit(('https',parsed.netloc.lower(),parsed.path,'','')))
    if not links:
        raise ValueError('검토할 대화 전체 화면·자료가 있는 HTTPS 증거 참조를 하나 이상 입력하세요.')
    return sorted(set(links))


def report_violation(db,election,user,target,code,reason,evidence,channel,stamp):
    """동일 증거·대상·조항 신고를 하나로 연결하고 검토 전 자동 처벌하지 않는다."""
    if code not in LAW_NAMES or type(target) is not int or not 0<target<2**63:
        raise ValueError('선거법 조항과 대상 사용자 ID를 확인하세요.')
    if not 1<=len(reason.strip())<=2000 or len(evidence)>4000:
        raise ValueError('신고 사유는 1~2,000자, 증거 설명은 4,000자 이하로 입력하세요.')
    links=evidence_links(evidence)
    signature=json.dumps([election,target,links],ensure_ascii=False,separators=(',',':'))
    key=hashlib.sha256(signature.encode()).hexdigest()
    with transaction(db) as cursor:
        if cursor.execute('SELECT 1 FROM elections WHERE id=? AND cycle_key IS NOT NULL',(election,)).fetchone() is None:
            raise ValueError('해당 선거 기록이 없습니다.')
        old=cursor.execute('SELECT id,reporter_id FROM reports WHERE incident_key=?',(key,)).fetchone()
        if old:
            if old['reporter_id']!=user:
                raise ValueError('같은 증거의 사건이 이미 접수되었습니다. 추가 자료는 비공개 민원 채널로 제출하세요.')
            return old['id']
        ident=insert_data(cursor,'reports',dict(reporter_id=user,target_id=target,reason=reason.strip(),
            evidence=evidence.strip(),channel_id=channel,status='pending',created_at=stamp,election_id=election,law_code=code,incident_key=key))
        law_audit(cursor,ident,user,'선거법 신고 접수',LAW_NAMES[code],stamp)
        return ident


def month_end(stamp,months):
    """출마 제한의 개월 수를 KST 달력으로 더하고 짧은 달의 말일을 보정한다."""
    value=datetime.fromtimestamp(stamp,KST)
    index=value.year*12+value.month-1+months
    year,month=index//12,index%12+1
    return int(value.replace(year=year,month=month,day=min(value.day,calendar.monthrange(year,month)[1])).timestamp())


def penalty_plan(cursor,report,config,severe=False,disqualify=False):
    """확인된 위반 횟수와 명세의 선택적 중대 처분을 처벌 수치에 연결한다."""
    code=report['law_code']
    policy=config['penalties'][code]
    scope=' AND election_id=?' if code=='out_of_period' else ''
    args=[report['target_id'],code,report['id']]+([report['election_id']] if scope else [])
    previous=cursor.execute("SELECT COUNT(*) FROM reports WHERE target_id=? AND law_code=? AND id!=? AND status='confirmed' AND overturned_at IS NULL"+scope,args).fetchone()[0]
    result=dict(fine=0,warning=False,timeout=0,ban_months=0,disqualify=False,delete=False,revoke_roles=False,void_election=False,void_party=False)
    if code=='out_of_period':
        result.update(fine=policy['first_fine'] if previous==0 else policy['repeat_fine'],warning=previous==0,
            disqualify=bool(disqualify and previous+1>=policy['disqualification_at']))
    elif code=='unsolicited_dm':
        result.update(fine=policy['fine'] if previous==0 else policy['repeat_fine'],ban_months=policy['repeat_ban_months'] if previous else 0)
    elif code=='campaign_spam':
        result.update(warning=previous==0,delete=True,fine=policy['repeat_fine'] if previous else 0,
            timeout=policy['repeat_timeout_seconds'] if previous else 0)
    elif code=='intentional_falsehood':
        result.update(fine=policy['fine'],delete=True,disqualify=bool(severe),ban_months=policy['serious_ban_months'] if severe else 0)
    elif code in ('bribery','registration_fraud'):
        result.update(fine=policy['fine'],disqualify=True,ban_months=policy['ban_months'])
    elif code in ('vote_abuse','ballot_disclosure','result_manipulation'):
        result.update(fine=policy['fine'],ban_months=policy['ban_months'],
            revoke_roles=code in ('ballot_disclosure','result_manipulation'),void_election=code=='result_manipulation' and bool(severe))
    elif code=='party_fraud':
        result.update(fine=policy['fine'],void_party=True)
    elif code=='false_report':
        result.update(fine=policy['fine'])
    return result


def effect(cursor,report,kind,payload,suffix=''):
    """동일 사건의 외부 집행·통지를 중복 예약하지 않는다."""
    cursor.execute('INSERT OR IGNORE INTO election_law_effects(report_id,effect_key,kind,payload) VALUES (?,?,?,?)',
        (report,f'election-law:{report}:{kind}:{suffix}',kind,json.dumps(payload,ensure_ascii=False)))


def record_penalty(cursor,report,actor,guild,channel,kind,reason,stamp,amount=0,seconds=0,purpose='penalty'):
    """기존 제재·벌금·미납·처벌 로그 원장에 사건별 고유 집행을 기록한다."""
    action_key=-(report['id']*10+(4 if kind=='timeout' else 1 if kind=='warn' else 2 if purpose=='penalty' else 3))
    old=cursor.execute('SELECT id FROM moderation_actions WHERE message_id=?',(action_key,)).fetchone()
    if old:
        return old[0]
    user=report['target_id']
    account=cursor.execute('SELECT balance,department FROM citizens WHERE user_id=?',(user,)).fetchone()
    if account is None:
        raise ValueError('제재 대상의 보존된 시민 계좌를 찾을 수 없습니다.')
    paid=min(account['balance'],amount)
    action=insert_data(cursor,'moderation_actions',dict(message_id=action_key,guild_id=guild,channel_id=channel,
        user_id=user,rule_ids='[]',punishment_type=kind,reason=reason,source='election_law',executor_id=actor,
        department_id=account['department'],created_at=stamp,finished_at=stamp if kind!='timeout' else None,
        sanction_status='success' if kind!='timeout' else 'pending',status='success' if kind!='timeout' else 'pending',
        notice_status='pending',timeout_seconds=seconds,fine_amount=amount,fine_paid=paid,fine_due=amount-paid))
    punishment=insert_data(cursor,'punishments',dict(user_id=user,admin_id=actor,punishment_type=kind,
        reason=reason,fine=amount,duration=seconds,created_at=stamp,expires_at=stamp+seconds if seconds else None,is_automatic=0))
    cursor.execute('UPDATE moderation_actions SET punishment_id=? WHERE id=?',(punishment,action))
    if kind=='fine':
        cursor.execute('INSERT INTO financial_fines(action_id,punishment_id,user_id,assessed,paid,created_at,updated_at) VALUES (?,?,?,?,?,?,?)',
            (action,punishment,user,amount,paid,stamp,stamp))
        move_money(cursor,f'user:{user}','sink',paid,'fine',f'law-fine:{report["id"]}:{purpose}',stamp,reason)
    cursor.execute('INSERT INTO election_law_actions VALUES (?,?,?)',(report['id'],action,purpose))
    if kind!='timeout':
        log_result(cursor,'집행 완료','success',f'선거법 사건 #{report["id"]} / {purpose} / {amount} Nex',action,actor)
    return action


def adjudicate(db,ident,actor,guild,channel,confirmed,facts,reviewed_evidence,stamp,config,options=None):
    """증거 확인 후에만 금융·출마 제한·자격과 외부 집행 의무를 원자적으로 확정한다."""
    options=options or {}
    if type(confirmed) is not bool or not 1<=len(facts.strip())<=2000 or not 1<=len(reviewed_evidence.strip())<=4000:
        raise ValueError('사실 확인 결과와 실제 검토한 증거 설명을 입력하세요.')
    with transaction(db) as cursor:
        report=cursor.execute('SELECT * FROM reports WHERE id=? AND law_code IS NOT NULL',(ident,)).fetchone()
        if report is None:
            raise ValueError('해당 선거법 사건이 없습니다.')
        if report['verdict_at'] is not None:
            return json.loads(report['verdict'])
        if confirmed and report['target_id']==options.get('owner_id'):
            raise ValueError('국왕의 지위·역할은 선거법 자동 집행으로 변경하지 않습니다.')
        corrected=options.get('law_code',report['law_code'])
        if corrected not in LAW_NAMES:
            raise ValueError('최종 심사 조항을 확인하세요.')
        if corrected!=report['law_code']:
            law_audit(cursor,ident,actor,'심사 조항 정정',report['law_code']+' → '+corrected,stamp)
            cursor.execute('UPDATE reports SET law_code=? WHERE id=?',(corrected,ident))
            report=cursor.execute('SELECT * FROM reports WHERE id=?',(ident,)).fetchone()
        if confirmed and report['law_code'] in ('intentional_falsehood','false_report') and options.get('intentional') is not True:
            raise ValueError('고의성의 확인 없이는 이 조항으로 처벌할 수 없습니다. 단순 실수·의견·증거 부족은 제외하세요.')
        if not confirmed:
            result=dict(confirmed=False,reason=facts.strip())
        else:
            plan=penalty_plan(cursor,report,config,options.get('severe',False),options.get('disqualify',False))
            result=dict(confirmed=True,plan=plan,actions=[])
            reason=f'선거법 · {LAW_NAMES[report["law_code"]]} · 사건 #{ident} · {facts.strip()}'[:1000]
            for kind,amount in (('warn',0),('fine',plan['fine'])):
                if (kind=='warn' and plan['warning']) or (kind=='fine' and amount):
                    result['actions'].append(record_penalty(cursor,report,actor,guild,channel,kind,reason,stamp,amount))
            recovery=options.get('recovery_nex',0)
            if type(recovery) is not int or not 0<=recovery<=10**12:
                raise ValueError('입증된 부당 재산 환수액은 0~1조 정수 Nex로 입력하세요.')
            if recovery:
                if report['law_code'] not in ('bribery','false_report'):
                    raise ValueError('이 조항은 별도의 부당 재산 환수액을 지원하지 않습니다.')
                result['actions'].append(record_penalty(cursor,report,actor,guild,channel,'fine','입증된 부당 재산 환수 · '+reason,
                    stamp,recovery,purpose='recovery'))
            if plan['ban_months']:
                cursor.execute('INSERT OR IGNORE INTO election_candidacy_bans(user_id,starts_at,ends_at,reason,source_key) VALUES (?,?,?,?,?)',
                    (report['target_id'],stamp,month_end(stamp,plan['ban_months']),reason,f'law:{ident}'))
            if plan['disqualify']:
                candidates=cursor.execute('SELECT * FROM candidates WHERE election_id=? AND is_active=1 AND (user_id=? OR running_mate_id=?)',
                    (report['election_id'],report['target_id'],report['target_id'])).fetchall()
                result['disqualified']=[r['id'] for r in candidates]
                for candidate in candidates:
                    stop_candidate(cursor,candidate['id'],'disqualified',reason,actor,stamp)
                    effect(cursor,ident,'vacate_ticket',dict(users=[u for u in (candidate['user_id'],candidate['running_mate_id']) if u],reason=reason),str(candidate['id']))
            if report['law_code']=='unsolicited_dm' and report['reporter_id']!=report['target_id']:
                reward=config['penalties']['unsolicited_dm']['report_reward']
                move_money(cursor,'mint',f'user:{report["reporter_id"]}',reward,'election_report_reward',f'law-reward:{ident}',stamp,f'확인된 무단 DM 신고 포상 · 사건 #{ident}')
                result['reward']=reward
            if plan['timeout']:
                effect(cursor,ident,'timeout',dict(user=report['target_id'],until=stamp+plan['timeout'],reason=reason))
            if plan['delete']:
                effect(cursor,ident,'delete_messages',dict(links=options.get('delete_messages') or evidence_links(reviewed_evidence),reason=reason))
            if plan['revoke_roles']:
                effect(cursor,ident,'revoke_authority',dict(user=report['target_id'],roles=options.get('revoke_roles',[]),reason=reason))
            if plan['void_election']:
                effect(cursor,ident,'void_election',dict(election=report['election_id'],reason=reason))
            if plan['void_party']:
                reference=options.get('party_activity')
                if not isinstance(reference,dict) or type(reference.get('request_id')) is not int:
                    raise ValueError('무효로 할 정당 활동의 실제 요청 ID를 지정하세요.')
                request=cursor.execute('SELECT * FROM party_requests WHERE id=?',(reference['request_id'],)).fetchone()
                if not request or request['kind'] not in ('found','dissolve','invite'):
                    raise ValueError('창당·해산 투표·가입 초대의 실제 활동 요청을 지정하세요.')
                effect(cursor,ident,'void_party_activity',dict(reference=reference,reason=reason))
            goods=options.get('recovery_goods',[])
            roles=options.get('recovery_roles',[])
            if (goods or roles) and report['law_code']!='bribery':
                raise ValueError('부당 상품·역할 환수는 매수 사건의 입증된 대상만 지정하세요.')
            for item in goods:
                product,region,quantity=item.get('product'),item.get('region'),item.get('quantity')
                if not isinstance(product,str) or type(region) is not int or not 1<=region<=10 or type(quantity) is not int or not 0<quantity<=10**12:
                    raise ValueError('입증된 상품의 ID·지역·양수 정수 수량을 확인하세요.')
                existing=cursor.execute('SELECT quantity FROM citizen_inventory WHERE user_id=? AND product_id=? AND department=?',(report['target_id'],product,region)).fetchone()
                collected=min(existing[0] if existing else 0,quantity)
                cursor.execute('INSERT INTO election_law_goods(report_id,product_id,department,assessed,collected) VALUES (?,?,?,?,?)',(ident,product,region,quantity,collected))
                if collected:
                    cursor.execute('UPDATE citizen_inventory SET quantity=quantity-? WHERE user_id=? AND product_id=? AND department=?',(collected,report['target_id'],product,region))
            effect(cursor,ident,'recover_goods_roles',dict(user=report['target_id'],goods=goods,roles=roles,reason=reason))
        cursor.execute('''UPDATE reports SET status=?,handled_by=?,handled_at=?,result=?,review_facts=?,review_evidence=?,
            verdict=?,verdict_at=?,verdict_actor=? WHERE id=?''',
            ('confirmed' if confirmed else 'dismissed',actor,stamp,facts.strip(),facts.strip(),reviewed_evidence.strip(),json.dumps(result,ensure_ascii=False),stamp,actor,ident))
        effect(cursor,ident,'notice',dict(user=report['target_id'],confirmed=confirmed,law=LAW_NAMES[report['law_code']],facts=facts.strip(),result=result))
        law_audit(cursor,ident,actor,'선거법 심사 확정','위반 확인' if confirmed else '위반 미확인 · 신고자 자동 처벌 없음',stamp)
        return result


def lodge_appeal(db,ident,user,reason,evidence,stamp):
    """처벌 대상 본인의 이의제기를 기존 제재별 이의제기 원장과 사건에 보존한다."""
    if not 1<=len(reason.strip())<=2000 or len(evidence)>4000:
        raise ValueError('이의 사유는 1~2,000자, 자료 설명은 4,000자 이하로 입력하세요.')
    with transaction(db) as cursor:
        report=cursor.execute('SELECT * FROM reports WHERE id=? AND law_code IS NOT NULL',(ident,)).fetchone()
        if not report or report['target_id']!=user or report['status']!='confirmed':
            raise ValueError('본인의 확정된 선거법 처벌에만 이의제기할 수 있습니다.')
        if report['appeal_status'] is not None:
            return False
        cursor.execute("UPDATE reports SET appeal_reason=?,appeal_evidence=?,appeal_status='pending' WHERE id=?",(reason.strip(),evidence.strip(),ident))
        for row in cursor.execute('SELECT a.punishment_id FROM election_law_actions x JOIN moderation_actions a ON a.id=x.action_id WHERE x.report_id=?',(ident,)).fetchall():
            insert_data(cursor,'appeals',dict(punishment_id=row[0],user_id=user,reason=reason.strip(),evidence=evidence.strip(),created_at=stamp))
        law_audit(cursor,ident,user,'선거법 이의제기','원본 처분 보존 · 재심 대기',stamp)
        return True


def resolve_appeal(db,ident,actor,uphold,reason,stamp):
    """소유자가 재심한 결과로 원장을 보존하며 취소·환불·복원 의무를 확정한다."""
    if type(uphold) is not bool or not 1<=len(reason.strip())<=2000:
        raise ValueError('재심 유지/취소와 확인한 이유를 입력하세요.')
    with transaction(db) as cursor:
        report=cursor.execute('SELECT * FROM reports WHERE id=? AND law_code IS NOT NULL',(ident,)).fetchone()
        if report is None or report['appeal_status'] is None:
            raise ValueError('접수된 이의제기가 없습니다.')
        if report['appeal_status']!='pending':
            return report['appeal_status']
        status='rejected' if uphold else 'accepted'
        cursor.execute('UPDATE reports SET appeal_status=?,appeal_review=?,overturned_at=? WHERE id=?',(status,reason.strip(),None if uphold else stamp,ident))
        actions=cursor.execute('SELECT a.* FROM election_law_actions x JOIN moderation_actions a ON a.id=x.action_id WHERE x.report_id=?',(ident,)).fetchall()
        for action in actions:
            cursor.execute("UPDATE appeals SET status=?,reviewed_by=?,result=?,reviewed_at=? WHERE punishment_id=? AND status='pending'",(status,actor,reason.strip(),stamp,action['punishment_id']))
            if uphold:
                continue
            fine=cursor.execute('SELECT * FROM financial_fines WHERE action_id=?',(action['id'],)).fetchone()
            if fine:
                refund=fine['paid']-fine['refunded']
                move_money(cursor,'mint',f'user:{report["target_id"]}',refund,'election_appeal_refund',f'law-appeal:{ident}:{action["id"]}',stamp,'선거법 재심 처분 취소')
                cursor.execute('UPDATE financial_fines SET reduced=assessed,refunded=paid,updated_at=? WHERE action_id=?',(stamp,action['id']))
                cursor.execute('UPDATE moderation_actions SET fine_due=0,fine_refunded=fine_refunded+? WHERE id=?',(refund,action['id']))
            cursor.execute('UPDATE moderation_actions SET is_revoked=1,revoked_by=?,revoked_at=?,revoke_reason=? WHERE id=?',(actor,stamp,reason.strip(),action['id']))
            cursor.execute('UPDATE punishments SET is_revoked=1,revoked_by=?,revoked_at=?,revoke_reason=? WHERE id=?',(actor,stamp,reason.strip(),action['punishment_id']))
            log_result(cursor,'처벌 취소','success',f'선거법 사건 #{ident} 재심 취소',action['id'],actor)
        if not uphold:
            cursor.execute('UPDATE election_candidacy_bans SET revoked_at=? WHERE source_key=? AND revoked_at IS NULL',(stamp,f'law:{ident}'))
            cursor.execute("UPDATE election_law_effects SET status='cancelled',finished_at=? WHERE report_id=? AND status IN ('pending','uncertain')",(stamp,ident))
            for item in cursor.execute('SELECT * FROM election_law_goods WHERE report_id=?',(ident,)).fetchall():
                quantity=item['collected']-item['refunded']
                cursor.execute('INSERT OR IGNORE INTO citizen_inventory VALUES (?,?,?,0)',(report['target_id'],item['product_id'],item['department']))
                changed=cursor.execute('''UPDATE citizen_inventory SET quantity=quantity+? WHERE user_id=? AND product_id=? AND department=?
                    AND quantity<=?''',(quantity,report['target_id'],item['product_id'],item['department'],2**63-1-quantity)).rowcount
                if changed!=1:
                    raise ValueError('상품 환급 수량 상한 초과로 재심 환급을 보류했습니다.')
                cursor.execute('UPDATE election_law_goods SET refunded=collected WHERE report_id=? AND product_id=? AND department=?',(ident,item['product_id'],item['department']))
            effect(cursor,ident,'restore_roles_timeout',dict(user=report['target_id'],reason=reason.strip()))
            effect(cursor,ident,'restore_candidate',dict(user=report['target_id'],election=report['election_id'],reason=reason.strip()))
            effect(cursor,ident,'restore_party_activity',dict(reason=reason.strip()))
        effect(cursor,ident,'appeal_notice',dict(user=report['target_id'],accepted=not uphold,reason=reason.strip()))
        law_audit(cursor,ident,actor,'선거법 이의 재심 확정','원처분 유지' if uphold else '원처분 취소·기존 이력 보존',stamp)
        return status


def invalidate_election(db,ident,actor,reason,stamp):
    """원래 표·결과·추첨·납부를 삭제하지 않고 신뢰 불가 선거와 관련 임기만 무효 처리한다."""
    from util.election_results import end_official,refresh_acting
    from util.election_runtime import news
    with transaction(db) as cursor:
        election=cursor.execute('SELECT * FROM elections WHERE id=? AND cycle_key IS NOT NULL',(ident,)).fetchone()
        if not election:
            raise ValueError('무효 처리할 선거가 없습니다.')
        if election['status']=='void':
            return False
        cursor.execute("UPDATE elections SET status='void',review_pending=1,review_reason=? WHERE id=?",(reason[:1000],ident))
        cursor.execute("UPDATE election_office_transitions SET status='void' WHERE election_id=? AND status='pending'",(ident,))
        cursor.execute("UPDATE candidate_requests SET status='cancelled',decided_at=? WHERE election_id=? AND status='pending'",(stamp,ident))
        cursor.execute("UPDATE election_ballot_drafts SET status='cancelled',candidate_id=NULL,support=NULL,finished_at=? WHERE election_id=? AND status='pending'",(stamp,ident))
        for official in cursor.execute('SELECT * FROM officials WHERE election_id=? AND is_active=1',(ident,)).fetchall():
            end_official(cursor,official,stamp,'선거 결과 무효 확정')
        refresh_acting(cursor,stamp)
        news(cursor,f'election-void:{ident}',election['cycle_key'],election['revision'],'⚖️ 선거 무효 확정',
            f'{election["name"]}\n확인된 사유: {reason[:1000]}\n기존 표·결과·추첨·금융 이력은 보존합니다. 소유자가 원래 임기 안의 새 재선거 일정을 확정합니다.',stamp)
        audit_change(cursor,actor,'선거 결과 무효',f'선거 #{ident} / 원장 보존')
        return True
