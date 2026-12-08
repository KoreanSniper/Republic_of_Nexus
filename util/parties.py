"""기존 정당·시민·경제 원장을 보존하며 정당 동의와 운영을 처리한다."""

import json
import re
import unicodedata

from util.db_utils import add_column
from util.economy import active_account, move_money, prior_request, save_request
from util.moderation import transaction, audit_change


def migrate_parties(db):
    """기존 정당 테이블에 변경 시각과 재시작 가능한 동의·투표 기록을 추가한다."""
    with transaction(db) as cursor:
        add_column(cursor,'parties','renamed_at','INTEGER')
        cursor.execute('''CREATE TABLE IF NOT EXISTS party_requests(
            id INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL,actor_id INTEGER NOT NULL,
            party_id INTEGER REFERENCES parties(id),target_id INTEGER,payload TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',created_at INTEGER NOT NULL,due_at INTEGER,
            request_key TEXT NOT NULL UNIQUE,result TEXT NOT NULL DEFAULT '{}')''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS party_consents(
            request_id INTEGER NOT NULL REFERENCES party_requests(id),user_id INTEGER NOT NULL,
            decision TEXT NOT NULL DEFAULT 'pending',decided_at INTEGER,
            PRIMARY KEY(request_id,user_id))''')
        cursor.execute('CREATE INDEX IF NOT EXISTS party_requests_due ON party_requests(status,due_at)')
        add_column(cursor,'mailbox_messages','party_request_id','INTEGER REFERENCES party_requests(id)')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS party_mail_once ON mailbox_messages(party_request_id,recipient_id) WHERE party_request_id IS NOT NULL')


def party(cursor,ident):
    """운영 중인 정당만 반환하며 해산된 정당의 재산과 기록은 변경하지 않는다."""
    row=cursor.execute('SELECT * FROM parties WHERE id=? AND is_active=1',(ident,)).fetchone()
    if row is None:
        raise ValueError('운영 중인 정당을 찾을 수 없습니다.')
    return row


def membership(cursor,user):
    """시민의 현재 운영 중인 정당 소속을 조회한다."""
    return cursor.execute('SELECT p.* FROM parties p JOIN party_members m ON m.party_id=p.id WHERE m.user_id=? AND p.is_active=1',(user,)).fetchone()


def leader(cursor,ident,user):
    """대표 권한을 실행 직전에 확인한다."""
    row=party(cursor,ident)
    if row['leader_id']!=user:
        raise ValueError('정당 대표만 사용할 수 있습니다.')
    return row


def party_name(value):
    """정당명을 정규화하고 표시 제한에 맞게 검사한다."""
    value=unicodedata.normalize('NFKC',value).strip()
    if not 1<=len(value)<=60 or any(unicodedata.category(c).startswith('C') for c in value):
        raise ValueError('정당명은 제어문자 없이 1~60자로 입력하세요.')
    return value


def party_color(value):
    """정당 색상을 여섯 자리 RGB 표기로 검증한다."""
    if not re.fullmatch(r'#?[0-9a-fA-F]{6}',value):
        raise ValueError('색상은 #3498DB 같은 여섯 자리 HEX로 입력하세요.')
    return '#'+value.lstrip('#').upper()


def unique_name(cursor,name,exclude=None):
    """과거 정당명까지 포함하여 정규화된 대소문자 중복을 방지한다."""
    if any(party_name(r['name']).casefold()==name.casefold() and r['id']!=exclude
           for r in cursor.execute('SELECT id,name FROM parties')):
        raise ValueError('이미 사용 중이거나 보관된 정당명입니다.')


def create_request(cursor,kind,actor,ident,target,payload,key,stamp,recipients,due=None):
    """동의 요청과 수신자별 기존 우편을 같은 트랜잭션에 저장한다."""
    old=cursor.execute('SELECT id FROM party_requests WHERE request_key=?',(key,)).fetchone()
    if old:
        return old['id']
    request=cursor.execute('INSERT INTO party_requests(kind,actor_id,party_id,target_id,payload,created_at,due_at,request_key) VALUES (?,?,?,?,?,?,?,?)',
        (kind,actor,ident,target,json.dumps(payload,ensure_ascii=False),stamp,due,key)).lastrowid
    for user in sorted(set(recipients)):
        cursor.execute('INSERT INTO party_consents(request_id,user_id) VALUES (?,?)',(request,user))
        cursor.execute("INSERT INTO mailbox_messages(recipient_id,kind,payload,created_at,party_request_id) VALUES (?,'party_request',?,?,?)",
            (user,json.dumps({'request_id':request},ensure_ascii=False),stamp,request))
    audit_change(cursor,actor,'정당 요청 생성',f'{kind} #{request} / 정당 {ident}')
    return request


