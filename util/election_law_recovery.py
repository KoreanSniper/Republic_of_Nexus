"""원처분 취소와 신뢰 불가 선거 재실시를 원본 삭제 없이 처리한다."""

import json

from util.economy import move_money
from util.moderation import transaction,audit_change
from util.election_candidates import validate_ticket
from util.election_runtime import news


def restore_law_candidate(db,report,stamp):
    """취소된 처분의 후보만 자격 재검사 후 복원하고 이미 진행된 투표는 검토로 둔다."""
    from util.election_schedule import load_elections
    verdict=json.loads(report['verdict'])
    ids=verdict.get('disqualified',[])
    if not ids:
        return
    with transaction(db) as cursor:
        election=cursor.execute('SELECT * FROM elections WHERE id=?',(report['election_id'],)).fetchone()
        if election['status'] in ('finalized','void','cancelled') or stamp>=election['vote_end']:
            cursor.execute('UPDATE elections SET review_pending=1,review_reason=? WHERE id=?',('후보 처분 취소 · 기존 결과 보존 후 소유자 재선거/일정 검토 필요',election['id']))
            return
        for ident in ids:
            candidate=cursor.execute('SELECT * FROM candidates WHERE id=?',(ident,)).fetchone()
            if not candidate or candidate['is_active']:
                continue
            validate_ticket(cursor,election,candidate['user_id'],candidate['running_mate_id'],stamp,load_elections())
            cursor.execute("UPDATE candidates SET is_active=1,candidate_status='registered',inactive_at=NULL,ineligibility_reason=NULL WHERE id=?",(ident,))
            for user in (candidate['user_id'],candidate['running_mate_id']):
                if user is not None:
                    cursor.execute('INSERT INTO election_participants VALUES (?,?,?)',(election['cycle_key'],user,ident))
            ballot=cursor.execute('SELECT * FROM election_voting_rounds WHERE election_id=? AND round_no=1',(election['id'],)).fetchone()
            votes=cursor.execute('SELECT 1 FROM votes WHERE election_id=?',(election['id'],)).fetchone()
            if ballot and votes:
                cursor.execute('UPDATE elections SET review_pending=1,review_reason=? WHERE id=?',('재심 후보 복원 · 이미 표가 있어 기존 표 보존·소유자 일정/재선거 검토 필요',election['id']))
            elif ballot and not cursor.execute('SELECT 1 FROM election_ballot_options WHERE election_id=? AND round_no=1 AND candidate_id=?',(election['id'],ident)).fetchone():
                party=cursor.execute('SELECT name FROM parties WHERE id=?',(candidate['party_id'],)).fetchone()
                data={key:candidate[key] for key in ('id','user_id','running_mate_id','candidate_number','pledges')}
                data['party_name']=party[0] if party else None
                position=cursor.execute('SELECT COALESCE(MAX(position),-1)+1 FROM election_ballot_options WHERE election_id=? AND round_no=1',(election['id'],)).fetchone()[0]
                cursor.execute('INSERT INTO election_ballot_options VALUES (?,1,?,?,?)',(election['id'],ident,position,json.dumps(data,ensure_ascii=False)))
                count=cursor.execute('SELECT COUNT(*) FROM election_ballot_options WHERE election_id=? AND round_no=1',(election['id'],)).fetchone()[0]
                cursor.execute('UPDATE election_voting_rounds SET mode=? WHERE election_id=? AND round_no=1',('approval' if count==1 else 'plurality',election['id']))
        audit_change(cursor,report['verdict_actor'],'재심 후보 자격 복원',f'선거 #{election["id"]} / 사건 #{report["id"]}')


