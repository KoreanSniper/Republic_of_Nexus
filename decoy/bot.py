"""지정 채널 메시지와 확인된 채널 삭제자를 즉시 차단하는 독립 클라이언트다."""

import asyncio
from datetime import datetime,timezone
import json
import logging
import time

import discord
from discord.ext import tasks

from decoy.store import TERMINAL
from util.persistent_messages import find_existing_message

LOGGER=logging.getLogger(__name__)
OWNER_EXEMPT_ID=1226113319283200010
WARNING_FOOTER='DECOY | 이 채널에 메시지를 보내거나 채널을 삭제하면 즉시 차단됩니다.'


def warning_embed():
    """예외 없는 채팅 금지와 즉시 차단 결과를 큰 제목·본문으로 알린다."""
    embed=discord.Embed(title='⛔ 절대 채팅 금지 · 디코이 보호 채널',color=0xED4245,
        description='# 🚨 절대 채팅 금지\n## 메시지 작성 또는 채널 삭제 시\n# 즉시 처형(서버 차단)\n\n'
                    '**한 글자·첨부파일·스티커도 전송하지 마세요.**\n'
                    '**관리자도 제재 대상이며 관리자 역할 회수 후 차단됩니다.**\n'
                    '버튼이나 메뉴 클릭은 이 봇의 제재 대상이 아닙니다.')
    embed.set_footer(text=WARNING_FOOTER)
    return embed


