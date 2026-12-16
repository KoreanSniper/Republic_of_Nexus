"""디코이 사건·진행 중 집행·안내 메시지·통합 로그 전달 상태를 보존한다."""

import json
import time

from util.database_runtime import open_database

TERMINAL = ('BANNED','EXEMPT','IGNORED')


class DecoyStore:
    """외부 API 성공 후 재시작되어도 같은 사건을 안전하게 이어간다."""

    def __init__(self,path):
        """시민·재산 DB와 분리된 SQLite 원장을 준비한다."""
        self.db=open_database(path)
        with self.db:
            self.db.executescript('''CREATE TABLE IF NOT EXISTS decoy_cases(
                id INTEGER PRIMARY KEY AUTOINCREMENT,event_key TEXT NOT NULL UNIQUE,
                guild_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,event_type TEXT NOT NULL,
                message_id INTEGER,actor_id INTEGER,state TEXT NOT NULL,created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,next_try INTEGER NOT NULL DEFAULT 0,
                removed_roles TEXT NOT NULL DEFAULT '[]',error TEXT NOT NULL DEFAULT '');
                CREATE INDEX IF NOT EXISTS decoy_pending ON decoy_cases(state,next_try);
                CREATE TABLE IF NOT EXISTS decoy_panels(channel_id INTEGER PRIMARY KEY,message_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS decoy_log_outbox(event_key TEXT PRIMARY KEY,payload TEXT NOT NULL,delivered INTEGER NOT NULL DEFAULT 0);''')

    def close(self):
        """원장 연결만 닫고 사건·메시지 연결은 보존한다."""
        self.db.close()

    def get(self,ident):
        """사건의 현재 집행 상태를 사전으로 반환한다."""
        row=self.db.execute('SELECT * FROM decoy_cases WHERE id=?',(ident,)).fetchone()
        return dict(row) if row else None

    def record(self,key,guild,channel,event,actor=None,message=None,stamp=None):
        """같은 메시지·채널 삭제 이벤트를 재수신해도 사건 하나만 생성한다."""
        stamp=int(time.time()) if stamp is None else stamp
        with self.db:
            self.db.execute('''INSERT OR IGNORE INTO decoy_cases
                (event_key,guild_id,channel_id,event_type,message_id,actor_id,state,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?)''',(key,guild,channel,event,message,actor,'PENDING' if actor else 'WAITING_ACTOR',stamp,stamp))
        row=self.db.execute('SELECT id FROM decoy_cases WHERE event_key=?',(key,)).fetchone()
        return self.get(row[0])

    def identify(self,ident,actor):
        """확인된 채널 삭제자만 비어 있는 사건에 연결한다."""
        with self.db:
            self.db.execute("UPDATE decoy_cases SET actor_id=?,state='PENDING',next_try=0,updated_at=? WHERE id=? AND actor_id IS NULL AND state='WAITING_ACTOR'",
                            (actor,int(time.time()),ident))
        return self.get(ident)

    def update(self,ident,state,*,error='',next_try=0,removed_roles=None):
        """허용된 상태 필드만 원자적으로 갱신한다."""
        with self.db:
            self.db.execute('UPDATE decoy_cases SET state=?,error=?,next_try=?,updated_at=?,attempts=attempts+1 WHERE id=?',
                            (state,error[:300],next_try,int(time.time()),ident))
            if removed_roles is not None:
                self.db.execute('UPDATE decoy_cases SET removed_roles=? WHERE id=?',(json.dumps(removed_roles),ident))
        return self.get(ident)

    def pending(self,stamp=None):
        """오프라인 동안 미완료로 남은 집행을 제한된 묶음으로 가져온다."""
        stamp=int(time.time()) if stamp is None else stamp
        return [dict(row) for row in self.db.execute("SELECT * FROM decoy_cases WHERE state NOT IN ('BANNED','EXEMPT','IGNORED') AND next_try<=? ORDER BY id LIMIT 20",(stamp,))]

    def queue_log(self,row,result,detail,bot_id):
        """같은 결과의 재시도 로그를 중복시키지 않고 전달 대기열에 보관한다."""
        key=f"decoy:{row['event_key']}:{result}"
        payload=dict(at=int(time.time()),actor=bot_id,target=row['actor_id'],channel=row['channel_id'],
            result=result,details={'디코이 사건':row['id'],'감지 종류':row['event_type'],'메시지 ID':row['message_id'],
                                   '처리 내용':detail,'제거한 역할':json.loads(row['removed_roles'])})
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO decoy_log_outbox(event_key,payload) VALUES (?,?)',(key,json.dumps(payload,ensure_ascii=False)))

    def flush_logs(self,path):
        """Nexus DB에는 통합 로그만 전달하고 다른 업무 자료는 변경하지 않는다."""
        from pathlib import Path
        from util.log_store import append,migrate_logs
        if not Path(path).is_file():return
        target=open_database(path)
        try:
            migrate_logs(target)
            for row in self.db.execute('SELECT * FROM decoy_log_outbox WHERE delivered=0 LIMIT 30').fetchall():
                payload=json.loads(row['payload'])
                with target:
                    append(target.cursor(),row['event_key'],['punishment','server'],'디코이 즉시 차단',**payload)
                with self.db:self.db.execute('UPDATE decoy_log_outbox SET delivered=1 WHERE event_key=?',(row['event_key'],))
        finally:target.close()
