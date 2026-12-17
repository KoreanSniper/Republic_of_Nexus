"""세 독립 프로세스가 같은 15초 슬롯과 저장된 문구로 전광판을 공유한다."""

import asyncio
import json
import logging
import re
from pathlib import Path
import sqlite3
import time
from datetime import datetime

import discord
from aiohttp import ClientConnectionError
from discord.ext import tasks

from util.database_runtime import open_database
from util.bot_instance_lock import NexusInstanceLock,OperationBusyError
from util.presence_metrics import guild_snapshot,lines
from util.public_config import load_public_config

ROOT=Path(__file__).resolve().parents[1]
OFFSETS={'ORBIT':0,'Nexus':1,'DECOY':2}
LOGGER=logging.getLogger(__name__)
METRIC_PREFIXES=('🏳️','👥','👤','🤖','🟢','🏙️','👑','⚖️','💰','🏦','💸','📈','📊','🛒','📢','💵','📅',
    '💬 오늘 메시지','🎙️','🎵','✈️','📦','🎉','🗳️','📁','💬 채널','🎭','🛡️','📡','⏱️','📆','✅')


def settings(root=ROOT):
    """비밀 파일과 무관한 공통 전광판 설정을 확인한다."""
    value=json.loads((root/'config/presence.json').read_text(encoding='utf-8-sig'))
    if type(value.get('enabled')) is not bool or type(value.get('interval_seconds')) is not int or not 15<=value['interval_seconds']<=300:
        raise ValueError('전광판 활성화 여부와 갱신 간격(15~300초)을 확인하세요.')
    if type(value.get('member_presence_intent',False)) is not bool:
        raise ValueError('접속 상태 인텐트 설정은 true 또는 false여야 합니다.')
    datetime.strptime(value['founded_on'],'%Y-%m-%d')
    path=Path(value['database_path'])
    if path.is_absolute() or '..' in path.parts or any(word in path.name.lower() for word in ('secret','env','token')):
        raise ValueError('전광판 DB는 프로젝트 내부 데이터 경로로 지정하세요.')
    return value


