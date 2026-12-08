"""공용 정당·후보 목록과 관리자용 선거 로그를 변경 때만 전송한다."""

import asyncio
from datetime import datetime,timezone
import json
import logging
import time

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.election_public_records import migrate_public_records,prepare_directory,collect_operations,operation_embed
from util.moderation import transaction

LOGGER=logging.getLogger(__name__)


class ElectionPublicRecords(commands.Cog):
    """원장 지문·고유 footer·전송 상태로 중복 메시지와 반복 GET을 줄인다."""

    def __init__(self,bot):
        """공유 경제 DB 잠금과 네트워크 전송 잠금을 분리한다."""
        self.bot,self.db,self.lock=bot,db,bot.get_cog('Economy').lock
        self.delivery_lock=asyncio.Lock()

    async def cog_load(self):
        """운영 이력을 보존하고 신규 전송 위치를 준비한다."""
        migrate_public_records(self.db)
        self.worker.start()

    def cog_unload(self):
        """해당 목록/로그 주기 작업만 종료한다."""
        self.worker.cancel()

    async def channel(self,kind):
        """설정한 서버 텍스트 채널과 관리자 로그의 기본 비공개 상태를 검사한다."""
        key='ELECTION_PARTY_CANDIDATES_CHANNEL_ID' if kind=='directory' else 'ELECTION_LOG_CHANNEL_ID'
        value=getattr(self.bot,'public_config',{}).get(key)
        if not value:
            return None
        if not str(value).isascii() or not str(value).isdigit() or int(value)<=0:
            raise ValueError(f'{key}에는 실제 채널 ID를 입력하세요.')
        guild=self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return None
        channel=guild.get_channel(int(value)) or await guild.fetch_channel(int(value))
        if not isinstance(channel,discord.TextChannel) or channel.guild.id!=guild.id:
            raise ValueError(f'{key}는 지정 서버 텍스트 채널이어야 합니다.')
        if kind=='operations':
            if channel.permissions_for(guild.default_role).view_channel:
                raise ValueError('관리자 선거 로그 채널을 일반 사용자에게 비공개로 설정하세요.')
            citizen=guild.get_role(getattr(self.bot,'citizen_role_id',0))
            if citizen and channel.permissions_for(citizen).view_channel:
                raise ValueError('관리자 선거 로그 채널은 시민 역할에도 비공개여야 합니다.')
        return channel

    def report(self,key,error):
        """동일한 설정/권한 오류는 기존 선거 처리기의 중복 억제 로그로 안내한다."""
        runtime=self.bot.get_cog('ElectionRuntime')
        detail=str(error) if isinstance(error,ValueError) else type(error).__name__
        if runtime:
            runtime.report(key,detail)
        else:
            LOGGER.warning('선거 공개 기록 처리 보류 · %s · %s',key,detail)

    async def recover(self,row,marker):
        """응답이 유실된 전송은 원래 채널의 제한된 시간 구간에서 먼저 확인한다."""
        guild=self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            raise ValueError('지정 서버 연결을 기다리고 있습니다.')
        channel=guild.get_channel(row['channel_id']) or await guild.fetch_channel(row['channel_id'])
        if not isinstance(channel,discord.TextChannel) or channel.guild.id!=guild.id:
            raise ValueError('원래 전송 채널을 확인하기 전에는 재전송하지 않습니다.')
        after=datetime.fromtimestamp(row['attempt_at']-30,timezone.utc)
        before=datetime.fromtimestamp(row['attempt_at']+120,timezone.utc)
        async for message in channel.history(limit=None,after=after,before=before,oldest_first=True):
            if message.author.id==self.bot.user.id and any((embed.footer.text or '').endswith(marker) for embed in message.embeds):
                return message
        if int(time.time())<row['attempt_at']+120:
            raise ValueError('이전 전송 응답 확인 유예 중입니다.')
        return None

    async def flush_directory(self):
        """내용 변경 또는 채널 변경 때만 알려진 메시지를 갱신한다."""
        channel=await self.channel('directory')
        if channel is None:
            return
        stamp=int(time.time())
        rows=self.db.execute("SELECT * FROM election_directory_panels WHERE next_run<=? AND (message_id IS NULL OR fingerprint!=desired_hash OR channel_id!=?) ORDER BY id LIMIT 3",(stamp,channel.id)).fetchall()
        for row in rows:
            marker=f' · 목록 #{row["id"]}'
            try:
                message_id=row['message_id']
                stored_channel=row['channel_id']
                if row['status'] in ('sending','uncertain'):
                    recovered=await self.recover(row,marker)
                    if recovered:
                        message_id=recovered.id
                        async with self.lock:
                            with transaction(self.db) as cursor:
                                cursor.execute("UPDATE election_directory_panels SET message_id=?,fingerprint=?,status='ready' WHERE id=?",(message_id,row['attempt_hash'],row['id']))
                if message_id and stored_channel!=channel.id:
                    guild=self.bot.get_guild(self.bot.target_guild.id)
                    old_channel=guild.get_channel(stored_channel) if guild else None
                    if old_channel is not None:
                        try:
                            await old_channel.get_partial_message(message_id).edit(embed=discord.Embed(
                                title='🗳️ 목록 채널 변경',description=f'현재 정당·후보 목록은 <#{channel.id}>에서 확인하세요.',color=0x95A5A6),
                                allowed_mentions=discord.AllowedMentions.none())
                        except (discord.NotFound,discord.Forbidden) as error:
                            self.report(f'directory-previous:{row["id"]}',error)
                    previous=json.loads(row['previous_messages'])
                    previous.append(dict(channel_id=stored_channel,message_id=message_id))
                    async with self.lock:
                        with transaction(self.db) as cursor:
                            cursor.execute("UPDATE election_directory_panels SET previous_messages=?,message_id=NULL,fingerprint=NULL,status='pending' WHERE id=?",(json.dumps(previous),row['id']))
                    message_id=None
                embed=discord.Embed.from_dict(json.loads(row['payload']))
                embed.set_footer(text=(embed.footer.text or 'Nexus | 공용 목록')+marker)
                if message_id:
                    await channel.get_partial_message(message_id).edit(embed=embed,allowed_mentions=discord.AllowedMentions.none())
                else:
                    async with self.lock:
                        with transaction(self.db) as cursor:
                            cursor.execute("UPDATE election_directory_panels SET status='sending',attempt_at=?,attempt_hash=?,channel_id=? WHERE id=?",(stamp,row['desired_hash'],channel.id,row['id']))
                    message=await channel.send(embed=embed,allowed_mentions=discord.AllowedMentions.none(),nonce=f'election-directory-{row["id"]}')
                    message_id=message.id
                async with self.lock:
                    with transaction(self.db) as cursor:
                        cursor.execute("UPDATE election_directory_panels SET status='ready',channel_id=?,message_id=?,fingerprint=?,error=NULL WHERE id=?",(channel.id,message_id,row['desired_hash'],row['id']))
            except discord.NotFound:
                async with self.lock:
                    with transaction(self.db) as cursor:
                        cursor.execute("UPDATE election_directory_panels SET status='pending',message_id=NULL,fingerprint=NULL,next_run=? WHERE id=?",(stamp+120,row['id']))
            except Exception as error:
                async with self.lock:
                    with transaction(self.db) as cursor:
                        cursor.execute("UPDATE election_directory_panels SET status=CASE WHEN status='sending' THEN 'uncertain' ELSE status END,next_run=?,error=? WHERE id=?",(stamp+120,type(error).__name__,row['id']))
                self.report(f'directory:{row["id"]}',error)

    async def flush_operations(self):
        """관리자 채널에 최소 메타데이터만 순서대로 한 번 전송한다."""
        channel=await self.channel('operations')
        if channel is None:
            return
        stamp=int(time.time())
        rows=self.db.execute("SELECT * FROM election_operation_outbox WHERE status IN ('pending','sending','uncertain') AND next_run<=? ORDER BY id LIMIT 3",(stamp,)).fetchall()
        for row in rows:
            try:
                message=None
                if row['status'] in ('sending','uncertain'):
                    message=await self.recover(row,f' · 전송 #{row["id"]}')
                if message is None:
                    async with self.lock:
                        with transaction(self.db) as cursor:
                            cursor.execute("UPDATE election_operation_outbox SET status='sending',attempt_at=?,channel_id=? WHERE id=?",(stamp,channel.id,row['id']))
                    message=await channel.send(embed=operation_embed(row),allowed_mentions=discord.AllowedMentions.none(),nonce=f'election-operation-{row["id"]}')
                async with self.lock:
                    with transaction(self.db) as cursor:
                        cursor.execute("UPDATE election_operation_outbox SET status='delivered',channel_id=?,message_id=?,error=NULL WHERE id=?",(message.channel.id,message.id,row['id']))
            except Exception as error:
                async with self.lock:
                    with transaction(self.db) as cursor:
                        cursor.execute("UPDATE election_operation_outbox SET status=CASE WHEN status='sending' THEN 'uncertain' ELSE status END,next_run=?,error=? WHERE id=?",(stamp+120,type(error).__name__,row['id']))
                self.report(f'election-operation:{row["id"]}',error)

    @tasks.loop(seconds=30)
    async def worker(self):
        """공개 목록 지문과 신규 운영 로그를 준비하고 제한된 수만 전달한다."""
        if not self.bot.is_ready():
            return
        try:
            async with self.lock:
                prepare_directory(self.db,int(time.time()))
                collect_operations(self.db)
            async with self.delivery_lock:
                for kind,callback in (('directory',self.flush_directory),('operations',self.flush_operations)):
                    try:
                        await callback()
                    except Exception as error:
                        self.report(kind,error)
        except Exception:
            LOGGER.exception('정당·후보 목록과 선거 운영 로그 준비 실패')


async def setup(bot):
    """새 명령 없이 지정된 공용 목록·관리자 로그 채널에 연결한다."""
    await bot.add_cog(ElectionPublicRecords(bot))
