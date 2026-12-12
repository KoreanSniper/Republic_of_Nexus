"""국가·경제 DB를 공유 쓰기하지 않는 토론 전용 프로세스 간 SQLite 대기열이다."""

from contextlib import closing
from pathlib import Path
import sqlite3


class DebateBridge:
    """Nexus는 발언을 예약하고 ORBIT은 음성 처리 결과만 기록한다."""

    def __init__(self,path=None):
        """공개 설정의 별도 토론 DB를 열며 토큰·시민 재산 DB에는 접근하지 않는다."""
        import json
        ROOT = Path(__file__).resolve().parents[1]
        config = json.loads((ROOT/'config/elections.json').read_text(encoding='utf-8-sig'))
        path=Path(path or config['debate'].get('bridge_path','data/election_debate.db'))
        path=(ROOT/path).resolve() if not path.is_absolute() else path.resolve()
        if any(word in part.lower() for part in path.parts for word in ('secret','.env','token')):
            raise ValueError('토론 연동 DB는 비밀 파일 이름으로 지정하지 마세요.')
        from util.public_config import load_public_config
        public=load_public_config()
        protected=[ROOT/'data/nexus.db',ROOT/'data/orbit/orbit.db']
        for key in ('ORBIT_NEXUS_DATABASE_PATH','ORBIT_DATABASE_PATH'):
            if public.get(key):
                protected.append(ROOT/str(public[key]))
        if any(path==value.resolve() for value in protected):
            raise ValueError('토론 전용 DB 경로는 국가·경제 DB 및 ORBIT 기본 DB와 분리하세요.')
        self.path=path
        path.parent.mkdir(parents=True,exist_ok=True)
        with closing(self.connect()) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''CREATE TABLE IF NOT EXISTS debate_streams(id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,
                voice_id INTEGER NOT NULL,status TEXT NOT NULL,starts_at INTEGER NOT NULL,ends_at INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS debate_jobs(id INTEGER PRIMARY KEY AUTOINCREMENT,stream_id INTEGER NOT NULL,
                slot_id INTEGER NOT NULL,user_id INTEGER NOT NULL,text TEXT NOT NULL,starts_at INTEGER NOT NULL,
                ends_at INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',request_key TEXT NOT NULL UNIQUE,
                claimed_at INTEGER,finished_at INTEGER,error TEXT);
                CREATE TABLE IF NOT EXISTS debate_orbit_status(guild_id INTEGER PRIMARY KEY,voice_id INTEGER,
                state TEXT NOT NULL,last_seen INTEGER NOT NULL,error TEXT);
                CREATE INDEX IF NOT EXISTS debate_jobs_pending ON debate_jobs(status,starts_at,ends_at);''')

    def connect(self):
        """짧은 처리마다 독립적인 SQLite 연결을 만든다."""
        from util.database_runtime import open_database
        return open_database(self.path,busy_ms=1000)

    def stream(self,ident,guild,voice,status,start,end):
        """국가 측에서 확정한 일정과 현재 상태만 전용 연동 원장에 반영한다."""
        with closing(self.connect()) as db,db:
            db.execute('''INSERT INTO debate_streams VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                guild_id=excluded.guild_id,voice_id=excluded.voice_id,status=excluded.status,
                starts_at=excluded.starts_at,ends_at=excluded.ends_at
                WHERE guild_id!=excluded.guild_id OR voice_id!=excluded.voice_id OR status!=excluded.status
                OR starts_at!=excluded.starts_at OR ends_at!=excluded.ends_at''',(ident,guild,voice,status,start,end))

    def submit(self,stream,slot,user,text,start,end,key,stamp):
        """현재 시간 범위의 발언만 예약하고 같은 슬롯의 동시 준비·재생을 막는다."""
        with closing(self.connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT id FROM debate_jobs WHERE request_key=?',(key,)).fetchone()
            if old:
                return old[0]
            live=db.execute("SELECT 1 FROM debate_streams WHERE id=? AND status='active' AND starts_at<=? AND ends_at>?",(stream,stamp,stamp)).fetchone()
            if not live or not start<=stamp<end:
                raise ValueError('현재 본인의 토론 발언 시간이 아닙니다.')
            if db.execute("SELECT 1 FROM debate_jobs WHERE stream_id=? AND slot_id=? AND status IN ('pending','preparing','playing')",(stream,slot)).fetchone():
                raise ValueError('이미 준비하거나 재생 중인 본인 발언이 있습니다.')
            cursor=db.execute('''INSERT INTO debate_jobs(stream_id,slot_id,user_id,text,starts_at,ends_at,request_key)
                VALUES (?,?,?,?,?,?,?)''',(stream,slot,user,text,start,end,key))
            return cursor.lastrowid

    def claim(self,guild,stamp):
        """ORBIT이 현재 발언 하나를 원자적으로 확보하며 지나간 발언을 재생하지 않는다."""
        with closing(self.connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE debate_jobs SET status='expired',finished_at=? WHERE status='pending' AND ends_at<=?",(stamp,stamp))
            row=db.execute('''SELECT j.*,s.voice_id,s.guild_id FROM debate_jobs j JOIN debate_streams s ON s.id=j.stream_id
                WHERE s.guild_id=? AND s.status='active' AND j.status='pending' AND j.starts_at<=? AND j.ends_at>?
                ORDER BY j.starts_at,j.id LIMIT 1''',(guild,stamp,stamp)).fetchone()
            if row:
                db.execute("UPDATE debate_jobs SET status='preparing',claimed_at=? WHERE id=?",(stamp,row['id']))
                return dict(row)

    def finish(self,ident,status,stamp,error=None):
        """음성 처리 상태만 갱신하며 경제·국가 원장에는 쓰지 않는다."""
        with closing(self.connect()) as db,db:
            db.execute('UPDATE debate_jobs SET status=?,finished_at=?,error=? WHERE id=?',(status,None if status=='playing' else stamp,error,ident))

    def expire(self,stamp):
        """수신자가 없어도 지난 대기 발언을 종료하여 재기동 후 재생하지 않는다."""
        with closing(self.connect()) as db,db:
            db.execute("UPDATE debate_jobs SET status='expired',finished_at=? WHERE status='pending' AND ends_at<=?",(stamp,stamp))

    def heartbeat(self,guild,voice,state,stamp,error=None):
        """ORBIT의 실제 연결 상태를 국가 측 조회 화면에 전달한다."""
        with closing(self.connect()) as db,db:
            db.execute('''INSERT INTO debate_orbit_status VALUES (?,?,?,?,?) ON CONFLICT(guild_id)
                DO UPDATE SET voice_id=excluded.voice_id,state=excluded.state,last_seen=excluded.last_seen,error=excluded.error''',
                (guild,voice,state,stamp,error))

    def recover(self,guild,stamp):
        """프로세스 중단 중 진행하던 음성은 불확실 처리하여 자동 중복 재생하지 않는다."""
        with closing(self.connect()) as db,db:
            db.execute("UPDATE debate_jobs SET status='interrupted',finished_at=?,error='ORBIT 재시작 · 자동 재생 반복 안 함' WHERE status IN ('preparing','playing') AND stream_id IN (SELECT id FROM debate_streams WHERE guild_id=?)",(stamp,guild))

    def live(self,guild,stamp):
        """현재 활성 토론의 공개 연결 자료만 반환한다."""
        with closing(self.connect()) as db:
            row=db.execute("SELECT * FROM debate_streams WHERE guild_id=? AND status='active' AND starts_at<=? AND ends_at>? ORDER BY starts_at,id LIMIT 1",(guild,stamp,stamp)).fetchone()
            return dict(row) if row else None

    def status(self,guild):
        """국가 측에서 ORBIT의 최근 연결 상태를 읽는다."""
        with closing(self.connect()) as db:
            row=db.execute('SELECT * FROM debate_orbit_status WHERE guild_id=?',(guild,)).fetchone()
            return dict(row) if row else None

    def job(self,ident):
        """현재 발언 처리 결과를 중복 재생 없이 조회한다."""
        with closing(self.connect()) as db:
            row=db.execute('SELECT * FROM debate_jobs WHERE id=?',(ident,)).fetchone()
            return dict(row) if row else None

    def cancel_slot(self,stream,slot,stamp):
        """직접 음성으로 선택을 바꾼 슬롯의 대기·재생 음성을 취소 표시한다."""
        with closing(self.connect()) as db,db:
            db.execute("UPDATE debate_jobs SET status='cancelled',finished_at=? WHERE stream_id=? AND slot_id=? AND status IN ('pending','preparing','playing')",(stamp,stream,slot))

    def close_except(self,guild,current,stamp):
        """현재 선거가 아닌 토론 스트림과 미완료 음성을 취소 상태로 보관한다."""
        with closing(self.connect()) as db,db:
            rows=db.execute("SELECT id FROM debate_streams WHERE guild_id=? AND status='active' AND (? IS NULL OR id!=?)",(guild,current,current)).fetchall()
            for row in rows:
                db.execute("UPDATE debate_streams SET status='closed' WHERE id=?",(row[0],))
                db.execute("UPDATE debate_jobs SET status='cancelled',finished_at=? WHERE stream_id=? AND status IN ('pending','preparing','playing')",(stamp,row[0]))