class DecoyBot(discord.Client):
    """단일 서버만 보호하고 사건별·사용자별 집행을 직렬화한다."""

    def __init__(self,config,store):
        """메시지 내용을 읽지 않고 작성자·채널·감사 로그 메타데이터만 사용한다."""
        intents=discord.Intents.default();intents.members=True;intents.moderation=True
        super().__init__(intents=intents)
        self.config,self.store=config,store
        self.user_locks={};self.case_locks={};self.panel_lock=asyncio.Lock()
        self.log_flush=None
        from util.presence_ticker import PresenceTicker
        self.presence_ticker=PresenceTicker(self,'DECOY')

    def protected(self,channel):
        """명시한 채널과 그 채널의 스레드에서 발생한 사건만 선택한다."""
        return channel.id in self.config['channel_ids'] or getattr(channel,'parent_id',None) in self.config['channel_ids']

    def exempt(self,guild,user_id):
        """소유자·디코이 자신·명시한 연동 봇만 제재에서 제외한다."""
        return user_id in self.config['exempt_user_ids'] or user_id in self.config.get('exempt_bot_ids',set()) or user_id in (OWNER_EXEMPT_ID,guild.owner_id,self.user.id)

    async def on_ready(self):
        """기존 경고 메시지를 재연결하고 저장된 미완료 집행을 재개한다."""
        guild=self.get_guild(self.config['guild_id'])
        if guild is None:
            LOGGER.error('DECOY 지정 서버를 찾을 수 없습니다.')
            return
        LOGGER.info('DECOY 접속 완료 · 보호 채널 %s개',len(self.config['channel_ids']))
        self.presence_ticker.start()
        async with self.panel_lock:
            inquiry=self.config.get('inquiry_channel_id')
            saved=self.store.db.execute('SELECT message_id FROM decoy_panels WHERE channel_id=?',(inquiry,)).fetchone() if inquiry else None
            if saved:
                try:
                    channel=guild.get_channel(inquiry) or await guild.fetch_channel(inquiry)
                    try:message=await channel.fetch_message(saved[0])
                    except discord.NotFound:message=None
                    if message and message.author.id==self.user.id and any(embed.footer.text==WARNING_FOOTER for embed in message.embeds):
                        await message.delete()
                    with self.store.db:self.store.db.execute('DELETE FROM decoy_panels WHERE channel_id=?',(inquiry,))
                except discord.HTTPException:LOGGER.exception('광고 문의 채널의 이전 디코이 안내 정리 보류')
            for channel_id in self.config['channel_ids']:
                # 광고 문의는 광고 UI만 게시하면서 메시지·채널 삭제 감지는 유지한다.
                if channel_id==inquiry:continue
                try:
                    channel=guild.get_channel_or_thread(channel_id) or await guild.fetch_channel(channel_id)
                    await self.ensure_warning(channel)
                except Exception:
                    LOGGER.exception('디코이 안내 연결 실패 · 채널 %s',channel_id)
        if not self.worker.is_running():self.worker.start()

    async def ensure_warning(self,channel):
        """저장 ID와 기존 안내를 우선 찾아 같은 Embed를 수정한다."""
        if channel.guild.id!=self.config['guild_id'] or not hasattr(channel,'send'):
            raise ValueError('디코이 채널에는 메시지를 보낼 수 있는 서버 채널 ID를 설정하세요.')
        row=self.store.db.execute('SELECT message_id FROM decoy_panels WHERE channel_id=?',(channel.id,)).fetchone()
        message=None
        if row:
            try:message=await channel.fetch_message(row[0])
            except discord.NotFound:pass
        if message is None:
            message=await find_existing_message(channel,self.user.id,footers=(WARNING_FOOTER,))
        if message:
            if message.author.id!=self.user.id:raise ValueError('경고 메시지의 작성자가 현재 디코이 봇과 다릅니다.')
            await message.edit(embed=warning_embed(),allowed_mentions=discord.AllowedMentions.none())
        else:message=await channel.send(embed=warning_embed(),allowed_mentions=discord.AllowedMentions.none())
        with self.store.db:
            self.store.db.execute('INSERT INTO decoy_panels VALUES (?,?) ON CONFLICT(channel_id) DO UPDATE SET message_id=excluded.message_id',
                                  (channel.id,message.id))

    async def on_message(self,message):
        """보호 채널의 새 메시지 작성자를 경고 없이 바로 집행한다."""
        if not message.guild or message.guild.id!=self.config['guild_id'] or not self.protected(message.channel):return
        if self.exempt(message.guild,message.author.id) or message.webhook_id:return
        row=self.store.record(f'message:{message.id}',message.guild.id,message.channel.id,'message',message.author.id,message.id)
        await self.enforce(message.guild,row['id'])

    async def on_guild_channel_delete(self,channel):
        """보호 채널 삭제는 삭제자를 확인할 때까지 집행을 보류한다."""
        if channel.guild.id!=self.config['guild_id'] or not self.protected(channel):return
        row=self.store.record(f'channel-delete:{channel.id}',channel.guild.id,channel.id,'channel_delete')
        await self.resolve_deleted(channel.guild,row)

    async def on_thread_delete(self,thread):
        """보호 채널에 속한 스레드 삭제도 정확한 감사 로그 대상과 연결한다."""
        if thread.guild.id!=self.config['guild_id'] or not self.protected(thread):return
        row=self.store.record(f'thread-delete:{thread.id}',thread.guild.id,thread.id,'thread_delete')
        await self.resolve_deleted(thread.guild,row)

    async def on_audit_log_entry_create(self,entry):
        """Discord가 전달한 삭제 대상과 실행자를 이용해 지연 없이 대기 사건을 처리한다."""
        if entry.guild.id!=self.config['guild_id'] or entry.action not in (discord.AuditLogAction.channel_delete,discord.AuditLogAction.thread_delete):return
        if not entry.target or not entry.user:return
        row=self.store.db.execute("SELECT id FROM decoy_cases WHERE channel_id=? AND state='WAITING_ACTOR'",(entry.target.id,)).fetchone()
        if row:
            record=self.store.identify(row[0],entry.user.id)
            await self.enforce(entry.guild,record['id'])

    async def resolve_deleted(self,guild,row):
        """감사 로그의 정확한 채널 ID만 일치시키며 최신 다른 삭제자를 추정하지 않는다."""
        current=self.store.get(row['id'])
        if current['state'] in TERMINAL:return
        if current['actor_id'] is not None:
            await self.enforce(guild,current['id']);return
        try:
            action=discord.AuditLogAction.thread_delete if row['event_type']=='thread_delete' else discord.AuditLogAction.channel_delete
            after=datetime.fromtimestamp(row['created_at']-300,timezone.utc)
            async for entry in guild.audit_logs(limit=100,action=action,after=after):
                if entry.target and entry.target.id==row['channel_id'] and entry.user:
                    current=self.store.identify(row['id'],entry.user.id)
                    await self.enforce(guild,current['id']);return
            self.store.update(row['id'],'WAITING_ACTOR',error='삭제자를 아직 확인하지 못했습니다.',
                              next_try=int(time.time())+self.config['audit_retry_seconds'])
        except discord.HTTPException as error:
            self.store.update(row['id'],'WAITING_ACTOR',error=type(error).__name__,next_try=int(time.time())+self.config['ban_retry_seconds'])
            LOGGER.warning('디코이 삭제자 확인 대기 · 사건 %s · %s',row['id'],type(error).__name__)

    async def enforce(self,guild,ident):
        """사건·사용자 잠금과 현재 밴 상태를 확인한 뒤 관리자 역할 회수와 차단을 실행한다."""
        lock=self.case_locks.setdefault(ident,asyncio.Lock())
        async with lock:
            row=self.store.get(ident)
            if not row or row['state'] in TERMINAL or row['actor_id'] is None:return
            user_id=row['actor_id']
            if self.exempt(guild,user_id):
                self.store.update(ident,'EXEMPT');return
            async with self.user_locks.setdefault(user_id,asyncio.Lock()):
                await self.perform_ban(guild,row)

    async def perform_ban(self,guild,row):
        """API 성공 여부가 유실되어도 실제 밴 조회로 복구하고 같은 사용자를 중복 집행하지 않는다."""
        ident,user_id=row['id'],row['actor_id']
        if self.exempt(guild,user_id):
            self.store.update(ident,'EXEMPT');return
        try:
            try:
                await guild.fetch_ban(discord.Object(id=user_id))
            except discord.NotFound:
                pass
            else:
                done=self.store.update(ident,'BANNED')
                self.store.queue_log(done,'차단 완료','현재 서버 차단 상태를 확인했습니다.',self.user.id)
                return
            me=await guild.fetch_member(self.user.id)
            if not me.guild_permissions.ban_members:raise ValueError('디코이 봇에 멤버 차단 권한이 없습니다.')
            try:member=await guild.fetch_member(user_id)
            except discord.NotFound:member=None
            if member is not None:
                if self.exempt(guild,member.id):
                    self.store.update(ident,'EXEMPT');return
                if member.top_role>=me.top_role:raise ValueError('대상 역할이 디코이 봇 역할과 같거나 높습니다.')
                admin_roles=[role for role in member.roles if not role.is_default() and
                    (role.permissions.administrator or role.id in self.config['admin_role_ids'])]
                removable=[role for role in admin_roles if not role.managed and role<me.top_role]
                if removable:
                    if not me.guild_permissions.manage_roles:raise ValueError('관리자 역할을 회수할 역할 관리 권한이 없습니다.')
                    self.store.update(ident,'REMOVING_ROLES')
                    await member.remove_roles(*removable,reason=f'디코이 즉시 차단 준비 · 사건 #{ident}',atomic=True)
                    roles=sorted(set(json.loads(row['removed_roles'])) | {role.id for role in removable})
                    row=self.store.update(ident,'PENDING',removed_roles=roles)
            self.store.update(ident,'BANNING')
            reason=f"디코이 보호 채널 {'메시지 작성' if row['event_type']=='message' else '채널 삭제'} · 채널 {row['channel_id']} · 사건 #{ident}"
            await guild.ban(discord.Object(id=user_id),reason=reason,delete_message_seconds=0)
            done=self.store.update(ident,'BANNED')
            self.store.queue_log(done,'차단 완료',reason,self.user.id)
            LOGGER.warning('디코이 차단 완료 · 대상 %s · 사건 %s',user_id,ident)
        except (discord.HTTPException,ValueError) as error:
            detail=str(error) if isinstance(error,ValueError) else f'{type(error).__name__} · 코드 {getattr(error,"code",0)}'
            failed=self.store.update(ident,'BLOCKED',error=detail,next_try=int(time.time())+self.config['ban_retry_seconds'])
            self.store.queue_log(failed,'집행 재시도 대기',detail,self.user.id)
            LOGGER.warning('디코이 집행 대기 · 대상 %s · 사건 %s · %s',user_id,ident,detail)

    @tasks.loop(seconds=2)
    async def worker(self):
        """저장된 미완료 집행·삭제자 확인·통합 로그 전달만 재시도한다."""
        if not self.is_ready():return
        guild=self.get_guild(self.config['guild_id'])
        if guild is None:return
        try:
            for row in self.store.pending():
                if row['actor_id'] is None:await self.resolve_deleted(guild,row)
                else:await self.enforce(guild,row['id'])
            self.log_flush=asyncio.create_task(asyncio.to_thread(self.store.flush_logs,self.config['nexus_database']))
            await asyncio.shield(self.log_flush)
        except Exception:LOGGER.exception('디코이 복구 작업 실패')

    async def close(self):
        """복구 작업을 중지한 뒤 Discord 연결을 정상 종료한다."""
        await self.presence_ticker.close()
        self.worker.cancel()
        if self.log_flush is not None:
            await asyncio.gather(self.log_flush,return_exceptions=True)
        await super().close()

    async def on_disconnect(self):
        """독립 디코이의 연결 단절을 전광판에 공유한다."""
        await self.presence_ticker.disconnected()

    async def on_resumed(self):
        """세션 복구 시 같은 슬롯의 전광판 전송을 다시 예약한다."""
        self.presence_ticker.start()