class TickerStore:
    """업무 DB와 분리된 공유 원장에 관측치·회전 기준·표시 문구를 보존한다."""

    def __init__(self,path,interval):
        """실제 연결은 작업 스레드에서만 열도록 경로·주기만 저장한다."""
        self.path,self.interval=Path(path),interval

    def connect(self):
        """각 작업이 짧게 여는 WAL 연결에 공통 테이블을 준비한다."""
        guard=NexusInstanceLock(self.path.with_suffix('.init.lock'),message='공유 전광판 DB 초기화 대기 중입니다.')
        deadline=time.monotonic()+3
        while True:
            try:
                guard.__enter__()
                break
            except OperationBusyError:
                if time.monotonic()>=deadline:raise
                time.sleep(0.02)
        db=None
        try:
            db=open_database(self.path)
            db.executescript('''CREATE TABLE IF NOT EXISTS ticker_observations(
            name TEXT PRIMARY KEY,seen REAL NOT NULL,payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS ticker_frames(slot INTEGER PRIMARY KEY,text TEXT NOT NULL,metric_key TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS ticker_anchor(id INTEGER PRIMARY KEY CHECK(id=1),slot INTEGER NOT NULL);''')
            if 'metric_key' not in {row['name'] for row in db.execute('PRAGMA table_info(ticker_frames)')}:
                db.execute("ALTER TABLE ticker_frames ADD COLUMN metric_key TEXT NOT NULL DEFAULT ''")
            return db
        except BaseException:
            if db is not None:db.close()
            raise
        finally:guard.__exit__(None,None,None)

    def metric_key(self,text):
        """수치가 바뀌어도 같은 통계 종류를 따라갈 수 있는 표시 식별자를 만든다."""
        for index,prefix in enumerate(METRIC_PREFIXES):
            if text.startswith(prefix):return f'metric:{index}'
        return re.sub(r'\d[\d,]*(?:\.\d+)?','#',text)

    def observe(self,name,now,payload):
        """이름별 최신 관측만 갱신하고 메시지 본문·개인 재산은 저장하지 않는다."""
        db=self.connect()
        try:
            with db:
                db.execute('INSERT INTO ticker_observations VALUES (?,?,?) ON CONFLICT(name) DO UPDATE SET seen=excluded.seen,payload=excluded.payload',
                           (name,now,json.dumps(payload,ensure_ascii=False)))
        finally:db.close()

    def frame(self,name,now,build):
        """한 슬롯의 문구를 최초 한 번만 확정하고 이전 문구를 다음 봇으로 전달한다."""
        slot=int(now//self.interval)
        target=slot-OFFSETS[name]
        db=self.connect()
        try:
            with db:
                db.execute('BEGIN IMMEDIATE')
                existing=db.execute('SELECT text FROM ticker_frames WHERE slot=?',(target,)).fetchone()
                current=db.execute('SELECT 1 FROM ticker_frames WHERE slot=?',(slot,)).fetchone()
                if existing and current:return existing[0]
                observations={row['name']:dict(seen=row['seen'],data=json.loads(row['payload'])) for row in db.execute('SELECT * FROM ticker_observations')}
                items=build(observations)
                if not items:return None
                db.execute('INSERT OR IGNORE INTO ticker_anchor VALUES (1,?)',(slot,))
                anchor=db.execute('SELECT slot FROM ticker_anchor WHERE id=1').fetchone()[0]
                keys=[self.metric_key(text) for text in items]
                for tick in range(slot-2,slot+1):
                    if db.execute('SELECT 1 FROM ticker_frames WHERE slot=?',(tick,)).fetchone():continue
                    previous=db.execute('SELECT slot,text,metric_key FROM ticker_frames WHERE slot<? ORDER BY slot DESC LIMIT 1',(tick,)).fetchone()
                    index=(tick-anchor)%len(items)
                    if previous:
                        key=previous['metric_key'] or self.metric_key(previous['text'])
                        if key in keys:index=(keys.index(key)+tick-previous['slot'])%len(items)
                        elif key.startswith('metric:'):
                            later=next((i for i,item in enumerate(keys) if item.startswith('metric:') and int(item[7:])>int(key[7:])),0)
                            index=(later+tick-previous['slot']-1)%len(items)
                    db.execute('INSERT OR IGNORE INTO ticker_frames(slot,text,metric_key) VALUES (?,?,?)',(tick,items[index],keys[index]))
                db.execute('DELETE FROM ticker_frames WHERE slot<?',(slot-240,))
                return db.execute('SELECT text FROM ticker_frames WHERE slot=?',(target,)).fetchone()[0]
        finally:db.close()


class PresenceTicker:
    """절대 시각에 맞춰 활동 문자열을 바꾸며 재접속 시 즉시 같은 슬롯으로 돌아간다."""

    def __init__(self,bot,name,root=ROOT):
        """네트워크·DB에 접근하지 않고 전광판의 실행 상태를 초기화한다."""
        self.bot,self.name,self.root=bot,name,Path(root)
        self.config=settings(self.root)
        self.store=TickerStore(self.root/self.config['database_path'],self.config['interval_seconds'])
        self.started=time.time()
        self.task=None
        self.last_slot=None
        self.pending=set()
        self.wakeup=asyncio.Event()
        self.connection_waiting=False

    def start(self):
        """첫 READY 또는 재접속 시 중복 없이 실행하고 현재 슬롯을 다시 게시한다."""
        if not self.config['enabled']:return
        self.last_slot=None
        self.wakeup.set()
        if self.task is None or self.task.done():
            self.task=asyncio.create_task(self.run(),name='presence:'+self.name)

    def healthy(self):
        """접속과 실행 중 반복 작업의 실패 상태만 관측하고 모르는 기능은 정상으로 단정하지 않는다."""
        if not self.bot.is_ready():return False
        if self.name=='Nexus' and not getattr(self.bot,'_startup_done',False):return False
        objects=[self.bot,*getattr(self.bot,'cogs',{}).values()]
        for obj in objects:
            for value in vars(obj).values():
                if isinstance(value,tasks.Loop) and value.failed():return False
        return True

    async def io(self,callback,*args):
        """취소 후에도 진행 중인 DB 스레드의 종료를 추적한다."""
        job=asyncio.create_task(asyncio.to_thread(callback,*args))
        self.pending.add(job)
        job.add_done_callback(self.pending.discard)
        return await asyncio.shield(job)

    async def refresh(self,now=None):
        """관측치를 공유한 뒤 자기 높이에 해당하는 공통 문구를 한 번 전송한다."""
        now=time.time() if now is None else now
        if not self.bot.is_ready() or self.bot.is_closed():return
        public=load_public_config(self.root/'config.json')
        guild=self.bot.get_guild(int(public['NEXUS_GUILD_ID']))
        if guild is None:return
        payload=guild_snapshot(self.bot,guild,public,now,self.started)
        payload['healthy']=self.healthy()
        await self.io(self.store.observe,self.name,now,payload)
        text=await self.io(self.store.frame,self.name,now,
            lambda observations:lines(self.root,public,self.config,observations,now))
        if not text:return
        if int(time.time()//self.config['interval_seconds'])!=int(now//self.config['interval_seconds']):return
        # 집계 중에도 Gateway 연결 상태가 달라질 수 있으므로 전송 직전에 다시 확인한다.
        if not self.bot.is_ready() or self.bot.is_closed():return
        try:
            await self.bot.change_presence(activity=discord.Game(name=text))
        except (ClientConnectionError,ConnectionError,discord.ConnectionClosed):
            if not self.connection_waiting:
                LOGGER.info('%s 전광판 전송 대기 · Gateway 연결 복구 후 재개합니다.',self.name)
            self.connection_waiting=True
            await self.disconnected()
            return
        if self.connection_waiting:
            LOGGER.info('%s 전광판 전송 재개 · 현재 공통 슬롯에 다시 연결했습니다.',self.name)
        self.connection_waiting=False
        self.last_slot=int(now//self.config['interval_seconds'])

    async def run(self):
        """슬립 누적 대신 다음 절대 경계까지 기다려 세 프로세스의 회전 오차를 막는다."""
        interval=self.config['interval_seconds']
        while not self.bot.is_closed():
            try:
                now=time.time()
                if self.bot.is_ready() and self.last_slot!=int(now//interval):await self.refresh(now)
            except asyncio.CancelledError:raise
            except Exception:LOGGER.exception('%s 전광판 갱신 보류',self.name)
            delay=max(0.05,interval-time.time()%interval)
            try:await asyncio.wait_for(self.wakeup.wait(),timeout=delay)
            except asyncio.TimeoutError:pass
            self.wakeup.clear()

    async def disconnected(self):
        """연결 단절을 공유하여 다른 봇이 전체 정상 문구를 새로 만들지 않게 한다."""
        if self.task is None:return
        self.last_slot=None
        try:await self.io(self.store.observe,self.name,time.time(),dict(ready=False,healthy=False))
        except (OSError,sqlite3.Error):LOGGER.warning('%s 전광판 연결 상태 저장 보류',self.name)

    async def close(self):
        """전광판 작업과 이미 시작한 DB 작업만 정리한다."""
        if self.task is None:return
        self.task.cancel()
        await asyncio.gather(self.task,return_exceptions=True)
        await self.disconnected()
        if self.pending:await asyncio.gather(*list(self.pending),return_exceptions=True)
        self.task=None