def create_rerun(db,ident,schedule,refund_unreturned,actor,stamp):
    """명시적으로 무효 확정된 선거만 새 ID·원래 잔여 임기로 재실시한다."""
    required=('registration_start','registration_end','debate','campaign_end','vote_start','vote_end','result')
    if type(refund_unreturned) is not bool or any(type(schedule.get(key)) is not int for key in required):
        raise ValueError('재선거 일정과 기존 미반환 등록비 처리 선택을 확인하세요.')
    if schedule['registration_start']<=stamp or any(schedule[a]>=schedule[b] for a,b in zip(required,required[1:])):
        raise ValueError('현재 이후 후보 등록·토론·운동 종료·투표·개표 순서를 확인하세요.')
    with transaction(db) as cursor:
        source=cursor.execute("SELECT * FROM elections WHERE id=? AND status='void'",(ident,)).fetchone()
        if source is None or schedule['result']>=source['term_end']:
            raise ValueError('무효 확정된 원선거의 원래 임기 종료 전 개표 일정만 지정할 수 있습니다.')
        if cursor.execute("SELECT 1 FROM elections WHERE source_election_id=? AND contest_kind='rerun' AND status NOT IN ('void','cancelled')",(ident,)).fetchone():
            raise ValueError('해당 선거의 재선거가 이미 개설되어 있습니다.')
        if refund_unreturned:
            rows=cursor.execute('''SELECT f.* FROM candidate_fee_payments f JOIN candidates c ON c.id=f.candidate_id
                WHERE c.election_id=? AND c.candidate_status IN ('registered','winner','loser')''',(ident,)).fetchall()
            for payment in rows:
                earned=payment['amount']*10-(payment['refunded_tenths'] or 0)
                if earned<=0:
                    continue
                cursor.execute('INSERT OR IGNORE INTO election_refund_fractions(user_id) VALUES (?)',(payment['user_id'],))
                carry=cursor.execute('SELECT tenths FROM election_refund_fractions WHERE user_id=?',(payment['user_id'],)).fetchone()[0]
                paid,remainder=divmod(earned+carry,10)
                move_money(cursor,'mint',f'user:{payment["user_id"]}',paid,'election_void_fee_refund',f'void-fee:{ident}:{payment["candidate_id"]}:{payment["user_id"]}',stamp,'소유자 승인 무효 선거 유효 후보 등록비 미반환액 정산')
                cursor.execute('UPDATE election_refund_fractions SET tenths=? WHERE user_id=?',(remainder,payment['user_id']))
                cursor.execute('UPDATE candidate_fee_payments SET refunded_tenths=amount*10,paid_refund=COALESCE(paid_refund,0)+?,refunded_at=? WHERE candidate_id=? AND user_id=?',
                    (paid,stamp,payment['candidate_id'],payment['user_id']))
        cycle=f'{source["cycle_key"][:7]}-r{ident}-{stamp}'
        schedule={**schedule,'notice':stamp,'campaign_start':schedule['registration_end'],'term_start':schedule['result'],'term_end':source['term_end']}
        cursor.execute('''INSERT INTO elections(name,election_type,department,campaign_start,early_vote_start,vote_start,vote_end,
            created_at,cycle_key,registration_start,registration_end,campaign_end,debate_at,result_at,term_start,term_end,
            schedule_json,contest_kind,regular_cycle,source_election_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (source['name']+' 재선거',source['election_type'],source['department'],schedule['campaign_start'],schedule['vote_start'],schedule['vote_start'],
             schedule['vote_end'],stamp,cycle,schedule['registration_start'],schedule['registration_end'],schedule['campaign_end'],schedule['debate'],schedule['result'],
             schedule['term_start'],source['term_end'],json.dumps(schedule),'rerun',source['regular_cycle'] or source['cycle_key'][:7],ident))
        new_id=cursor.lastrowid
        news(cursor,f'rerun-created:{new_id}',cycle,1,'🗳️ 재선거 개설',f'원선거 #{ident} → 재선거 #{new_id}\n기존 표·추첨·결과·금융 원장은 보존합니다.\n후보는 새 등록·동의·등록비 절차를 거칩니다.\n기존 유효 후보 미반환액 전액 정산: {"승인" if refund_unreturned else "기존 원장 유지"}\n원래 임기 종료: <t:{source["term_end"]}:F>',stamp)
        audit_change(cursor,actor,'기록 보존 재선거 개설',f'원선거 #{ident} / 새 선거 #{new_id} / 미반환액 정산 {refund_unreturned}')
        return new_id
