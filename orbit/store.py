"""ORBIT 전용 SQLite 저장소와 한국 시간 음성 통계를 관리한다."""

import json
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")


class Store:
    """경제 DB와 연결하지 않는 단일 프로세스 전용 저장소다."""

    def __init__(self, path):
        """필요한 테이블만 생성하고 비정상 종료된 음성 세션을 마지막 관측 시각으로 마감한다."""
        from util.database_runtime import open_database
        self.db=open_database(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS queue(id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,title TEXT NOT NULL,path TEXT NOT NULL,duration REAL NOT NULL,position INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS state(guild_id INTEGER PRIMARY KEY,status TEXT NOT NULL DEFAULT 'stopped',repeat_mode TEXT NOT NULL DEFAULT 'none',offset REAL NOT NULL DEFAULT 0,current_id INTEGER);
            CREATE TABLE IF NOT EXISTS tts(user_id INTEGER PRIMARY KEY,settings TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS tts_links(guild_id INTEGER,chat_id INTEGER PRIMARY KEY,voice_id INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS sounds(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL,name TEXT NOT NULL,path TEXT NOT NULL,duration REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS panels(message_id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,kind TEXT NOT NULL,owner_id INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS rooms(channel_id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,owner_id INTEGER NOT NULL,message_id INTEGER);
            CREATE TABLE IF NOT EXISTS voice_sessions(guild_id INTEGER,user_id INTEGER,channel_id INTEGER,started REAL NOT NULL,seen REAL NOT NULL,PRIMARY KEY(guild_id,user_id));
            CREATE TABLE IF NOT EXISTS voice_intervals(id INTEGER PRIMARY KEY,guild_id INTEGER,user_id INTEGER,channel_id INTEGER,started REAL NOT NULL,ended REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS news(day TEXT PRIMARY KEY,path TEXT,duration REAL,script TEXT NOT NULL DEFAULT '',status TEXT NOT NULL DEFAULT 'pending',error TEXT);
            CREATE TABLE IF NOT EXISTS radio_tracks(id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,digest TEXT NOT NULL,title TEXT NOT NULL,path TEXT NOT NULL,duration REAL NOT NULL CHECK(duration>0),registered_at REAL NOT NULL,UNIQUE(guild_id,digest));
            CREATE TABLE IF NOT EXISTS radio_programs(guild_id INTEGER NOT NULL,starts_at REAL NOT NULL,playlist TEXT NOT NULL,PRIMARY KEY(guild_id,starts_at));
        """)
        from util.database_runtime import migrate_namespace
        migrate_namespace(self.db,'orbit',[(1,'음성 통계·대기열 인덱스',[
            'CREATE INDEX IF NOT EXISTS orbit_queue_position ON queue(guild_id,position)',
            'CREATE INDEX IF NOT EXISTS orbit_voice_history ON voice_intervals(guild_id,user_id,started)'])])
        with self.db:
            if "volume" not in {row["name"] for row in self.db.execute("PRAGMA table_info(state)")}:
                self.db.execute("ALTER TABLE state ADD COLUMN volume INTEGER NOT NULL DEFAULT 100 CHECK(volume BETWEEN 0 AND 100)")
            self.db.execute("INSERT INTO voice_intervals(guild_id,user_id,channel_id,started,ended) SELECT guild_id,user_id,channel_id,started,seen FROM voice_sessions WHERE seen>started")
            self.db.execute("DELETE FROM voice_sessions")
            self.db.execute("UPDATE state SET status='paused' WHERE status='playing'")

    def rows(self, sql, parameters=()):
        """모든 결과를 일반 딕셔너리로 반환한다."""
        return [dict(row) for row in self.db.execute(sql, parameters).fetchall()]

    def state(self, guild_id):
        """서버 음악 설정을 초기화하거나 기존 값을 반환한다."""
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO state(guild_id) VALUES (?)", (guild_id,))
        return self.rows("SELECT * FROM state WHERE guild_id=?", (guild_id,))[0]

    def update_state(self, guild_id, **values):
        """허용한 음악 상태 필드만 원자적으로 갱신한다."""
        if not values or not set(values) <= {"status", "repeat_mode", "offset", "current_id", "volume"}:
            raise ValueError("지원하지 않는 음악 상태입니다.")
        if "volume" in values and (type(values["volume"]) is not int or not 0<=values["volume"]<=100):
            raise ValueError("음악 볼륨은 0~100 사이의 정수로 입력하세요.")
        self.state(guild_id)
        with self.db:
            self.db.execute("UPDATE state SET " + ",".join(f"{key}=?" for key in values) + " WHERE guild_id=?", (*values.values(), guild_id))

    def queue(self, guild_id):
        """현재 곡을 포함한 대기열을 저장된 순서로 읽는다."""
        return self.rows("SELECT * FROM queue WHERE guild_id=? ORDER BY position,id", (guild_id,))

    def add_track(self, guild_id, title, path, duration):
        """미디어 확인이 끝난 로컬 파일을 대기열 마지막에 추가한다."""
        with self.db:
            return self.db.execute("INSERT INTO queue(guild_id,title,path,duration,position) VALUES (?,?,?,?,COALESCE((SELECT MAX(position)+1 FROM queue WHERE guild_id=?),0))", (guild_id,title,str(path),duration,guild_id)).lastrowid

    def reorder(self, guild_id, identifiers):
        """같은 대기열의 모든 곡이 정확히 한 번 포함된 순서만 적용한다."""
        if sorted(identifiers) != sorted(row["id"] for row in self.queue(guild_id)):
            raise ValueError("대기열이 변경되었습니다. 다시 시도하세요.")
        with self.db:
            self.db.executemany("UPDATE queue SET position=? WHERE id=? AND guild_id=?", [(i, ident, guild_id) for i,ident in enumerate(identifiers)])

    def voice_change(self, guild_id, user_id, channel_id, stamp):
        """기존 음성 세션을 닫고 이동 또는 새 입장 구간을 시작한다."""
        with self.db:
            old = self.db.execute("SELECT * FROM voice_sessions WHERE guild_id=? AND user_id=?", (guild_id,user_id)).fetchone()
            if old and old["channel_id"] == channel_id:
                self.db.execute("UPDATE voice_sessions SET seen=? WHERE guild_id=? AND user_id=?", (stamp,guild_id,user_id))
                return
            if old:
                self.db.execute("INSERT INTO voice_intervals(guild_id,user_id,channel_id,started,ended) VALUES (?,?,?,?,?)", (guild_id,user_id,old["channel_id"],old["started"],max(old["started"],stamp)))
                self.db.execute("DELETE FROM voice_sessions WHERE guild_id=? AND user_id=?", (guild_id,user_id))
            if channel_id is not None:
                self.db.execute("INSERT INTO voice_sessions VALUES (?,?,?,?,?)", (guild_id,user_id,channel_id,stamp,stamp))

    def usage(self, guild_id, user_id, period, stamp):
        """한국 시간 기간 경계에서 구간을 잘라 현재 연결을 포함한 이용 초를 합산한다."""
        now = datetime.fromtimestamp(stamp,KST)
        midnight = now.replace(hour=0,minute=0,second=0,microsecond=0)
        starts = {"day":midnight.timestamp(), "week":(midnight-timedelta(days=now.weekday())).timestamp(),
                  "month":midnight.replace(day=1).timestamp(), "all":0}
        start = starts[period]
        intervals = self.rows("SELECT started,ended FROM voice_intervals WHERE guild_id=? AND user_id=? AND ended>?", (guild_id,user_id,start))
        intervals += [{"started":row["started"],"ended":stamp} for row in self.rows("SELECT started FROM voice_sessions WHERE guild_id=? AND user_id=?", (guild_id,user_id))]
        return int(sum(max(0,min(stamp,row["ended"])-max(start,row["started"])) for row in intervals))

    def tts_settings(self, user_id):
        """설정이 없는 시민에게 독립된 기본 음성 설정을 제공한다."""
        rows = self.rows("SELECT settings FROM tts WHERE user_id=?", (user_id,))
        return json.loads(rows[0]["settings"]) if rows else {"voice":"ko-KR-SunHiNeural","gender":"Female","rate":"+0%","pitch":"+0Hz","language":"ko-KR","model":"edge"}

    def close(self, stamp):
        """정상 종료 시 활성 세션을 마감하고 DB 연결을 닫는다."""
        for row in self.rows("SELECT * FROM voice_sessions"):
            self.voice_change(row["guild_id"],row["user_id"],None,stamp)
        self.db.close()
