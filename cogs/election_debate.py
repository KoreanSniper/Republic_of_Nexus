"""공식 선거 정보의 토론 일정·참여 동의·현재 발언을 ORBIT과 연결한다."""

import logging
import time

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.embed import create_embed
from util.moderation import transaction
from util.election_schedule import load_elections
from util.debate_bridge import DebateBridge
from util.election_debate import migrate_debate,plan_debate,choose_mode,advance_debates,enqueue_speech
from cogs.election_runtime import parse_kst

LOGGER=logging.getLogger(__name__)


class DebatePlanModal(discord.ui.Modal,title='공식 토론회 일정 확정'):
    """미확정 시작 시각과 동일 발언 시간을 서버 소유자가 직접 지정한다."""

    def __init__(self,cog,cycle):
        """임의 기본 발언 시간을 만들지 않고 공개 설정값이 있을 때만 표시한다."""
        super().__init__()
        self.cog,self.cycle=cog,cycle
        seconds=cog.config()['debate'].get('speaking_seconds')
        self.start=discord.ui.TextInput(label='시작 시각 (KST, YYYY-MM-DD HH:MM)')
        self.seconds=discord.ui.TextInput(label='후보 한 명당 동일 발언 시간 (초)',default=str(seconds) if seconds is not None else None)
        self.add_item(self.start)
        self.add_item(self.seconds)

    async def on_submit(self,interaction):
        """소유자·음성채널·공식 날짜·전체 발언 종료를 검사하여 순서를 확정한다."""
        self.cog.require_owner(interaction)
        start=parse_kst(str(self.start))
        value=str(self.seconds).strip()
        if not value.isascii() or not value.isdigit():
            raise ValueError('공통 발언 시간은 양수 정수의 초로 입력하세요.')
        voice=self.cog.voice()
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.cog.lock:
            ident=plan_debate(db,self.cycle,voice.id,start,int(value),interaction.user.id,int(time.time()))
        await self.cog.sync_bridge()
        await interaction.followup.send(f'토론 #{ident}의 동일한 발언 시간·순서를 확정하고 국가 뉴스에 예약했습니다.',ephemeral=True)

    async def on_error(self,interaction,error):
        """토론 일정 입력 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class DebateSpeechModal(discord.ui.Modal,title='본인 차례 텍스트 발언'):
    """작성한 원문만 사용자별 TTS 설정으로 송출한다."""

    def __init__(self,cog,cycle):
        """배정 시간을 넘는 음성은 송출하지 않는다는 입력 안내를 제공한다."""
        super().__init__()
        self.cog,self.cycle=cog,cycle
        self.content=discord.ui.TextInput(label='발언 원문 (남은 시간 안에 읽을 분량)',style=discord.TextStyle.paragraph,max_length=3000)
        self.add_item(self.content)

    async def on_submit(self,interaction):
        """현재 시민·후보·본인 슬롯·텍스트 동의를 다시 검사하고 발언을 예약한다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.bot.get_cog('Parties').citizen(interaction.user.id)
        async with self.cog.lock:
            ident=enqueue_speech(db,self.cycle,interaction.user.id,str(self.content),f'debate-speech:{interaction.id}',int(time.time()))
        await self.cog.sync_bridge()
        row=db.execute('SELECT * FROM election_debate_speeches WHERE id=?',(ident,)).fetchone()
        await interaction.followup.send('ORBIT에 발언을 전달했습니다. 음성 준비·재생 결과는 토론 상태 새로고침에서 확인하세요.'
            if row['bridge_job_id'] else '발언 전달 대기: '+(row['error'] or '연동 상태 확인 중'),ephemeral=True)

    async def on_error(self,interaction,error):
        """발언 예약 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class DebateView(discord.ui.View):
    """재시작 후에도 같은 선거의 토론 참여 버튼을 연결한다."""

    def __init__(self,cog,cycle):
        """각 버튼의 실제 조작 시점에 후보·본인 권한을 검사한다."""
        super().__init__(timeout=None)
        self.cog,self.cycle=cog,cycle
        for key,label,callback,row in (('plan','소유자 일정 확정',self.plan,0),('voice','직접 음성 참여 동의',self.voice,1),
            ('text','텍스트 참여',self.text,1),('speech','본인 차례 텍스트 발언',self.speech,2),('refresh','토론 상태 새로고침',self.refresh,2)):
            button=discord.ui.Button(label=label,style=discord.ButtonStyle.secondary,custom_id=f'nexus:debate:{cycle}:{key}',row=row)
            button.callback=callback
            self.add_item(button)

    async def plan(self,interaction):
        """소유자만 공통 발언 기회와 시각을 확정한다."""
        self.cog.require_owner(interaction)
        await interaction.response.send_modal(DebatePlanModal(self.cog,self.cycle))

    async def set_mode(self,interaction,mode):
        """본인 참여 방식만 저장하고 직접 음성 선택으로 바꾸면 대기 TTS를 취소한다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.bot.get_cog('Parties').citizen(interaction.user.id)
        async with self.cog.lock:
            slot=choose_mode(db,self.cycle,interaction.user.id,mode,int(time.time()))
            row=db.execute('SELECT debate_id FROM election_debate_slots WHERE id=?',(slot,)).fetchone()
        if mode=='voice':
            self.cog.bridge.cancel_slot(row['debate_id'],slot,int(time.time()))
        await interaction.followup.send('직접 음성 참여에 동의했습니다. 배정 시간에 지정 음성채널에서 직접 발언하세요. 녹음·복제하지 않습니다.'
            if mode=='voice' else '텍스트 참여를 선택했습니다. 본인 차례에 텍스트 발언 버튼으로 입력하세요.',ephemeral=True)

    async def voice(self,interaction):
        """직접 음성 참여의 명시적 동의를 기록한다."""
        await self.set_mode(interaction,'voice')

    async def text(self,interaction):
        """음성 동의 대신 텍스트 참여를 선택한다."""
        await self.set_mode(interaction,'text')

    async def speech(self,interaction):
        """실제 전송 전 발언 원문 모달을 표시한다."""
        self.cog.require(interaction)
        await interaction.response.send_modal(DebateSpeechModal(self.cog,self.cycle))

    async def refresh(self,interaction):
        """새 메시지를 만들지 않고 공개 진행과 본인 발언 결과를 갱신한다."""
        self.cog.require(interaction)
        await interaction.response.edit_message(embed=self.cog.embed(self.cycle,interaction.user.id),view=self)

    async def on_error(self,interaction,error,item):
        """토론 권한·현재 차례 오류를 기존 비공개 안내로 전달한다."""
        await self.cog.error(interaction,error)


