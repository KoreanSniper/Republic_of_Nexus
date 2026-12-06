"""실제 시각으로 편성하는 라디오와 Nexus 뉴스 읽기 전용 연동이다."""

import asyncio
import json
import hashlib
import math
import os
import shutil
import tempfile
import time
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from orbit.store import KST


def news_script(database, stamp):
    """오늘 실제 게시된 공개 뉴스만 원본 임베드 문구 그대로 방송 대본으로 만든다."""
    from util.local_news import build_news_embed
    now = datetime.fromtimestamp(stamp,KST)
    start = now.replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT department_id,payload FROM regional_punishment_news WHERE delivered_at>=? AND delivered_at<=? AND suppressed=0 ORDER BY delivered_at,id", (start,stamp)).fetchall()
    articles = []
    for row in rows:
        embed = build_news_embed(row["department_id"],json.loads(row["payload"]))
        articles.append(embed.title+". "+embed.description.replace("\n"," "))
    return "넥서스 라디오 뉴스입니다. "+(" 다음 소식입니다. ".join(articles) if articles else "오늘 게시된 지역 뉴스가 없습니다.")


class Radio:
    """청취자 유무와 관계없이 동일한 시간표와 재생 위치를 계산한다."""

    def __init__(self, store, media, folder, nexus_db):
        """공용 음원 보관 폴더·독립 저장소·읽기 전용 뉴스 원본을 연결한다."""
        self.store,self.media,self.folder,self.nexus_db = store,media,Path(folder),nexus_db
        self.loading = asyncio.Lock()
        self.registration_lock = asyncio.Lock()
        self.program_lock = asyncio.Lock()
        self.next_retry = 0

    def archive(self, source):
        """파일 내용을 해시하고 테마 폴더 없이 공용 보관소에 원자적으로 복사한다."""
        source = Path(source)
        digest = hashlib.sha256()
        with source.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024*1024), b""):
                digest.update(chunk)
        digest = digest.hexdigest()
        self.folder.mkdir(parents=True,exist_ok=True)
        destination = self.folder / f"{digest}.mp3"
        if not destination.is_file():
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=self.folder,prefix=".radio-",suffix=".tmp",delete=False) as output:
                    temporary = Path(output.name)
                    with source.open("rb") as stream:
                        shutil.copyfileobj(stream,output)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary,destination)
            finally:
                if temporary and temporary.exists():
                    temporary.unlink()
        return digest,str(destination)

    async def register(self, guild_id, track):
        """재생한 음원을 서버별 해시 고유 키로 저장하고 다음 방송 순환에 반영한다."""
        duration = float(track["duration"])
        if not math.isfinite(duration) or duration<=0:
            raise ValueError("유효한 재생 시간의 음악만 라디오에 등록할 수 있습니다.")
        async with self.registration_lock:
            digest,path = await asyncio.to_thread(self.archive,track["path"])
            with self.store.db:
                self.store.db.execute("INSERT OR IGNORE INTO radio_tracks(guild_id,digest,title,path,duration,registered_at) VALUES (?,?,?,?,?,?)",
                    (guild_id,digest,track["title"],path,duration,time.time()))
            await self.load()

    async def load(self):
        """DB 음원으로만 공용 방송을 구성하고 새 곡은 기존 순환 끝에서 반영한다."""
        async with self.program_lock:
            await self.refresh_programs()

    async def refresh_programs(self):
        """등록·주기 갱신의 오래된 스냅샷이 새 편성을 덮어쓰지 않게 직렬화한다."""
        rows = self.store.rows("SELECT * FROM radio_tracks ORDER BY registered_at,id")
        def available():
            """파일 존재 확인을 이벤트 루프 밖에서 수행한다."""
            return [row for row in rows if Path(row["path"]).is_file()]
        rows = await asyncio.to_thread(available)
        guilds = {}
        for row in rows:
            guilds.setdefault(row["guild_id"],[]).append(row)
        now = time.time()
        for guild_id,tracks in guilds.items():
            playlist = json.dumps(tracks,ensure_ascii=False,sort_keys=True)
            active = self.store.rows("SELECT * FROM radio_programs WHERE guild_id=? AND starts_at<=? ORDER BY starts_at DESC LIMIT 1",(guild_id,now))
            future = self.store.rows("SELECT * FROM radio_programs WHERE guild_id=? AND starts_at>? ORDER BY starts_at LIMIT 1",(guild_id,now))
            latest = future[0] if future else active[0] if active else None
            if latest and latest["playlist"] == playlist:
                continue
            if future:
                due = future[0]["starts_at"]
            elif active:
                total = sum(track["duration"] for track in json.loads(active[0]["playlist"]))
                due = active[0]["starts_at"] + (math.floor((now-active[0]["starts_at"])/total)+1)*total
            else:
                due = now
            with self.store.db:
                self.store.db.execute("INSERT INTO radio_programs VALUES (?,?,?) ON CONFLICT(guild_id,starts_at) DO UPDATE SET playlist=excluded.playlist",
                                      (guild_id,due,playlist))

    async def prepare_news(self, stamp):
        """21시 이후 아직 준비하지 않은 당일 대본을 보관하고 재시도 가능한 TTS를 생성한다."""
        now = datetime.fromtimestamp(stamp,KST)
        if now.hour<21 or stamp<self.next_retry or self.loading.locked():
            return
        day = now.date().isoformat()
        async with self.loading:
            rows = self.store.rows("SELECT * FROM news WHERE day=?", (day,))
            if rows and rows[0]["status"]=="ready":
                return
            try:
                script = rows[0]["script"] if rows and rows[0]["script"] else await asyncio.to_thread(news_script,self.nexus_db,now.replace(hour=21,minute=0,second=0,microsecond=0).timestamp())
                with self.store.db:
                    self.store.db.execute("INSERT INTO news(day,script) VALUES (?,?) ON CONFLICT(day) DO UPDATE SET script=excluded.script", (day,script))
                parts = []
                for offset in range(0,len(script),10000):
                    parts.append(await self.media.speech(script[offset:offset+10000],self.store.tts_settings(0)))
                path = self.media.root / f"radio-news-{day}.mp3"
                await asyncio.to_thread(self.media.combine,parts,path,2**40)
                duration = await asyncio.to_thread(self.media.duration,path)
                with self.store.db:
                    self.store.db.execute("UPDATE news SET path=?,duration=?,status='ready',error=NULL WHERE day=?", (str(path),duration,day))
            except Exception:
                self.next_retry = stamp+60
                with self.store.db:
                    self.store.db.execute("INSERT INTO news(day,error) VALUES (?,'뉴스 음성을 준비하지 못했습니다.') ON CONFLICT(day) DO UPDATE SET error=excluded.error", (day,))

    def current(self, stamp, guild_id):
        """테마 없이 저장된 공용 순환표의 현재 위치를 계산하고 21시 뉴스를 우선한다."""
        now = datetime.fromtimestamp(stamp,KST)
        news_start = now.replace(hour=21,minute=0,second=0,microsecond=0).timestamp()
        news_rows = self.store.rows("SELECT * FROM news WHERE day=? AND status='ready'",(now.date().isoformat(),))
        news = news_rows[0] if news_rows else None
        if news and news_start<=stamp<news_start+news["duration"]:
            return {"key":f"news:{news['day']}","path":news["path"],"offset":stamp-news_start,
                    "until":news_start+news["duration"],"title":"Nexus 라디오 뉴스"}
        programs = self.store.rows("SELECT * FROM radio_programs WHERE guild_id=? AND starts_at<=? ORDER BY starts_at DESC LIMIT 1",(guild_id,stamp))
        if not programs:
            return None
        program = programs[0]
        tracks = json.loads(program["playlist"])
        total = sum(track["duration"] for track in tracks)
        if total<=0:
            return None
        offset = (stamp-program["starts_at"])%total
        future = self.store.rows("SELECT starts_at FROM radio_programs WHERE guild_id=? AND starts_at>? ORDER BY starts_at LIMIT 1",(guild_id,stamp))
        for track in tracks:
            if offset<track["duration"]:
                until = stamp+track["duration"]-offset
                if stamp<news_start<until:
                    until = news_start
                if future:
                    until = min(until,future[0]["starts_at"])
                return {**track,"key":f"radio:{guild_id}:{program['starts_at']}:{track['id']}:{round(stamp-offset,3)}",
                        "offset":offset,"until":until,"title":track["title"]}
            offset-=track["duration"]