def propose_founding(db,actor,name,color,description,founders,key,stamp,rules):
    """시민 공동 창당 신청을 저장하며 전원 동의 전에는 비용을 차감하지 않는다."""
    name,color=party_name(name),party_color(color)
    founders=sorted(set(founders)|{actor})
    if len(description)>1000 or len(founders)<rules['minimum_founders']:
        raise ValueError(f"소개는 1,000자 이하, 창당 인원은 대표 포함 {rules['minimum_founders']}명 이상이어야 합니다.")
    with transaction(db) as cursor:
        old=cursor.execute('SELECT id FROM party_requests WHERE request_key=?',(key,)).fetchone()
        if old:
            return old['id']
        unique_name(cursor,name)
        if cursor.execute('SELECT count(*) FROM parties WHERE is_active=1').fetchone()[0]>=rules['maximum']:
            raise ValueError('등록 가능한 정당 수가 가득 찼습니다.')
        for user in founders:
            active_account(cursor,user)
            if membership(cursor,user):
                raise ValueError('이미 정당에 소속된 창당 참여자가 있습니다.')
        ident=create_request(cursor,'found',actor,None,None,dict(name=name,color=color,description=description,fee=rules['founding_fee']),key,stamp,founders)
        cursor.execute("UPDATE party_consents SET decision='accepted',decided_at=? WHERE request_id=? AND user_id=?",(stamp,ident,actor))
        return ident


def propose_party(db,actor,kind,target,key,stamp,rules,message=''):
    """대표의 초대·양도·해산 투표를 실행 가능한 상태로 저장한다."""
    if kind not in ('invite','transfer','dissolve'):
        raise ValueError('알 수 없는 정당 요청입니다.')
    with transaction(db) as cursor:
        old=cursor.execute('SELECT id FROM party_requests WHERE request_key=?',(key,)).fetchone()
        if old:
            return old['id']
        active_account(cursor,actor)
        current=membership(cursor,actor)
        if current is None:
            raise ValueError('소속 정당이 없습니다.')
        leader(cursor,current['id'],actor)
        due=None
        if kind=='dissolve':
            if cursor.execute("SELECT 1 FROM party_requests WHERE party_id=? AND kind='dissolve' AND status='pending'",(current['id'],)).fetchone():
                raise ValueError('이미 진행 중인 해산 투표가 있습니다.')
            recipients=[r[0] for r in cursor.execute('SELECT user_id FROM party_members WHERE party_id=?',(current['id'],))]
            due=stamp+rules['dissolution_hours']*3600
        else:
            active_account(cursor,target)
            if target==actor:
                raise ValueError('자신에게 요청할 수 없습니다.')
            member=membership(cursor,target)
            if (kind=='invite' and member) or (kind=='transfer' and (not member or member['id']!=current['id'])):
                raise ValueError('초대 대상은 무소속 시민, 대표 양도 대상은 같은 정당원이어야 합니다.')
            recipients=[target]
        return create_request(cursor,kind,actor,current['id'],target,dict(message=message[:1000],name=current['name']),key,stamp,recipients,due)