class ElectionDebate(commands.Cog):
    """선거 원문·일정은 Nexus에 두고 독립 음성 작업만 연동 대기열로 전달한다."""

    def __init__(self,bot):
        """국가 DB 잠금과 별도 연동 원장을 준비한다."""
        self.bot,self.lock=bot,bot.get_cog('Economy').lock
        self.bridge=None
        self.views={}

    def config(self):
        """토큰 없는 토론 공개 설정을 읽는다."""
        return load_elections()

    def require(self,interaction):
        """지정 서버에서만 토론 화면을 사용하게 한다."""
        self.bot.get_cog('Economy').require_guild(interaction)

    def require_owner(self,interaction):
        """기존 선거 일정의 서버 소유자 전용 권한을 재사용한다."""
        self.bot.get_cog('ElectionRuntime').require_owner(interaction)

    async def error(self,interaction,error):
        """토론 오류를 비공개로 안내한다."""
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    def voice(self):
        """사용자가 지정한 동일 토론 음성채널만 선택한다."""
        value=getattr(self.bot,'public_config',{}).get('ELECTION_DEBATE_VOICE_CHANNEL_ID') or self.config()['debate']['voice_channel_id']
        guild=self.bot.get_guild(self.bot.target_guild.id)
        channel=guild.get_channel(int(value)) if guild and value and str(value).isdigit() else None
        if not isinstance(channel,(discord.VoiceChannel,discord.StageChannel)):
            raise ValueError('공식 토론회 음성채널 ID를 확인하세요.')
        return channel

    def view(self,cycle):
        """선거 주기별 토론 버튼을 한 번 등록하고 재사용한다."""
        if cycle not in self.views:
            self.views[cycle]=DebateView(self,cycle)
            self.bot.add_view(self.views[cycle])
        return self.views[cycle]

    async def cog_load(self):
        """토론 원장을 확장하고 독립 DB와 영구 참여 버튼을 등록한다."""
        migrate_debate(db)
        self.bridge=DebateBridge()
        for row in db.execute('SELECT DISTINCT cycle_key FROM elections WHERE cycle_key IS NOT NULL').fetchall():
            self.view(row[0])
        self.worker.start()

    def cog_unload(self):
        """해당 기능의 주기 작업과 View만 중지한다."""
        self.worker.cancel()
        for view in self.views.values():
            view.stop()

    def embed(self,cycle,user):
        """전체 공개 진행과 본인 발언 결과를 표시하며 직접 음성은 수집하지 않는다."""
        row=db.execute('SELECT * FROM election_debates WHERE cycle_key=?',(cycle,)).fetchone()
        if not row:
            return create_embed('🎙️ 공식 토론회','세부 시작 시각과 공통 발언 시간이 아직 확정되지 않았습니다.\n소유자가 일정 확정 버튼에서 지정합니다. 음성 참여는 각 후보의 개별 동의가 필요합니다.')
        stamp=int(time.time())
        embed=create_embed('🎙️ 공식 토론회',f'<#{row["voice_id"]}> · <t:{row["starts_at"]}:F> ~ <t:{row["ends_at"]}:F>\n후보마다 {row["speaking_seconds"]}초 · 같은 음성채널 직접 음성/텍스트 TTS')
        current=db.execute('SELECT * FROM election_debate_slots WHERE debate_id=? AND starts_at<=? AND ends_at>?',(row['id'],stamp,stamp)).fetchone()
        embed.add_field(name='현재 발언',value=f'<@{current["user_id"]}> · 종료 <t:{current["ends_at"]}:R>' if current else '시작 전 또는 종료',inline=False)
        own=db.execute('SELECT * FROM election_debate_slots WHERE debate_id=? AND user_id=?',(row['id'],user)).fetchone()
        if own:
            mode={'voice':'직접 음성 동의','text':'텍스트 참여','unanswered':'미선택'}[own['mode']]
            embed.add_field(name='본인 발언',value=f'<t:{own["starts_at"]}:F> ~ <t:{own["ends_at"]}:t>\n참여: {mode}',inline=False)
            speech=db.execute('SELECT * FROM election_debate_speeches WHERE slot_id=? ORDER BY id DESC LIMIT 1',(own['id'],)).fetchone()
            if speech:
                job=self.bridge.job(speech['bridge_job_id']) if speech['bridge_job_id'] else None
                embed.add_field(name='본인 텍스트 처리',value=(job['status'] if job else speech['status'])+'\n'+((job['error'] if job else speech['error']) or '오류 없음'),inline=False)
        status=self.bridge.status(self.bot.target_guild.id)
        detail=status['state'] if status and status['last_seen']>=stamp-10 else 'ORBIT 응답 대기'
        if status and status.get('error'):
            detail+='\n'+status['error']
        embed.add_field(name='음성 연동',value=detail,inline=False)
        embed.set_footer(text='Nexus · ORBIT | 불참 자격 박탈 없음 · 직접 음성 녹음/복제 없음')
        return embed

    async def sync_bridge(self):
        """저장 일정·명시적 텍스트 원문만 전달하고 별도 DB 실패도 원문을 보존한다."""
        config=self.config()
        stamp=int(time.time())
        async with self.lock:
            advance_debates(db,stamp)
            debates=db.execute('SELECT * FROM election_debates').fetchall()
        for row in debates:
            invalid=db.execute("SELECT 1 FROM elections WHERE cycle_key=? AND (review_pending=1 OR status IN ('void','cancelled'))",(row['cycle_key'],)).fetchone()
            state=row['status'] if config['enabled'] and not invalid else 'suspended'
            self.bridge.stream(row['id'],self.bot.target_guild.id,row['voice_id'],state,row['starts_at'],row['ends_at'])
        self.bridge.expire(stamp)
        revoked=db.execute("SELECT p.id,p.bridge_job_id,s.debate_id,p.slot_id FROM election_debate_speeches p JOIN election_debate_slots s ON s.id=p.slot_id JOIN candidates c ON c.id=s.candidate_id WHERE p.status='submitted' AND s.ends_at>? AND (s.mode!='text' OR c.is_active=0)",(stamp,)).fetchall()
        for row in revoked:
            job=self.bridge.job(row['bridge_job_id']) if row['bridge_job_id'] else None
            if job and job['status']=='done':
                continue
            self.bridge.cancel_slot(row['debate_id'],row['slot_id'],stamp)
            async with self.lock:
                with transaction(db) as cursor:
                    cursor.execute("UPDATE election_debate_speeches SET status='cancelled',error='참여 방식 또는 후보 자격 변경' WHERE id=?",(row['id'],))
        pending=db.execute("SELECT p.*,s.debate_id,s.starts_at,s.ends_at,s.mode,c.is_active FROM election_debate_speeches p JOIN election_debate_slots s ON s.id=p.slot_id JOIN candidates c ON c.id=s.candidate_id WHERE p.status='pending' ORDER BY p.id LIMIT 20").fetchall()
        for row in pending:
            try:
                if row['mode']!='text' or not row['is_active'] or stamp>=row['ends_at']:
                    raise ValueError('동의 변경·후보 자격 상실 또는 발언 시간 종료')
                ident=self.bridge.submit(row['debate_id'],row['slot_id'],row['user_id'],row['content'],row['starts_at'],row['ends_at'],row['request_key'],stamp)
                async with self.lock:
                    with transaction(db) as cursor:
                        cursor.execute("UPDATE election_debate_speeches SET status='submitted',bridge_job_id=?,error=NULL WHERE id=?",(ident,row['id']))
            except ValueError as error:
                async with self.lock:
                    with transaction(db) as cursor:
                        cursor.execute("UPDATE election_debate_speeches SET status='failed',error=? WHERE id=?",(str(error)[:300],row['id']))
        completed=db.execute("SELECT p.*,d.cycle_key FROM election_debate_speeches p JOIN election_debate_slots s ON s.id=p.slot_id JOIN election_debates d ON d.id=s.debate_id WHERE p.status='submitted' ORDER BY p.id LIMIT 100").fetchall()
        for row in completed:
            job=self.bridge.job(row['bridge_job_id'])
            if not job or job['status'] in ('pending','preparing','playing'):
                continue
            async with self.lock:
                with transaction(db) as cursor:
                    cursor.execute('UPDATE election_debate_speeches SET status=?,error=? WHERE id=?',(job['status'],job['error'],row['id']))
                    if job['status']=='done':
                        from util.election_runtime import news
                        election=cursor.execute('SELECT revision FROM elections WHERE cycle_key=? ORDER BY id LIMIT 1',(row['cycle_key'],)).fetchone()
                        for index,offset in enumerate(range(0,len(row['content']),1500)):
                            content=discord.utils.escape_mentions(discord.utils.escape_markdown(row['content'][offset:offset+1500]))
                            news(cursor,f'debate-speech:{row["id"]}:{index}',row['cycle_key'],election[0],
                                '🎙️ 토론회 텍스트 발언',f'<@{row["user_id"]}> · 실제 송출 완료한 작성 원문\n\n'+content,stamp)

    @tasks.loop(seconds=2)
    async def worker(self):
        """현재 시간의 발언만 복구하고 지난 토론을 임의로 다시 방송하지 않는다."""
        if not self.bot.is_ready():
            return
        try:
            await self.sync_bridge()
        except Exception:
            LOGGER.exception('토론회 음성 연동 보류')


async def setup(bot):
    """새 슬래시 명령 없이 토론 일정·동의·텍스트 참여 서비스를 등록한다."""
    await bot.add_cog(ElectionDebate(bot))
