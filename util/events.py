"""관리자 비정기 이벤트와 참가 상태를 원자적으로 저장한다."""

from datetime import datetime
import json
import time

from util.moderation import transaction,audit_change
from util.national_calendar import KST


def migrate_events(db):
    """기존 시민·재산 테이블을 변경하지 않고 이벤트와 참가 원장을 추가한다."""
    with db:
        db.executescript('''CREATE TABLE IF NOT EXISTS irregular_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,message_id INTEGER,
            title TEXT NOT NULL,description TEXT NOT NULL,reward_type TEXT NOT NULL,reward_name TEXT NOT NULL,deadline INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN','CLOSED','DELETED')),
            creator_id INTEGER NOT NULL,created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL,request_key TEXT NOT NULL UNIQUE,
            revision INTEGER NOT NULL DEFAULT 1,render_revision INTEGER NOT NULL DEFAULT 1,dirty INTEGER NOT NULL DEFAULT 1,retry_at INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS irregular_event_members(event_id INTEGER NOT NULL REFERENCES irregular_events(id),user_id INTEGER NOT NULL,
                joined INTEGER NOT NULL CHECK(joined IN (0,1)),revision INTEGER NOT NULL DEFAULT 1,joined_at INTEGER NOT NULL,updated_at INTEGER NOT NULL,
                PRIMARY KEY(event_id,user_id));
            CREATE INDEX IF NOT EXISTS irregular_event_due ON irregular_events(status,deadline);
            CREATE INDEX IF NOT EXISTS irregular_event_render ON irregular_events(guild_id,dirty,retry_at);''')
        db.executescript('''CREATE TABLE IF NOT EXISTS irregular_event_settlements(
            event_id INTEGER PRIMARY KEY REFERENCES irregular_events(id),plan TEXT,status TEXT NOT NULL,
            error TEXT NOT NULL DEFAULT '',retry_at INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS irregular_event_rewards(
            event_id INTEGER NOT NULL REFERENCES irregular_events(id),user_id INTEGER NOT NULL,
            paid_at INTEGER,error TEXT NOT NULL DEFAULT '',retry_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(event_id,user_id));''')


def event_values(title,description,reward_type,reward_name,deadline,now=None):
    """모달 문자열과 한국 시간 기한을 검증하고 저장할 값으로 정리한다."""
    now=int(time.time()) if now is None else now
    values=[value.strip() for value in (title,description,reward_type,reward_name)]
    if any(not value for value in values):raise ValueError('제목·설명·보상 종류·보상 이름을 모두 입력해주세요.')
    if any(len(value)>limit for value,limit in zip(values,(180,3000,80,150))):raise ValueError('이벤트 입력 길이를 확인해주세요.')
    try:stamp=int(datetime.strptime(deadline.strip(),'%Y-%m-%d %H:%M').replace(tzinfo=KST).timestamp())
    except ValueError:raise ValueError('기한은 한국 시간 YYYY-MM-DD HH:MM 형식으로 입력하세요. 예: 2026-12-25 22:00') from None
    if stamp<=now:raise ValueError('이벤트 기한은 현재 시각보다 뒤여야 합니다.')
    return dict(title=values[0],description=values[1],reward_type=values[2],reward_name=values[3],deadline=stamp)