def decide_request(db,ident,user,accept,stamp,rules):
    """본인의 동의를 기록하고 최종 재검사·결제·소속 변경을 원자적으로 확정한다."""
    with transaction(db) as cursor:
        row=cursor.execute('SELECT * FROM party_requests WHERE id=?',(ident,)).fetchone()
        consent=cursor.execute('SELECT * FROM party_consents WHERE request_id=? AND user_id=?',(ident,user)).fetchone()
        if row is None or consent is None:
            raise ValueError('본인에게 도착한 정당 요청이 아닙니다.')
        if row['status']!='pending':
            return row['status']
        if row['due_at'] is not None and stamp>=row['due_at']:
            raise ValueError('투표가 종료되었습니다.')
        active_account(cursor,user)
        if row['kind']=='dissolve':
            current=membership(cursor,user)
            if current is None or current['id']!=row['party_id']:
                raise ValueError('현재 해당 정당원만 투표할 수 있습니다.')
        elif consent['decision']!='pending':
            return 'pending'
        cursor.execute('UPDATE party_consents SET decision=?,decided_at=? WHERE request_id=? AND user_id=?',('accepted' if accept else 'rejected',stamp,ident,user))
        audit_change(cursor,user,'정당 동의·투표',f'요청 #{ident} / {accept}')
        if row['kind']=='dissolve':
            return 'pending'
        if not accept:
            cursor.execute("UPDATE party_requests SET status='rejected' WHERE id=?",(ident,))
            return 'rejected'
        payload=json.loads(row['payload'])
        result={}
        if row['kind']=='found':
            consents=cursor.execute('SELECT * FROM party_consents WHERE request_id=?',(ident,)).fetchall()
            if any(r['decision']!='accepted' for r in consents):
                return 'pending'
            if len(consents)<rules['minimum_founders'] or cursor.execute('SELECT count(*) FROM parties WHERE is_active=1').fetchone()[0]>=rules['maximum']:
                raise ValueError('창당 인원 또는 정당 수 제한을 다시 확인하세요.')
            unique_name(cursor,payload['name'])
            for person in consents:
                active_account(cursor,person['user_id'])
                if membership(cursor,person['user_id']):
                    raise ValueError('창당 참여자가 다른 정당에 가입했습니다.')
            move_money(cursor,f"user:{row['actor_id']}",'sink',payload['fee'],'party_founding',f'party:{ident}:found',stamp,payload['name'])
            party_id=cursor.execute('INSERT INTO parties(name,short_name,leader_id,description,color,created_at) VALUES (?,?,?,?,?,?)',
                (payload['name'],f'party-{ident}',row['actor_id'],payload['description'],payload['color'],stamp)).lastrowid
            for person in consents:
                cursor.execute('INSERT INTO party_members(user_id,party_id,position,joined_at) VALUES (?,?,?,?)',
                    (person['user_id'],party_id,'대표' if person['user_id']==row['actor_id'] else '당원',stamp))
            cursor.execute('UPDATE party_requests SET party_id=? WHERE id=?',(party_id,ident))
            result={'party_id':party_id}
        else:
            active_account(cursor,row['actor_id'])
            current=leader(cursor,row['party_id'],row['actor_id'])
            member=membership(cursor,user)
            if row['kind']=='invite':
                if member:
                    raise ValueError('이미 다른 정당에 소속되어 있습니다.')
                cursor.execute('INSERT INTO party_members(user_id,party_id,joined_at) VALUES (?,?,?)',(user,current['id'],stamp))
            elif row['kind']=='transfer':
                if member is None or member['id']!=current['id']:
                    raise ValueError('현재 같은 정당원에게만 양도할 수 있습니다.')
                cursor.execute('UPDATE parties SET leader_id=? WHERE id=?',(user,current['id']))
                cursor.execute("UPDATE party_members SET position=CASE WHEN user_id=? THEN '대표' ELSE '당원' END WHERE party_id=? AND user_id IN (?,?)",(user,current['id'],user,row['actor_id']))
        cursor.execute("UPDATE party_requests SET status='accepted',result=? WHERE id=?",(json.dumps(result),ident))
        audit_change(cursor,user,'정당 요청 확정',f"{row['kind']} #{ident} / {result}")
        return 'accepted'


def finish_dissolutions(db,stamp):
    """기한이 지난 해산 투표를 한 번만 집계하고 과거 정당 재산·이력은 보관한다."""
    with transaction(db) as cursor:
        rows=cursor.execute("SELECT * FROM party_requests WHERE kind='dissolve' AND status='pending' AND due_at<=? ORDER BY due_at,id",(stamp,)).fetchall()
        for row in rows:
            votes=cursor.execute('SELECT decision,count(*) FROM party_consents WHERE request_id=? GROUP BY decision',(row['id'],)).fetchall()
            counts={r[0]:r[1] for r in votes}
            total=sum(counts.values())
            current=cursor.execute('SELECT * FROM parties WHERE id=?',(row['party_id'],)).fetchone()
            passed=bool(total and counts.get('accepted',0)*3>=total and current and current['is_active'])
            if passed:
                members=[dict(member) for member in cursor.execute('SELECT * FROM party_members WHERE party_id=?',(row['party_id'],)).fetchall()]
                cursor.execute('UPDATE parties SET is_active=0 WHERE id=?',(row['party_id'],))
                cursor.execute('DELETE FROM party_members WHERE party_id=?',(row['party_id'],))
                cursor.execute("UPDATE party_requests SET status='cancelled' WHERE party_id=? AND status='pending' AND id<>?",(row['party_id'],row['id']))
            result=dict(yes=counts.get('accepted',0),total=total,passed=passed)
            if passed:
                result['members_before']=members
            cursor.execute('UPDATE party_requests SET status=?,result=? WHERE id=?',('accepted' if passed else 'rejected',json.dumps(result),row['id']))
            audit_change(cursor,row['actor_id'],'정당 해산 투표 종료',f"#{row['id']} / {result}")
        return len(rows)


