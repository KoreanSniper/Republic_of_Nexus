"""관리자 서버 정보 채널의 여러 메시지를 변경분만 자동 갱신한다."""

import asyncio
import hashlib
import json
import logging
import time

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.moderation import transaction
from util.server_information import settings,snapshot,lines_for,message_parts,message_page

LOGGER=logging.getLogger(__name__)


class ServerInformation(commands.Cog):
    """통계·역할·채널 트리를 한 보고서로 유지하고 재시작 이후에도 재사용한다."""

    def __init__(self,bot):
        """메시지 캐시와 갱신 잠금·재시도 상태를 준비한다."""
        self.bot=bot
        self.lock=asyncio.Lock()
        self.channel_id=None
        self.state={}
        self.messages=[]
        self.duplicates=[]
        self.recovered=False
        self.needs_scan=False
        self.threads=[]
        self.next_threads=0
        self.next_refresh=0
        self.last_error=None
        self.backoff=30

    @commands.Cog.listener()
    async def on_ready(self):
        """첫 접속·재접속 시 갱신을 예약하고 반복 작업을 한 번만 시작한다."""
        self.next_refresh=0
        self.recovered=False
        self.next_threads=0
        if not self.worker.is_running():self.worker.start()

    def cog_unload(self):
        """기능 해제 시 보고서 갱신 작업을 종료한다."""
        self.worker.cancel()

    def save(self,guild):
        """메시지 식별자와 미완료 전송 상태를 기존 설정 테이블에 보관한다."""
        self.state['ids']=[message.id for message in self.messages]
        key=f'server.information:{guild.id}:{self.channel_id}'
        with transaction(db) as cursor:
            cursor.execute('INSERT INTO settings(key,value,description) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (key,json.dumps(self.state,ensure_ascii=False),'관리자 서버 정보 메시지 및 마지막 갱신 상태'))

    async def recover(self,guild,channel):
        """저장 ID를 우선 사용하고 미완료 전송은 봇 고유 표식으로 복원한다."""
        if self.recovered and not self.needs_scan:return
        if self.channel_id!=channel.id:
            self.channel_id=channel.id
            row=db.execute('SELECT value FROM settings WHERE key=?',(f'server.information:{guild.id}:{channel.id}',)).fetchone()
            self.state=json.loads(row[0]) if row else {}
            self.messages=[]
            self.duplicates=[]
            self.needs_scan=bool(self.state.get('pending'))
        if not self.needs_scan and self.state.get('ids'):
            found=[]
            for page,ident in enumerate(self.state['ids']):
                try:message=await channel.fetch_message(int(ident))
                except discord.NotFound:self.needs_scan=True;break
                if message.author.id!=self.bot.user.id or message_page(message.content,guild.id)!=page:
                    self.needs_scan=True;break
                found.append(message)
            if not self.needs_scan:
                self.messages=found;self.recovered=True
                return
        # DB 저장 직전 재시작한 전송도 찾을 수 있도록 최초 복원에만 전체 이력을 사용한다.
        pages={};duplicates=[]
        async for message in channel.history(limit=None,oldest_first=True):
            if message.author.id!=self.bot.user.id:continue
            page=message_page(message.content,guild.id)
            if page is None:continue
            if page in pages:duplicates.append(pages[page])
            pages[page]=message
        self.messages=[pages[index] for index in sorted(pages)]
        self.duplicates=duplicates
        self.recovered=True;self.needs_scan=False
        self.save(guild)

    async def publish(self,guild,channel,data,digest):
        """변경된 메시지만 수정하고 증가·축소·중단된 전송을 복구한다."""
        if self.state.get('pending_digest')!=digest:
            self.state['target_updated_at']=int(time.time())
        stamp=self.state.get('target_updated_at') or self.state.get('updated_at') or int(time.time())
        parts=message_parts(lines_for(data,stamp),guild.id)
        self.state.update(pending=True,pending_digest=digest)
        self.save(guild)
        for index,content in enumerate(parts):
            if index<len(self.messages):
                message=self.messages[index]
                if message.content!=content:
                    try:self.messages[index]=await message.edit(content=content,allowed_mentions=discord.AllowedMentions.none())
                    except discord.NotFound:
                        self.recovered=False;self.needs_scan=True
                        raise
            else:
                # 전송 성공과 DB 저장 사이의 중단을 다음 복원에서 식별한다.
                self.needs_scan=True
                message=await channel.send(content,allowed_mentions=discord.AllowedMentions.none())
                self.messages.append(message)
                self.save(guild)
                self.needs_scan=False
        # 이 기능이 생성한 확인된 메시지만 정리한다. 다른 관리 메시지는 건드리지 않는다.
        while len(self.messages)>len(parts):
            message=self.messages[-1]
            try:await message.delete()
            except discord.NotFound:pass
            self.messages.pop();self.save(guild)
        while self.duplicates:
            message=self.duplicates[-1]
            try:await message.delete()
            except discord.NotFound:pass
            self.duplicates.pop()
        self.state.update(digest=digest,updated_at=stamp,pending=False)
        self.state.pop('pending_digest',None)
        self.state.pop('target_updated_at',None)
        self.save(guild)

    async def refresh(self):
        """서버 캐시와 일정 간격의 활성 스레드 목록으로 변경 여부를 계산한다."""
        guild=self.bot.get_guild(self.bot.target_guild.id)
        raw=str(self.bot.public_config.get('SERVER_INFORMATION_CHANNEL_ID') or '')
        if not guild or not raw:return
        channel=guild.get_channel(int(raw))
        if not isinstance(channel,discord.TextChannel):raise ValueError('관리자 서버 정보 텍스트 채널을 지정하세요.')
        if self.channel_id!=channel.id:self.recovered=False
        config=settings(self.bot.public_config)
        if not guild.chunked:await guild.chunk(cache=True)
        if not guild.chunked:raise ValueError('전체 멤버 정보를 받은 뒤 서버 통계를 갱신합니다.')
        now=time.monotonic()
        if now>=self.next_threads:
            self.threads=await guild.active_threads()
            self.next_threads=now+max(60,int(config.get('thread_refresh_seconds',300)))
        else:
            self.threads=list({thread.id:thread for thread in [*self.threads,*guild.threads] if not thread.archived}.values())
        data=snapshot(guild,self.bot.public_config,config,self.threads)
        digest=hashlib.sha256(json.dumps(data,ensure_ascii=False,sort_keys=True).encode('utf-8')).hexdigest()
        async with self.lock:
            await self.recover(guild,channel)
            expected=message_parts(lines_for(data,self.state.get('updated_at') or int(time.time())),guild.id)
            intact=len(self.messages)==len(expected) and all(message.content==content for message,content in zip(self.messages,expected))
            if digest!=self.state.get('digest') or self.state.get('pending') or not intact or self.duplicates:
                await self.publish(guild,channel,data,digest)
        self.next_refresh=time.monotonic()+max(30,int(config.get('refresh_seconds',60)))

    @commands.Cog.listener()
    async def on_raw_message_delete(self,payload):
        """보고서 메시지가 삭제되면 다음 주기에 재연결하도록 표시한다."""
        if payload.channel_id==self.channel_id and payload.message_id in {message.id for message in self.messages}:
            self.recovered=False;self.needs_scan=True;self.next_refresh=0

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self,payload):
        """청소로 보고서가 사라져도 메시지 수를 다시 맞추도록 예약한다."""
        if payload.channel_id==self.channel_id and set(payload.message_ids)&{message.id for message in self.messages}:
            self.recovered=False;self.needs_scan=True;self.next_refresh=0

    @tasks.loop(seconds=10)
    async def worker(self):
        """동일 구성은 전송하지 않고 오류에는 제한된 간격으로 재시도한다."""
        if time.monotonic()<self.next_refresh:return
        try:
            await self.refresh()
            self.last_error=None;self.backoff=30
            if self.next_refresh<=time.monotonic():self.next_refresh=time.monotonic()+60
        except Exception as error:
            detail=f'{type(error).__name__}: {error}' if isinstance(error,ValueError) else type(error).__name__
            if detail!=self.last_error:LOGGER.warning('관리자 서버 정보 갱신 대기: %s',detail)
            self.last_error=detail
            self.next_refresh=time.monotonic()+self.backoff
            self.backoff=min(600,self.backoff*2)


async def setup(bot):
    """공개 설정의 관리자 채널에만 보고서를 게시하는 Cog를 연결한다."""
    await bot.add_cog(ServerInformation(bot))