class EventService:
    """Discord API와 분리하여 이벤트 편집·참가·취소를 확정한다."""

    def __init__(self,db):
        """호출자가 제공한 운영 또는 임시 DB만 사용한다."""
        self.db=db

    def get(self,ident):
        """현재 이벤트와 참가 인원을 함께 조회한다."""
        row=self.db.execute('''SELECT e.*,(SELECT count(*) FROM irregular_event_members m WHERE m.event_id=e.id AND m.joined=1) participants
            FROM irregular_events e WHERE e.id=?''',(ident,)).fetchone()
        if not row:raise ValueError('해당 이벤트가 없습니다. Embed 하단의 이벤트 번호를 확인해주세요.')
        result=dict(row)
        settlement=self.db.execute('SELECT * FROM irregular_event_settlements WHERE event_id=?',(ident,)).fetchone()
        result.update(reward_status=settlement['status'] if settlement else None,reward_error=settlement['error'] if settlement else '',
            reward_total=self.db.execute('SELECT count(*) FROM irregular_event_rewards WHERE event_id=?',(ident,)).fetchone()[0],
            reward_paid=self.db.execute('SELECT count(*) FROM irregular_event_rewards WHERE event_id=? AND paid_at IS NOT NULL',(ident,)).fetchone()[0])
        return result

    def create(self,actor,guild,channel,key,values,now=None):
        """중복 생성 요청을 재사용하고 이벤트 생성 이력을 감사 기록에 남긴다."""
        now=int(time.time()) if now is None else now
        with transaction(self.db) as cursor:
            previous=cursor.execute('SELECT id FROM irregular_events WHERE request_key=?',(str(key),)).fetchone()
            if previous:return self.get(previous[0])
            if values['deadline']<=now:raise ValueError('이벤트 기한이 지났습니다.')
            cursor.execute('''INSERT INTO irregular_events(guild_id,channel_id,title,description,reward_type,reward_name,deadline,creator_id,created_at,updated_at,request_key)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)''',(guild,channel,values['title'],values['description'],values['reward_type'],values['reward_name'],values['deadline'],actor,now,now,str(key)))
            ident=cursor.lastrowid;audit_change(cursor,actor,'이벤트 생성',json.dumps(values,ensure_ascii=False),target_id=ident)
        return self.get(ident)

    def edit(self,ident,actor,revision,values,now=None):
        """참가 현황은 보존하고 관리자에게 표시한 내용 판본만 수정한다."""
        now=int(time.time()) if now is None else now
        with transaction(self.db) as cursor:
            if values['deadline']<=now:raise ValueError('이벤트 기한이 지났습니다.')
            before=cursor.execute('SELECT * FROM irregular_events WHERE id=?',(ident,)).fetchone()
            settlement=cursor.execute('SELECT plan FROM irregular_event_settlements WHERE event_id=?',(ident,)).fetchone()
            if settlement and settlement[0]:raise ValueError('보상 지급이 시작된 이벤트는 수정할 수 없습니다.')
            cursor.execute('DELETE FROM irregular_event_settlements WHERE event_id=?',(ident,))
            changed=cursor.execute('''UPDATE irregular_events SET title=?,description=?,reward_type=?,reward_name=?,deadline=?,status='OPEN',
                updated_at=?,revision=revision+1,render_revision=render_revision+1,dirty=1,retry_at=0 WHERE id=? AND revision=? AND status<>'DELETED' ''',
                (values['title'],values['description'],values['reward_type'],values['reward_name'],values['deadline'],now,ident,revision)).rowcount
            if not changed:raise ValueError('다른 관리자가 수정했거나 삭제된 이벤트입니다. 수정 명령을 다시 실행해주세요.')
            differences={key:{'이전':before[key],'이후':value} for key,value in values.items() if before and key in before.keys() and before[key]!=value}
            audit_change(cursor,actor,'이벤트 수정',json.dumps(differences,ensure_ascii=False),target_id=ident)
        return self.get(ident)

    def delete(self,ident,actor,revision):
        """이벤트를 종료 상태로 보관하여 참가 기록을 잃지 않고 게시물 삭제를 예약한다."""
        with transaction(self.db) as cursor:
            settlement=cursor.execute('SELECT status,plan FROM irregular_event_settlements WHERE event_id=?',(ident,)).fetchone()
            if settlement and settlement[1] and settlement[0]!='COMPLETE':raise ValueError('보상 지급 중에는 이벤트를 삭제할 수 없습니다.')
            changed=cursor.execute("UPDATE irregular_events SET status='DELETED',revision=revision+1,render_revision=render_revision+1,dirty=1,retry_at=0 WHERE id=? AND revision=? AND status<>'DELETED'",(ident,revision)).rowcount
            if not changed:raise ValueError('이미 변경되거나 삭제된 이벤트입니다.')
            audit_change(cursor,actor,'이벤트 삭제',f'이벤트 #{ident}',target_id=ident)

    def join_or_confirm(self,ident,user,guild,now=None):
        """미참가자는 참가시키고 기존 참가자는 취소 확인용 판본을 반환한다."""
        now=int(time.time()) if now is None else now
        with transaction(self.db) as cursor:
            event=cursor.execute('SELECT * FROM irregular_events WHERE id=?',(ident,)).fetchone()
            if not event or event['guild_id']!=guild or event['status']!='OPEN' or event['deadline']<=now:raise ValueError('참가 접수가 종료된 이벤트입니다.')
            member=cursor.execute('SELECT * FROM irregular_event_members WHERE event_id=? AND user_id=?',(ident,user)).fetchone()
            if member and member['joined']:return False,member['revision']
            cursor.execute('''INSERT INTO irregular_event_members(event_id,user_id,joined,joined_at,updated_at) VALUES (?,?,1,?,?)
                ON CONFLICT(event_id,user_id) DO UPDATE SET joined=1,revision=revision+1,joined_at=excluded.joined_at,updated_at=excluded.updated_at''',(ident,user,now,now))
            cursor.execute('UPDATE irregular_events SET dirty=1,render_revision=render_revision+1 WHERE id=?',(ident,))
        return True,None

    def withdraw(self,ident,user,revision,now=None):
        """확인창 이후 재참가한 기록을 잘못 취소하지 않도록 판본을 비교한다."""
        now=int(time.time()) if now is None else now
        with transaction(self.db) as cursor:
            event=cursor.execute('SELECT status,deadline FROM irregular_events WHERE id=?',(ident,)).fetchone()
            if not event or event['status']!='OPEN' or event['deadline']<=now:raise ValueError('이벤트 접수가 종료되었습니다.')
            changed=cursor.execute('UPDATE irregular_event_members SET joined=0,revision=revision+1,updated_at=? WHERE event_id=? AND user_id=? AND joined=1 AND revision=?',(now,ident,user,revision)).rowcount
            if not changed:raise ValueError('참가 상태가 변경되었습니다. 이벤트의 참가 버튼에서 다시 확인해주세요.')
            cursor.execute('UPDATE irregular_events SET dirty=1,render_revision=render_revision+1 WHERE id=?',(ident,))

    def pending(self,guild,now):
        """오프라인 중 지난 접수 기한을 종료하고 화면 갱신 대기열을 반환한다."""
        with transaction(self.db) as cursor:
            cursor.execute("UPDATE irregular_events SET status='CLOSED',revision=revision+1,render_revision=render_revision+1,dirty=1 WHERE guild_id=? AND status='OPEN' AND deadline<=?",(guild,now))
            return [row[0] for row in cursor.execute('SELECT id FROM irregular_events WHERE guild_id=? AND dirty=1 AND retry_at<=? ORDER BY id LIMIT 10',(guild,now))]

    def reward_due(self,guild,now):
        """이미 접수 종료된 과거 이벤트까지 미지급 정산 대상으로 찾는다."""
        return [r[0] for r in self.db.execute('''SELECT e.id FROM irregular_events e LEFT JOIN irregular_event_settlements s ON s.event_id=e.id
            WHERE e.guild_id=? AND e.status='CLOSED' AND (s.event_id IS NULL OR (s.status<>'COMPLETE' AND s.retry_at<=?)) ORDER BY e.id LIMIT 10''',(guild,now))]

    def prepare_rewards(self,ident,plan):
        """종료 시 참가자와 보상 정의를 고정하여 재시작 이후에도 같은 보상을 지급한다."""
        with transaction(self.db) as cursor:
            previous=cursor.execute('SELECT plan FROM irregular_event_settlements WHERE event_id=?',(ident,)).fetchone()
            if previous and previous[0]:return json.loads(previous[0])
            if self.get(ident)['status']!='CLOSED':raise ValueError('접수가 종료된 이벤트만 정산할 수 있습니다.')
            if plan.get('definition'):
                definition=plan['definition']
                existing=cursor.execute('SELECT definition FROM content_items WHERE id=?',(plan['item'],)).fetchone()
                if existing and json.loads(existing[0])!=definition:raise ValueError('이벤트 칭호 정의가 기존 데이터와 충돌합니다.')
                cursor.execute('INSERT INTO content_items(id,definition,active) VALUES (?,?,1) ON CONFLICT(id) DO UPDATE SET active=1',
                    (plan['item'],json.dumps(definition,ensure_ascii=False)))
            cursor.execute("INSERT OR REPLACE INTO irregular_event_settlements(event_id,plan,status) VALUES (?,?,'PENDING')",(ident,json.dumps(plan)))
            cursor.execute('INSERT OR IGNORE INTO irregular_event_rewards(event_id,user_id) SELECT event_id,user_id FROM irregular_event_members WHERE event_id=? AND joined=1',(ident,))
            self.touch(cursor,ident)
        return plan

    def touch(self,cursor,ident):
        """정산 상태가 바뀐 이벤트 화면을 갱신하도록 표시한다."""
        cursor.execute('UPDATE irregular_events SET dirty=1,render_revision=render_revision+1 WHERE id=?',(ident,))

    def reward_error(self,ident,error,now,user=None):
        """지급 실패를 보존하고 다른 참가자의 지급과 다음 재시도를 허용한다."""
        with transaction(self.db) as cursor:
            if user is None:
                cursor.execute("INSERT INTO irregular_event_settlements(event_id,status,error,retry_at) VALUES (?,'ERROR',?,?) ON CONFLICT(event_id) DO UPDATE SET error=excluded.error,status='ERROR',retry_at=excluded.retry_at",(ident,error[:300],now+60))
            else:
                cursor.execute('UPDATE irregular_event_rewards SET error=?,retry_at=? WHERE event_id=? AND user_id=? AND paid_at IS NULL',(error[:300],now+60,ident,user))
                cursor.execute('UPDATE irregular_event_settlements SET error=?,retry_at=? WHERE event_id=?',(error[:300],now+60,ident))
            self.touch(cursor,ident)

    def pay(self,ident,user,plan,now,content=None):
        """보상과 참가자별 지급 완료 기록을 같은 트랜잭션으로 확정한다."""
        from util.economy import move_money
        with transaction(self.db) as cursor:
            row=cursor.execute('SELECT paid_at FROM irregular_event_rewards WHERE event_id=? AND user_id=?',(ident,user)).fetchone()
            if row is None or row[0] is not None:return False
            key=f'event-reward:{ident}:{user}'
            if plan['kind']=='nex':move_money(cursor,'mint',f'user:{user}',plan['amount'],'event_reward',key,now,note=f'이벤트 #{ident} 참가 보상')
            elif plan['kind']=='item':content.change(cursor,user,plan['item'],1,key,'이벤트 보상',now)
            elif plan['kind']!='role':raise ValueError('지원하지 않는 보상입니다.')
            cursor.execute("UPDATE irregular_event_rewards SET paid_at=?,error='' WHERE event_id=? AND user_id=?",(now,ident,user))
            self.touch(cursor,ident)
        return True

    def finish_rewards(self,ident):
        """모든 참가자에게 보상이 지급된 경우에만 정산을 완료한다."""
        with transaction(self.db) as cursor:
            left=cursor.execute('SELECT count(*) FROM irregular_event_rewards WHERE event_id=? AND paid_at IS NULL',(ident,)).fetchone()[0]
            if not left:
                cursor.execute("UPDATE irregular_event_settlements SET status='COMPLETE',error='' WHERE event_id=?",(ident,))
                self.touch(cursor,ident)