def change_membership(db,user,kind,stamp,name=None,target=None):
    """가입·탈퇴·추방을 현재 소속과 대표 권한에 따라 처리한다."""
    if kind not in ('join','leave','kick'):
        raise ValueError('알 수 없는 소속 변경입니다.')
    with transaction(db) as cursor:
        active_account(cursor,user)
        current=membership(cursor,user)
        if kind=='join':
            if current:
                raise ValueError('한 시민은 하나의 정당에만 가입할 수 있습니다.')
            matched=[r for r in cursor.execute('SELECT * FROM parties WHERE is_active=1') if party_name(r['name']).casefold()==party_name(name).casefold()]
            if not matched:
                raise ValueError('해당 정당이 없습니다.')
            ident=matched[0]['id']
            cursor.execute('INSERT INTO party_members(user_id,party_id,joined_at) VALUES (?,?,?)',(user,ident,stamp))
        else:
            if current is None:
                raise ValueError('소속 정당이 없습니다.')
            victim=user if kind=='leave' else target
            if kind!='leave':
                leader(cursor,current['id'],user)
            if victim==current['leader_id']:
                raise ValueError('대표는 먼저 대표 권한을 양도해야 합니다.')
            if cursor.execute('DELETE FROM party_members WHERE party_id=? AND user_id=?',(current['id'],victim)).rowcount!=1:
                raise ValueError('해당 정당원이 없습니다.')
        audit_change(cursor,user,f'정당 {kind}',f'{name or current["name"]} / {target or user}')


def edit_party(db,user,name,color,description,key,stamp,rules):
    """대표의 정보 수정과 이름 변경 비용·주간 간격을 같은 거래로 기록한다."""
    parameters=dict(name=name,color=color,description=description)
    with transaction(db) as cursor:
        old=prior_request(cursor,key,'party-edit',user,parameters)
        if old is not None:
            return old
        active_account(cursor,user)
        current=membership(cursor,user)
        if current is None:
            raise ValueError('소속 정당이 없습니다.')
        leader(cursor,current['id'],user)
        name=party_name(name) if name is not None else current['name']
        color=party_color(color) if color is not None else current['color']
        description=current['description'] if description is None else description
        if len(description or '')>1000:
            raise ValueError('소개는 1,000자 이하로 입력하세요.')
        if name!=current['name']:
            unique_name(cursor,name,current['id'])
            if current['renamed_at'] is not None and stamp<current['renamed_at']+rules['rename_cooldown_days']*86400:
                raise ValueError('이름 변경 후 7일이 지나야 다시 변경할 수 있습니다.')
            move_money(cursor,f'user:{user}','sink',rules['rename_fee'],'party_rename',key,stamp,name)
            cursor.execute('UPDATE parties SET renamed_at=? WHERE id=?',(stamp,current['id']))
        cursor.execute('UPDATE parties SET name=?,color=?,description=? WHERE id=?',(name,color,description,current['id']))
        result={'party_id':current['id']}
        audit_change(cursor,user,'정당 정보 수정',f'{current["id"]} / {name}')
        save_request(cursor,key,'party-edit',user,parameters,result,stamp)
        return result


def donate_party(db,user,amount,key,stamp):
    """실제 개인 계좌의 Nex를 소속 정당 계좌로만 이전한다."""
    with transaction(db) as cursor:
        old=prior_request(cursor,key,'party-donate',user,{'amount':amount})
        if old is not None:
            return old
        active_account(cursor,user)
        current=membership(cursor,user)
        if current is None:
            raise ValueError('소속 정당이 없습니다.')
        from util.economy import validate_amount
        validate_amount(amount)
        move_money(cursor,f'user:{user}',f'party:{current["id"]}',amount,'party_donation',key,stamp,current['name'])
        result={'party_id':current['id'],'amount':amount}
        save_request(cursor,key,'party-donate',user,{'amount':amount},result,stamp)
        audit_change(cursor,user,'정당 기부',f'{current["id"]} / {amount} Nex')
        return result
