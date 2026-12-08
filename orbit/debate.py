"""토론 전용 연동 DB의 동의된 텍스트만 동일 음성채널에서 재생한다."""

import asyncio
import time

import discord

from util.debate_bridge import DebateBridge


class DebateService:
    """국가 DB를 수정하지 않고 음악·일반 TTS와 별도의 토론 레인을 사용한다."""

    def __init__(self,bot):
        """전용 대기열과 재시작 중복 재생 방지 상태를 초기화한다."""
        self.bot=bot
        self.bridge=DebateBridge()
        self.task=None
        self.active=None
        self.session=None
        self.bridge.recover(bot.target_guild.id,int(time.time()))

    async def stop_current(self,status='interrupted'):
        """현재 토론 레인만 종료하며 음악·라디오·일반 TTS는 보존한다."""
        if self.session:
            self.session.mixer.clear('debate')
        if self.task and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        if self.active:
            self.bridge.finish(self.active['id'],status,int(time.time()))
        self.active,self.task,self.session=None,None,None

    async def tick(self):
        """실제 시간·동의 취소·연결 상태를 확인하고 현재 발언 한 건만 처리한다."""
        guild=self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        stamp=int(time.time())
        self.bridge.expire(stamp)
        stream=self.bridge.live(guild.id,stamp)
        if self.active:
            job=self.bridge.job(self.active['id'])
            if not stream or stream['id']!=self.active['stream_id'] or stamp>=self.active['ends_at'] or job['status']=='cancelled':
                await self.stop_current('cancelled' if job['status']=='cancelled' else 'expired')
            elif self.task and self.task.done():
                self.active,self.task,self.session=None,None,None
        if not stream:
            self.bridge.heartbeat(guild.id,None,'idle',stamp)
            return
        session=self.bot.engine.sessions.get(guild.id)
        connected=session and session.voice.is_connected()
        busy=connected and session.voice.channel.id!=stream['voice_id']
        self.bridge.heartbeat(guild.id,session.voice.channel.id if connected else None,
            'busy' if busy else 'ready' if connected else 'waiting',stamp,
            'ORBIT이 다른 음성채널에서 서비스 중입니다. 기존 연결을 유지합니다.' if busy else None)
        if self.active or busy:
            return
        job=self.bridge.claim(guild.id,stamp)
        if job:
            self.active=job
            self.task=asyncio.create_task(self.play(job))

    async def play(self,job):
        """작성자 TTS 설정과 원문을 사용하고 배정 시간을 넘는 음성은 송출하지 않는다."""
        try:
            guild=self.bot.get_guild(job['guild_id'])
            channel=guild.get_channel(job['voice_id'])
            if not isinstance(channel,(discord.VoiceChannel,discord.StageChannel)) or not any(not m.bot for m in channel.members):
                raise ValueError('토론 음성채널에 청취자가 있어야 합니다.')
            self.session=await self.bot.engine.connect(channel)
            if isinstance(channel,discord.StageChannel):
                state=channel.guild.me.voice
                if state and state.suppress:
                    if not channel.permissions_for(channel.guild.me).mute_members:
                        raise ValueError('ORBIT을 스테이지 발언자로 승인한 후 다시 요청하세요.')
                    await channel.guild.me.edit(suppress=False)
            track=await self.bot.media.speech(job['text'],self.bot.store.tts_settings(job['user_id']))
            remaining=job['ends_at']-time.time()
            current=self.bridge.job(job['id'])
            stream=self.bridge.live(guild.id,int(time.time()))
            if remaining<=0 or current['status']=='cancelled' or not stream or stream['id']!=job['stream_id']:
                self.bridge.finish(job['id'],'expired',int(time.time()))
                return
            if track['duration']>remaining:
                raise ValueError('음성이 남은 발언 시간보다 깁니다. 더 짧은 내용으로 다시 제출하세요.')
            if not self.session.voice.is_connected() or self.session.voice.channel.id!=channel.id:
                raise ValueError('토론 음성 연결이 종료되거나 변경되었습니다.')
            loop=asyncio.get_running_loop()
            finished=loop.create_future()
            def complete(error=None):
                """음성 스레드의 완료·실패를 이벤트 루프에 안전하게 전달한다."""
                def apply():
                    """아직 대기 중인 발언 완료 신호만 갱신한다."""
                    if not finished.done():
                        finished.set_result(error)
                loop.call_soon_threadsafe(apply)
            self.bridge.finish(job['id'],'playing',int(time.time()))
            self.session.mixer.put('debate',self.bot.engine.source(track),done=complete,failed=complete)
            error=await asyncio.wait_for(finished,max(0.1,job['ends_at']-time.time()))
            self.bridge.finish(job['id'],'failed' if error else 'done',int(time.time()),'음성 출력 실패' if error else None)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if self.session:
                self.session.mixer.clear('debate')
            detail=str(error) if isinstance(error,ValueError) else type(error).__name__
            self.bridge.finish(job['id'],'failed',int(time.time()),detail[:300])

    async def close(self):
        """토론 작업만 종료하고 종료 상태를 별도 연동 원장에 남긴다."""
        await self.stop_current()
        self.bridge.heartbeat(self.bot.target_guild.id,None,'offline',int(time.time()))
