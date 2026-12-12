"""50회 클릭 작업과 완료 보상·기한·쿨타임을 SQLite로 관리한다."""

import time
import uuid
from util.config_values import nex_value
from util.db_utils import add_column

from util.economy import active_account,move_money
from util.moderation import transaction

TARGET=50
REWARD=100
LIMIT=600
COOLDOWN=21600


def migrate_work(db):
    """기존 재산과 직업 보관 기록을 건드리지 않고 새 작업 원장을 추가한다."""
    with db:
        db.executescript('''CREATE TABLE IF NOT EXISTS simple_work_sessions(
            id TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES citizens(user_id),guild_id INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('READY','ACTIVE','COMPLETED','EXPIRED')),
            clicks INTEGER NOT NULL DEFAULT 0 CHECK(clicks BETWEEN 0 AND 50),created_at INTEGER NOT NULL,
            started_at INTEGER,deadline INTEGER,completed_at INTEGER,channel_id INTEGER,message_id INTEGER,
            revision INTEGER NOT NULL DEFAULT 1,needs_update INTEGER NOT NULL DEFAULT 0,retry_at INTEGER NOT NULL DEFAULT 0);
            CREATE UNIQUE INDEX IF NOT EXISTS simple_work_one_active ON simple_work_sessions(user_id) WHERE status IN ('READY','ACTIVE');
            CREATE INDEX IF NOT EXISTS simple_work_cooldown ON simple_work_sessions(user_id,completed_at);
            CREATE INDEX IF NOT EXISTS simple_work_deadlines ON simple_work_sessions(status,deadline);
            CREATE INDEX IF NOT EXISTS simple_work_render ON simple_work_sessions(guild_id,needs_update,retry_at);
            CREATE TABLE IF NOT EXISTS simple_work_clicks(request_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES simple_work_sessions(id),created_at INTEGER NOT NULL);''')
        add_column(db.cursor(),'simple_work_sessions','reward','INTEGER NOT NULL DEFAULT 100 CHECK(reward>=0)')
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='regional_quests'").fetchone():
            now=int(time.time())
            db.execute('''UPDATE regional_quests SET accept_until=min(accept_until,?),deadline=min(deadline,?)
                WHERE deadline>? AND (json_extract(definition,'$.kind') IN ('harvest','level')
                OR json_type(definition,'$.match.job') IS NOT NULL OR json_type(definition,'$.match.species') IS NOT NULL)''',(now,now,now))


class WorkService:
    """모든 클릭 및 지급을 단일 트랜잭션으로 확정한다."""

    def __init__(self,db):
        """운영 또는 테스트가 제공한 DB만 사용한다."""
        self.db=db

    def get(self,ident):
        """작업의 현재 상태를 사전으로 조회한다."""
        row=self.db.execute('SELECT * FROM simple_work_sessions WHERE id=?',(ident,)).fetchone()
        return dict(row) if row else None

    def start(self,user,guild,now=None):
        """기존 미완료 작업은 재사용하고 완료 후 6시간 동안 새 작업을 차단한다."""
        now=int(time.time()) if now is None else now
        with transaction(self.db) as cursor:
            active_account(cursor,user)
            cursor.execute("UPDATE simple_work_sessions SET status='EXPIRED',needs_update=1,revision=revision+1 WHERE user_id=? AND status='ACTIVE' AND deadline<=?",(user,now))
            last=cursor.execute("SELECT max(completed_at) FROM simple_work_sessions WHERE user_id=? AND status='COMPLETED'",(user,)).fetchone()[0]
            if last is not None and now<last+COOLDOWN:raise ValueError(f'다음 일하기는 <t:{last+COOLDOWN}:R> 가능합니다.')
            row=cursor.execute("SELECT * FROM simple_work_sessions WHERE user_id=? AND status IN ('READY','ACTIVE')",(user,)).fetchone()
            if row:
                if row['guild_id']!=guild:raise ValueError('다른 서버에 남아 있는 작업을 관리자에게 확인해주세요.')
                return dict(row)
            ident=uuid.uuid4().hex
            cursor.execute("INSERT INTO simple_work_sessions(id,user_id,guild_id,status,created_at,reward) VALUES (?,?,?,'READY',?,?)",(ident,user,guild,now,nex_value('work.reward')))
        return self.get(ident)

    def bind(self,ident,channel,message):
        """재시작 후에도 기한 만료 버튼을 갱신할 수 있도록 메시지 위치를 저장한다."""
        with transaction(self.db) as cursor:
            cursor.execute('UPDATE simple_work_sessions SET channel_id=?,message_id=?,needs_update=1,revision=revision+1 WHERE id=?',(channel,message,ident))

    def click(self,ident,user,guild,request,now=None):
        """첫 클릭부터 10분 안의 50회만 인정하고 보상은 딱 한 번 지급한다."""
        now=int(time.time()) if now is None else now
        with transaction(self.db) as cursor:
            row=cursor.execute('SELECT * FROM simple_work_sessions WHERE id=?',(ident,)).fetchone()
            if not row or row['user_id']!=user or row['guild_id']!=guild:raise ValueError('본인의 일하기 버튼만 누를 수 있습니다.')
            active_account(cursor,user)
            if cursor.execute('SELECT 1 FROM simple_work_clicks WHERE request_id=?',(str(request),)).fetchone():return dict(row)
            if row['status'] in ('COMPLETED','EXPIRED'):return dict(row)
            if row['deadline'] is not None and now>=row['deadline']:
                cursor.execute("UPDATE simple_work_sessions SET status='EXPIRED',needs_update=1,revision=revision+1 WHERE id=?",(ident,))
            else:
                cursor.execute('INSERT INTO simple_work_clicks VALUES (?,?,?)',(str(request),ident,now))
                count=row['clicks']+1;complete=count==TARGET
                cursor.execute('''UPDATE simple_work_sessions SET clicks=?,started_at=COALESCE(started_at,?),deadline=COALESCE(deadline,?),
                    status=?,completed_at=?,needs_update=1,revision=revision+1 WHERE id=?''',
                    (count,now,now+LIMIT,'COMPLETED' if complete else 'ACTIVE',now if complete else None,ident))
                if complete:
                    move_money(cursor,'mint',f'user:{user}',row['reward'],'work_reward',f'simple-work:{ident}',now,'일하기 완료 보상')
                    from util.xp import award_activity
                    award_activity(cursor,user,'work',f'xp:work:{ident}',now)
                    if cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_events'").fetchone():
                        from util.content_events import emit
                        emit(cursor,f'simple-work:{ident}:work',user,'work',now)
                        emit(cursor,f'simple-work:{ident}:salary',user,'salary',now,dict(amount=row['reward']))
        return self.get(ident)

    def pending(self,guild,now):
        """오프라인 중 만료된 작업을 종료하고 수정할 메시지만 소량 가져온다."""
        with transaction(self.db) as cursor:
            cursor.execute("UPDATE simple_work_sessions SET status='EXPIRED',needs_update=1,revision=revision+1 WHERE guild_id=? AND status='ACTIVE' AND deadline<=?",(guild,now))
            return [dict(row) for row in cursor.execute('SELECT * FROM simple_work_sessions WHERE guild_id=? AND needs_update=1 AND message_id IS NOT NULL AND retry_at<=? LIMIT 20',(guild,now))]

    def rendered(self,ident,revision):
        """화면에 반영한 판본만 완료로 표시한다."""
        with transaction(self.db) as cursor:
            cursor.execute('UPDATE simple_work_sessions SET needs_update=0 WHERE id=? AND revision=?',(ident,revision))
