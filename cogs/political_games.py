"""단일 대통령 선거·가상 혁명·공개 패널과 재시도 작업자를 연결한다."""

import json
import logging
import hashlib
import time
from datetime import datetime,timezone

import discord
from discord import app_commands
from discord.ext import commands,tasks

from util.db_setup import db
from util.civic_runtime import ensure_panel
from util.debate_bridge import DebateBridge
from util.embed import create_embed
from util.moderation import transaction
from util.economy import move_money,MAX_BALANCE
from util.political_games import PoliticalGames,configuration,current_election,enqueue
from util.election_calendar import monthly,schedule_for

LOGGER=logging.getLogger(__name__)
LABELS={'REGISTRATION':'후보 등록','CAMPAIGN':'선거 활동','DEBATE':'공식 토론회','SILENCE':'선거 활동 중단','VOTING':'투표','RESULT':'개표 준비'}
OUTCOMES={'elected':'당선자 확정','vacant':'당선자 없음','cancelled':'선거 취소','scheduled':'정기 선거 대기'}
REVOLUTION_STATES={'IDLE':'준비','RECRUITING':'참가자 모집','RESOLVING':'결과 발표 준비','SUCCESS':'성공','FAILED':'실패','CANCELLED':'취소'}


def display_election():
    """개별 투표 내용이나 마감 전 득표를 포함하지 않는 공개 상태를 만든다."""
    row=current_election(db.cursor())
    term=db.execute('SELECT * FROM nexus_president_terms WHERE active=1').fetchone()
    text=f'현직 대통령: <@{term["user_id"]}> · 임기 종료 <t:{term["ends_at"]}:F>' if term else '대통령 공석'
    if not row:
        config=configuration()
        if monthly(config):
            waiting=db.execute("SELECT schedule_json FROM nexus_president_elections WHERE active=0 AND outcome='scheduled' ORDER BY starts_at LIMIT 1").fetchone()
            if waiting:schedule=json.loads(waiting[0])
            else:
                previous=db.execute("SELECT MAX(CAST(json_extract(schedule_json,'$.VOTING.start') AS INTEGER)) FROM nexus_president_elections WHERE completed_at IS NOT NULL AND json_extract(policy_json,'$.calendar.mode')='monthly'").fetchone()[0]
                now=int(time.time());schedule=schedule_for(now,config,previous)
                if now>=schedule['REGISTRATION']['end']:schedule=schedule_for(now,config,schedule['VOTING']['start'])
            embed=create_embed('🗳️ 대통령 정기 선거 일정',text+'\n투표일: 매월 2일 00:00~22:00 (한국 시간)\n개표 발표: 투표일 22:05\n현재는 정기 선거 대기 기간입니다.')
            for phase,entry in schedule.items():embed.add_field(name=LABELS[phase],value=f'<t:{entry["start"]}:F> ~ <t:{entry["end"]}:F>',inline=False)
            return embed
        return create_embed('🗳️ 대통령 선거',text+'\n현재 진행 중인 선거가 없습니다.')
    schedule=json.loads(row['schedule_json'])
    embed=create_embed('🗳️ 대통령 선거 · '+LABELS[row['phase']],text+f'\n현재 단계 종료 <t:{row["ends_at"]}:R>\n확정 투표는 변경할 수 없습니다. 동률은 1회 무작위 추첨합니다.')
    if time.time()<row['starts_at']:embed.description+='\n해당 단계는 아직 시작되지 않았습니다. 시작: '+f'<t:{row["starts_at"]}:F>'
    for phase,entry in schedule.items():embed.add_field(name=LABELS[phase],value=f'<t:{entry["start"]}:F> ~ <t:{entry["end"]}:F>',inline=False)
    return embed


class CandidateModal(discord.ui.Modal):
    """개인 후보 소개·공약·문구를 입력받는다."""

    introduction=discord.ui.TextInput(label='후보 소개',max_length=1000,style=discord.TextStyle.paragraph)
    pledges=discord.ui.TextInput(label='공약',max_length=3000,style=discord.TextStyle.paragraph)
    slogan=discord.ui.TextInput(label='선거 문구',max_length=200)

    def __init__(self,cog,election):
        """등록 화면을 열 때의 선거와 판본을 저장한다."""
        super().__init__(title='대통령 개인 후보 등록')
        self.cog,self.election=cog,election

    async def on_submit(self,interaction):
        """사용자가 확인한 등록금으로 후보 등록을 실행한다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True)
        async with self.cog.lock:
            self.cog.service.register(interaction.user.id,str(self.introduction),str(self.pledges),str(self.slogan),self.election['id'],self.election['revision'])
        await interaction.followup.send('후보 등록과 등록금 납부가 완료되었습니다.',ephemeral=True)

    async def on_error(self,interaction,error):
        """등록 실패를 개인 안내로 전달한다."""
        await self.cog.error(interaction,error)


class PoliticalModal(discord.ui.Modal):
    """후보 토론 발언이나 유료 광고 문구를 입력받는 공통 모달."""

    content=discord.ui.TextInput(label='내용',style=discord.TextStyle.paragraph,max_length=2000)

    def __init__(self,panel,kind):
        """요청한 작업과 원래 개인 화면을 저장한다."""
        super().__init__(title='토론회 텍스트 발언' if kind=='tts' else '선거 광고 신청')
        self.panel,self.kind=panel,kind

    async def on_submit(self,interaction):
        """토론 발언 또는 선거 광고를 원래 서비스로 전달한다."""
        if self.kind=='tts':await self.panel.cog.speech(interaction,str(self.content))
        else:await self.panel.cog.bot.get_cog('Advertising').purchase(interaction,str(self.content))

    async def on_error(self,interaction,error):
        """개인 요청 오류를 공개하지 않는다."""
        await self.panel.cog.error(interaction,error)


class VoteConfirmation(discord.ui.View):
    """선택한 후보와 찬반을 최종 확인하기 전까지 표를 저장하지 않는다."""

    def __init__(self,cog,user,election,candidate,support):
        """사용자·선거 판본·후보 고유키를 확정 화면에 저장한다."""
        super().__init__(timeout=180)
        self.cog,self.user,self.election,self.candidate,self.support=cog,user,election,candidate,support

    @discord.ui.button(label='투표 확정',style=discord.ButtonStyle.danger)
    async def confirm(self,interaction,button):
        """불변 투표를 저장한 뒤 개인 확인 화면의 버튼을 종료한다."""
        try:
            self.cog.require(interaction)
            if interaction.user.id!=self.user:raise ValueError('본인의 투표만 확정할 수 있습니다.')
            async with self.cog.lock:
                self.cog.service.vote(self.user,self.election['id'],self.election['revision'],self.candidate['id'],self.support)
            await interaction.response.edit_message(embed=create_embed('투표 완료','비밀투표가 저장되었습니다. 확정한 표는 변경할 수 없습니다.'),view=None)
        except Exception as error:await self.cog.error(interaction,error)

    @discord.ui.button(label='취소')
    async def cancel(self,interaction,button):
        """취소는 어떤 투표 원장도 변경하지 않는다."""
        if interaction.user.id!=self.user:
            await interaction.response.send_message('본인의 화면에서 이용하세요.',ephemeral=True)
            return
        await interaction.response.edit_message(content='투표 확인을 취소했습니다.',embed=None,view=None)


class CandidateSelect(discord.ui.Select):
    """한 페이지의 후보만 표시하고 전체 소개는 선택 후 비공개로 제공한다."""

    def __init__(self,panel):
        """최대 25개 후보의 번호와 선거 문구를 선택지로 만든다."""
        options=[discord.SelectOption(label=f'기호 {row["number"]}',description=row['slogan'][:100] or '개인 후보',value=row['id']) for row in panel.rows[panel.page*25:(panel.page+1)*25]]
        super().__init__(placeholder='후보 상세 보기',options=options)
        self.panel=panel

    async def callback(self,interaction):
        """후보 소개·공약을 보여주며 투표 가능 단계에만 확인 버튼을 제공한다."""
        self.panel.cog.require(interaction)
        if interaction.user.id!=self.panel.user:raise ValueError('본인의 후보 목록을 이용하세요.')
        candidate=next(row for row in self.panel.rows if row['id']==self.values[0])
        embed=create_embed(f'기호 {candidate["number"]} · 대통령 후보',f'<@{candidate["user_id"]}>\n{discord.utils.escape_mentions(candidate["introduction"])}\n\n공약\n{discord.utils.escape_mentions(candidate["pledges"])}')
        embed.add_field(name='후보 고유 ID',value=f'`{candidate["id"]}`',inline=False)
        if self.panel.election['phase']=='VOTING':
            view=SupportChoice(self.panel.cog,self.panel.user,self.panel.election,candidate) if len(self.panel.rows)==1 else VoteConfirmation(self.panel.cog,self.panel.user,self.panel.election,candidate,True)
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)
        else:await interaction.response.send_message(embed=embed,ephemeral=True)


class SupportChoice(discord.ui.View):
    """단독 후보 선거에서 찬성과 반대를 먼저 선택한다."""

    def __init__(self,cog,user,election,candidate):
        """최종 확인 이전의 찬반 선택 정보를 준비한다."""
        super().__init__(timeout=180)
        self.cog,self.user,self.election,self.candidate=cog,user,election,candidate

    async def choose(self,interaction,support):
        """찬반 선택 후 반드시 최종 확정 버튼을 다시 표시한다."""
        if interaction.user.id!=self.user:raise ValueError('본인의 화면을 이용하세요.')
        await interaction.response.edit_message(content='찬성표를 확정하시겠습니까?' if support else '반대표를 확정하시겠습니까?',view=VoteConfirmation(self.cog,self.user,self.election,self.candidate,support))

    @discord.ui.button(label='찬성',style=discord.ButtonStyle.success)
    async def yes(self,interaction,button):
        """단독 후보 찬성 최종 확인으로 이동한다."""
        await self.choose(interaction,True)

    @discord.ui.button(label='반대',style=discord.ButtonStyle.danger)
    async def no(self,interaction,button):
        """단독 후보 반대 최종 확인으로 이동한다."""
        await self.choose(interaction,False)


class Ballot(discord.ui.View):
    """후보자가 많아도 페이지로 나누는 개인 후보 목록."""

    def __init__(self,cog,user,election,rows,page=0):
        """선택한 선거의 공개 후보 자료만 보관한다."""
        super().__init__(timeout=300)
        self.cog,self.user,self.election,self.rows,self.page=cog,user,election,rows,page
        self.add_item(CandidateSelect(self))
        self.previous.disabled=page==0
        self.following.disabled=(page+1)*25>=len(rows)

    async def turn(self,interaction,delta):
        """원래 사용자만 후보 페이지를 바꿀 수 있게 한다."""
        if interaction.user.id!=self.user:raise ValueError('본인의 후보 목록을 이용하세요.')
        await interaction.response.edit_message(view=Ballot(self.cog,self.user,self.election,self.rows,self.page+delta))

    @discord.ui.button(label='이전',row=1)
    async def previous(self,interaction,button):
        """이전 후보 페이지로 이동한다."""
        await self.turn(interaction,-1)

    @discord.ui.button(label='다음',row=1)
    async def following(self,interaction,button):
        """다음 후보 페이지로 이동한다."""
        await self.turn(interaction,1)

    async def on_error(self,interaction,error,item):
        """후보 화면 오류를 개인 안내로 보낸다."""
        await self.cog.error(interaction,error)


class ElectionPanel(discord.ui.View):
    """재시작 후에도 최신 선거를 조회하는 공개 영구 버튼."""

    def __init__(self,cog):
        """개별 선거 ID 대신 최신 선거 조회용 고유 버튼을 등록한다."""
        super().__init__(timeout=None)
        self.cog=cog

    @discord.ui.button(label='후보 등록',custom_id='nexus:president:register',style=discord.ButtonStyle.primary)
    async def register(self,interaction,button):
        """현재 등록 단계의 모달을 연다."""
        await self.cog.register_candidate(interaction)

    @discord.ui.button(label='후보·투표',custom_id='nexus:president:ballot')
    async def ballot(self,interaction,button):
        """현재 후보를 비공개 목록으로 보여준다."""
        await self.cog.candidates(interaction)

    @discord.ui.button(label='선거 정보',custom_id='nexus:president:info')
    async def info(self,interaction,button):
        """현재 단계와 임기를 개인 메시지로 표시한다."""
        await self.cog.info(interaction)

    async def on_error(self,interaction,error,item):
        """버튼 처리 실패를 이해 가능한 비공개 안내로 보낸다."""
        await self.cog.error(interaction,error)


class CandidateDirectory(discord.ui.View):
    """후보자 목록 채널의 페이지·상세 조회 버튼을 재시작 후에도 연결한다."""

    def __init__(self,cog):
        """선거가 바뀌어도 최신 후보를 조회하는 영구 버튼을 준비한다."""
        super().__init__(timeout=None)
        self.cog=cog

    async def turn(self,interaction,delta):
        """메시지에 표시된 페이지를 기준으로 공개 후보 목록을 넘긴다."""
        self.cog.require(interaction)
        page=0
        if interaction.message.embeds:
            try:page=int(interaction.message.embeds[0].footer.text.rsplit('|',1)[-1].split('/')[0].strip())-1
            except (ValueError,AttributeError,IndexError):page=0
        embed=self.cog.directory_embed(page+delta)
        await interaction.response.edit_message(embed=embed,view=self if self.cog.directory_rows()[0] else None)

    @discord.ui.button(label='이전',custom_id='nexus:president:candidates:previous')
    async def previous(self,interaction,button):
        """이전 후보 목록 페이지로 이동한다."""
        await self.turn(interaction,-1)

    @discord.ui.button(label='다음',custom_id='nexus:president:candidates:next')
    async def following(self,interaction,button):
        """다음 후보 목록 페이지로 이동한다."""
        await self.turn(interaction,1)

    @discord.ui.button(label='후보 상세·공약',custom_id='nexus:president:candidates:details',style=discord.ButtonStyle.primary)
    async def details(self,interaction,button):
        """현재 선거의 개인 후보 상세 목록을 비공개로 연다."""
        await self.cog.candidates(interaction)

    async def on_error(self,interaction,error,item):
        """후보 목록 오류를 개인 안내로 전달한다."""
        await self.cog.error(interaction,error)


class PrivateControls(discord.ui.View):
    """사임·토론 참여·광고·혁명 참가를 본인 확인 후 처리한다."""

    def __init__(self,cog,user):
        """개인 조회자의 조작 범위를 고정한다."""
        super().__init__(timeout=300)
        self.cog,self.user=cog,user

    @discord.ui.button(label='선거 운영상 취소',style=discord.ButtonStyle.danger,row=2)
    async def cancel_election(self,interaction,button):
        """서버 소유자가 현재 선거 취소와 전액 반환을 최종 확인한다."""
        if interaction.user.id!=interaction.guild.owner_id:raise ValueError('서버 소유자만 사용할 수 있습니다.')
        row=current_election(db.cursor())
        if not row:raise ValueError('진행 중인 선거가 없습니다.')
        await interaction.response.send_message('이 선거를 운영상 취소하고 실납부 등록금을 전액 반환하시겠습니까?',view=ElectionCancellation(self.cog,dict(row)),ephemeral=True)

    async def interaction_check(self,interaction):
        """개인 화면의 소유자와 시민권을 확인한다."""
        self.cog.require(interaction)
        return interaction.user.id==self.user

    @discord.ui.button(label='대통령 사임',style=discord.ButtonStyle.danger)
    async def resign(self,interaction,button):
        """사임 최종 확인 버튼을 별도 표시한다."""
        await interaction.response.send_message('현재 대통령 임기를 종료하시겠습니까?',view=ResignConfirmation(self.cog,self.user),ephemeral=True)

    @discord.ui.button(label='직접 음성 참여 동의')
    async def voice(self,interaction,button):
        """실제 음성 수신·복제 없이 본인의 직접 참여 동의만 저장한다."""
        await self.cog.debate_mode(interaction,'voice')

    @discord.ui.button(label='텍스트·TTS 참여')
    async def text(self,interaction,button):
        """토론회 텍스트 발언 모달을 연다."""
        await interaction.response.send_modal(PoliticalModal(self,'tts'))

    @discord.ui.button(label='일일 광고 신청')
    async def advertisement(self,interaction,button):
        """일일 요금제 텍스트 광고의 신청 문구를 입력받는다."""
        await interaction.response.send_modal(PoliticalModal(self,'ad'))

    @discord.ui.button(label='혁명 참가',row=1)
    async def join(self,interaction,button):
        """모집 중인 가상 혁명에 한 번 참가한다."""
        async with self.cog.lock:self.cog.service.participate(self.user,True)
        await interaction.response.send_message('가상 혁명에 참가했습니다.',ephemeral=True)

    @discord.ui.button(label='혁명 탈퇴',row=1)
    async def leave(self,interaction,button):
        """모집 기간 동안 자신의 혁명 참가만 취소한다."""
        async with self.cog.lock:self.cog.service.participate(self.user,False)
        await interaction.response.send_message('가상 혁명에서 탈퇴했습니다.',ephemeral=True)

    async def on_error(self,interaction,error,item):
        """개인 관리 버튼의 오류를 개인 안내로 보낸다."""
        await self.cog.error(interaction,error)


class ResignConfirmation(discord.ui.View):
    """대통령의 자발적인 사임을 한 번 더 확인한다."""

    def __init__(self,cog,user):
        """사임 대상자를 화면에 고정한다."""
        super().__init__(timeout=120)
        self.cog,self.user=cog,user

    @discord.ui.button(label='사임 확정',style=discord.ButtonStyle.danger)
    async def confirm(self,interaction,button):
        """본인의 유효 임기만 종료한다."""
        try:
            self.cog.require(interaction)
            if interaction.user.id!=self.user:raise ValueError('본인만 확정할 수 있습니다.')
            async with self.cog.lock:self.cog.service.resign(self.user)
            await interaction.response.edit_message(content='사임을 처리했습니다.',view=None)
        except Exception as error:await self.cog.error(interaction,error)


class ElectionCancellation(discord.ui.View):
    """소유자의 선거 취소 최종 승인을 받는다."""

    def __init__(self,cog,election):
        """취소할 선거의 고유키와 판본을 고정한다."""
        super().__init__(timeout=120)
        self.cog,self.election=cog,election

    @discord.ui.button(label='취소 및 전액 반환 확정',style=discord.ButtonStyle.danger)
    async def confirm(self,interaction,button):
        """현재 소유자만 같은 판본의 선거 취소를 실행하게 한다."""
        try:
            if interaction.guild_id!=self.cog.bot.target_guild.id or interaction.user.id!=interaction.guild.owner_id:raise ValueError('서버 소유자만 사용할 수 있습니다.')
            async with self.cog.lock:self.cog.service.cancel_election(self.election['id'],self.election['revision'])
            await interaction.response.edit_message(content='선거 취소와 반환을 처리했습니다.',view=None)
        except Exception as error:await self.cog.error(interaction,error)


class Politics(commands.Cog):
    """대통령 단일 선거와 가상 혁명만 운영한다."""

    elections=app_commands.Group(name='선거',description='개인 대통령 선거를 이용합니다.',guild_only=True)
    revolutions=app_commands.Group(name='혁명',description='서버 권한에 영향을 주지 않는 가상 이벤트입니다.',guild_only=True)

    def __init__(self,bot):
        """공통 경제 잠금과 국가 표시 설정을 사용한다."""
        self.bot,self.lock=bot,bot.get_cog('Economy').lock
        self.service=PoliticalGames(db,bot.public_config)
        self.panel=ElectionPanel(self)
        self.bridge=DebateBridge()
        self.panel_signature=None
        self.panel_error=None
        self.directory=CandidateDirectory(self)
        self.directory_signature=None
        self.directory_error=None

    async def cog_load(self):
        """영구 버튼을 등록하고 단계 처리 작업자를 준비한다."""
        self.bot.add_view(self.panel)
        self.bot.add_view(self.directory)

    def cog_unload(self):
        """반복 작업과 영구 버튼 등록을 종료한다."""
        self.worker.cancel()
        self.panel.stop()
        self.directory.stop()

    def directory_rows(self):
        """진행 중인 선거의 후보만 읽고 종료 선거의 기록은 공개 패널에서 제외한다."""
        election=current_election(db.cursor())
        rows=[dict(row) for row in db.execute("SELECT id,user_id,number,introduction,pledges,slogan FROM nexus_president_candidates WHERE election_id=? AND status='REGISTERED' ORDER BY number",(election['id'],))] if election else []
        return election,rows

    def directory_embed(self,page=0):
        """번호·후보·소개·문구를 공개 페이지로 표시하고 득표는 포함하지 않는다."""
        election,rows=self.directory_rows()
        if not election:return create_embed('🗳️ 대통령 후보자 목록','현재 진행 중인 선거가 없습니다.')
        pages=max(1,(len(rows)+9)//10);page=max(0,min(page,pages-1))
        state=LABELS[election['phase']] if election and election['active'] else '선거 종료' if election else '선거 준비 중'
        embed=create_embed('🗳️ 대통령 후보자 목록',f'{state} · 등록 후보 {len(rows)}명\n아래 버튼에서 상세 소개와 공약을 확인하세요.')
        for row in rows[page*10:(page+1)*10]:
            intro=discord.utils.escape_markdown(discord.utils.escape_mentions(row['introduction']))[:140]
            slogan=discord.utils.escape_markdown(discord.utils.escape_mentions(row['slogan']))[:140]
            embed.add_field(name=f'기호 {row["number"]}',value=f'<@{row["user_id"]}>\n{intro}\n{slogan}\n후보 ID: `{row["id"]}`',inline=False)
        if not rows:embed.add_field(name='후보 등록',value='현재 표시할 등록 후보자가 없습니다.',inline=False)
        embed.set_footer(text=f'Nexus | 대통령 후보 목록 | {page+1}/{pages}')
        return embed

    async def refresh_directory(self,guild):
        """저장한 메시지를 재사용하고 후보·공약·단계 변경 시에만 목록을 갱신한다."""
        channel_id=int(self.bot.public_config.get('ELECTION_CANDIDATES_CHANNEL_ID') or 0)
        if not channel_id:return
        channel=guild.get_channel(channel_id)
        if not isinstance(channel,discord.TextChannel):raise ValueError('후보자 목록 텍스트 채널을 확인하세요.')
        election,rows=self.directory_rows()
        if election is None:
            signature=(channel_id,None)
            if self.directory_signature==signature:return
            await self.clear_directory(channel)
            self.directory_signature=signature
            return
        digest=hashlib.sha256(json.dumps(rows,ensure_ascii=False,sort_keys=True).encode('utf-8')).hexdigest()
        signature=(channel_id,election['id'] if election else None,election['revision'] if election else None,election['active'] if election else None,digest)
        if signature==self.directory_signature:return
        await ensure_panel(self.bot,db,channel,'president.candidates.panel',self.directory_embed(),self.directory,
            page_builder=lambda page:(self.directory_embed(page),self.directory))
        self.directory_signature=signature

    async def clear_directory(self,channel):
        """선거 종료 시 봇의 후보 패널만 제거하고 메시지를 다시 생성하지 않는다."""
        stored=db.execute("SELECT value FROM settings WHERE key='president.candidates.panel'").fetchone()
        messages={}
        if stored and str(stored[0]).isdecimal():
            try:
                message=await channel.fetch_message(int(stored[0]));messages[message.id]=message
            except discord.NotFound:pass
        async for message in channel.history(limit=100):
            if message.author.id==self.bot.user.id and any((e.footer.text or '').startswith('Nexus | 대통령 후보 목록 |') for e in message.embeds):
                messages[message.id]=message
        for message in messages.values():
            if message.author.id!=self.bot.user.id:continue
            if not any((e.footer.text or '').startswith('Nexus | 대통령 후보 목록 |') for e in message.embeds):continue
            try:await message.delete()
            except discord.NotFound:pass
        with transaction(db) as cursor:cursor.execute("DELETE FROM settings WHERE key='president.candidates.panel'")

    @commands.Cog.listener()
    async def on_ready(self):
        """접속 이후 한 개의 단계 복구 작업자만 시작한다."""
        if not self.worker.is_running():self.worker.start()

    @commands.Cog.listener()
    async def on_member_remove(self,member):
        """서버 퇴장자의 후보 자격과 대통령 임기를 종료한다."""
        if member.guild.id==self.bot.target_guild.id:await self.remove_citizenship(member.id)

    @commands.Cog.listener()
    async def on_member_update(self,before,after):
        """시민 역할 상실을 확인하고 정치 자격만 회수한다."""
        if after.guild.id!=self.bot.target_guild.id:return
        citizen=self.bot.citizen_role_id
        if citizen in {r.id for r in before.roles} and citizen not in {r.id for r in after.roles}:
            await self.remove_citizenship(after.id)

    async def remove_citizenship(self,user):
        """다른 시민 데이터는 보존하고 후보·임기·혁명 상태만 정리한다."""
        async with self.lock:
            with transaction(db) as cursor:
                cursor.execute("UPDATE nexus_president_candidates SET status='DISQUALIFIED' WHERE user_id=? AND status='REGISTERED' AND election_id IN (SELECT id FROM nexus_president_elections WHERE active=1)",(user,))
                term=cursor.execute('SELECT * FROM nexus_president_terms WHERE active=1 AND user_id=?',(user,)).fetchone()
                if term:
                    from util.political_games import create_election
                    now=int(time.time())
                    self.service.end_president(cursor,term,'시민권 상실 또는 국외 이주',now)
                    cursor.execute("UPDATE nexus_game_revolutions SET state='CANCELLED',resolved_at=? WHERE state IN ('RECRUITING','RESOLVING')",(now,))
                    create_election(cursor,now,configuration())

    def require(self,interaction):
        """지정 서버의 실제 시민만 개인 정치 이벤트에 참여시킨다."""
        if interaction.guild_id!=self.bot.target_guild.id or not isinstance(interaction.user,discord.Member) or interaction.user.bot:
            raise ValueError('지정 서버의 시민만 이용할 수 있습니다.')
        if self.bot.citizen_role_id not in {role.id for role in interaction.user.roles}:raise ValueError('시민권이 필요합니다.')

    async def error(self,interaction,error):
        """비공개 경제 오류 처리기를 재사용한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    async def cog_app_command_error(self,interaction,error):
        """정치 명령 예외를 개인 안내로 변환한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        await self.error(interaction,getattr(error,'original',error))

    async def register_candidate(self,interaction):
        """등록금과 현재 선거 판본을 모달 제목 앞 안내에서 확인한다."""
        self.require(interaction)
        election=current_election(db.cursor())
        if not election or election['phase']!='REGISTRATION':raise ValueError('현재 후보 등록 기간이 아닙니다.')
        modal=CandidateModal(self,dict(election))
        modal.title=f'대통령 등록 · {json.loads(election["policy_json"])["registration_fee"]} Nex'
        await interaction.response.send_modal(modal)

    async def candidates(self,interaction):
        """다른 시민의 투표나 집계 없이 공개 후보 목록만 표시한다."""
        self.require(interaction)
        row=current_election(db.cursor())
        if not row:raise ValueError('진행 중인 선거가 없습니다.')
        rows=[dict(c) for c in db.execute("SELECT * FROM nexus_president_candidates WHERE election_id=? AND status='REGISTERED' ORDER BY number",(row['id'],))]
        if not rows:raise ValueError('등록된 유효 후보자가 없습니다.')
        await interaction.response.send_message(embed=create_embed('대통령 후보 목록','후보를 선택해 소개·공약을 확인하세요. 투표는 최종 확인 후 확정됩니다.'),view=Ballot(self,interaction.user.id,dict(row),rows),ephemeral=True)

    async def info(self,interaction):
        """선거·대통령 정보와 개인 조작 화면을 표시한다."""
        self.require(interaction)
        await interaction.response.send_message(embed=display_election(),view=PrivateControls(self,interaction.user.id),ephemeral=True)

    @elections.command(name='정보',description='대통령 선거 단계와 임기를 확인합니다.')
    async def election_info(self,interaction:discord.Interaction):
        """단일 대통령 선거의 공개 정보를 표시한다."""
        await self.info(interaction)

    @elections.command(name='일정',description='대통령 선거 일정을 확인합니다.')
    async def election_schedule(self,interaction:discord.Interaction):
        """현재 선거의 참여 가능 시간을 표시한다."""
        await self.info(interaction)

    @elections.command(name='출마',description='등록금을 납부하고 개인 대통령 후보로 등록합니다.')
    async def register(self,interaction:discord.Interaction):
        """개인 후보 등록 모달을 연다."""
        await self.register_candidate(interaction)

    @elections.command(name='사퇴',description='반환 없이 본인의 후보 등록을 종료합니다.')
    async def withdraw(self,interaction:discord.Interaction):
        """본인 후보만 사퇴 처리한다."""
        self.require(interaction)
        async with self.lock:self.service.withdraw(interaction.user.id)
        await interaction.response.send_message('후보 등록을 종료했습니다. 자진 사퇴 등록금은 반환하지 않습니다.',ephemeral=True)

    @elections.command(name='후보자',description='개인 후보와 공약을 확인합니다.')
    async def candidate_list(self,interaction:discord.Interaction):
        """개인 후보 목록을 비공개로 연다."""
        await self.candidates(interaction)

    @elections.command(name='공약',description='선거 활동 기간의 본인 공약을 등록·수정합니다.')
    @app_commands.rename(content='message')
    async def pledge(self,interaction:discord.Interaction,content:str):
        """홍보 가능 단계에서만 본인의 공약을 변경한다."""
        self.require(interaction)
        async with self.lock:
            with transaction(db) as cursor:
                row=current_election(cursor)
                if not row or row['phase'] not in ('REGISTRATION','CAMPAIGN','DEBATE') or time.time()>=row['ends_at']:raise ValueError('선거 활동 가능 기간이 아닙니다.')
                if not content.strip():raise ValueError('공약 내용을 입력하세요.')
                changed=cursor.execute("UPDATE nexus_president_candidates SET pledges=? WHERE election_id=? AND user_id=? AND status='REGISTERED'",(content[:3000],row['id'],interaction.user.id)).rowcount
                if not changed:raise ValueError('등록된 본인 후보가 없습니다.')
        await interaction.response.send_message('공약을 저장했습니다.',ephemeral=True)

    @elections.command(name='투표',description='후보를 조회하고 최종 확인을 거쳐 투표합니다.')
    @app_commands.rename(candidate='id')
    async def vote(self,interaction:discord.Interaction,candidate:str):
        """명령 인자를 실제 후보 고유 ID로 확인한 뒤 확정 화면을 연다."""
        self.require(interaction)
        row=current_election(db.cursor())
        if not row or row['phase']!='VOTING':raise ValueError('투표 기간이 아닙니다.')
        entry=db.execute("SELECT * FROM nexus_president_candidates WHERE id=? AND election_id=? AND status='REGISTERED'",(candidate,row['id'])).fetchone()
        if not entry:raise ValueError('후보 목록의 올바른 고유 ID를 입력하세요.')
        count=db.execute("SELECT count(*) FROM nexus_president_candidates WHERE election_id=? AND status='REGISTERED'",(row['id'],)).fetchone()[0]
        view=SupportChoice(self,interaction.user.id,dict(row),dict(entry)) if count==1 else VoteConfirmation(self,interaction.user.id,dict(row),dict(entry),True)
        await interaction.response.send_message(embed=create_embed('최종 투표 확인',f'기호 {entry["number"]} <@{entry["user_id"]}>\n{entry["pledges"]}'),view=view,ephemeral=True)

    @elections.command(name='결과',description='마감 이후 공개된 대통령 선거 결과를 조회합니다.')
    async def results(self,interaction:discord.Interaction):
        """후보별 마감 집계만 공개하고 개별 표는 읽지 않는다."""
        self.require(interaction)
        row=db.execute('SELECT * FROM nexus_president_elections WHERE result_json IS NOT NULL ORDER BY completed_at DESC LIMIT 1').fetchone()
        if not row:raise ValueError('공개된 선거 결과가 없습니다.')
        result=json.loads(row['result_json'])
        candidates=db.execute('SELECT id,user_id,number FROM nexus_president_candidates WHERE election_id=? ORDER BY number',(row['id'],)).fetchall()
        text='\n'.join(f'기호 {c["number"]} <@{c["user_id"]}>: {result["counts"].get(c["id"],0)}표' for c in candidates)
        await interaction.response.send_message(embed=create_embed('대통령 선거 결과',text+f'\n투표율 {result["turnout"]}%'),ephemeral=True)

    @elections.command(name='기록',description='완료된 대통령 선거의 공개 기록을 확인합니다.')
    async def records(self,interaction:discord.Interaction):
        """개별 투표 정보 없이 최근 완료 선거만 표시한다."""
        self.require(interaction)
        rows=db.execute('SELECT id,outcome,completed_at FROM nexus_president_elections WHERE active=0 ORDER BY completed_at DESC LIMIT 20').fetchall()
        await interaction.response.send_message(embed=create_embed('대통령 선거 기록','\n'.join(f'{r["id"][:8]} · {OUTCOMES.get(r["outcome"],"선거 종료")} · <t:{r["completed_at"]}:F>' for r in rows) or '완료된 선거가 없습니다.'),ephemeral=True)

    @revolutions.command(name='개최',description='현직 대통령에 대한 가상 혁명을 개최합니다.')
    @app_commands.rename(name='name',content='content')
    async def revolution_open(self,interaction:discord.Interaction,name:str,content:str):
        """게임 내부 혁명 모집을 시작한다."""
        self.require(interaction)
        async with self.lock:self.service.open_revolution(interaction.user.id,name,content)
        await interaction.response.send_message('가상 혁명 모집을 시작했습니다.',ephemeral=True)

    @revolutions.command(name='참가',description='모집 중인 가상 혁명에 참가합니다.')
    async def revolution_join(self,interaction:discord.Interaction):
        """중복되지 않는 본인 참가만 기록한다."""
        self.require(interaction)
        async with self.lock:self.service.participate(interaction.user.id,True)
        await interaction.response.send_message('참가했습니다.',ephemeral=True)

    @revolutions.command(name='탈퇴',description='모집 중인 가상 혁명에서 탈퇴합니다.')
    async def revolution_leave(self,interaction:discord.Interaction):
        """본인의 모집 참가만 취소한다."""
        self.require(interaction)
        async with self.lock:self.service.participate(interaction.user.id,False)
        await interaction.response.send_message('탈퇴했습니다.',ephemeral=True)

    @revolutions.command(name='정보',description='현재 가상 혁명과 참가 상태를 확인합니다.')
    async def revolution_info(self,interaction:discord.Interaction):
        """참가 인원과 고정 정책에 따른 현재 성공률을 표시한다."""
        self.require(interaction)
        row=db.execute("SELECT * FROM nexus_game_revolutions WHERE state IN ('RECRUITING','RESOLVING')").fetchone()
        if not row:raise ValueError('진행 중인 가상 혁명이 없습니다.')
        count=db.execute('SELECT count(*) FROM nexus_game_revolution_members WHERE revolution_id=?',(row['id'],)).fetchone()[0]
        chance=min(10000,count*json.loads(row['policy_json'])['chance_per_person_bps'])/100
        await interaction.response.send_message(embed=create_embed(row['name'],f'{row["description"]}\n참가 {count}명 · 성공률 {chance:.1f}% · <t:{row["ends_at"]}:R>'),view=PrivateControls(self,interaction.user.id),ephemeral=True)

    @revolutions.command(name='기록',description='가상 혁명의 확정 결과를 조회합니다.')
    async def revolution_records(self,interaction:discord.Interaction):
        """실패에 따른 몰수나 처벌 없이 결과 기록만 표시한다."""
        self.require(interaction)
        rows=db.execute('SELECT name,state,resolved_at FROM nexus_game_revolutions WHERE resolved_at IS NOT NULL ORDER BY resolved_at DESC LIMIT 20').fetchall()
        await interaction.response.send_message(embed=create_embed('가상 혁명 기록','\n'.join(f'{r["name"]}: {REVOLUTION_STATES.get(r["state"],"종료")} · <t:{r["resolved_at"]}:F>' for r in rows) or '기록이 없습니다.'),ephemeral=True)

    async def debate_mode(self,interaction,mode):
        """직접 음성 참여에 대한 명시적 동의만 영속 저장한다."""
        self.require(interaction)
        row=current_election(db.cursor())
        if not row or row['phase'] not in ('CAMPAIGN','DEBATE'):raise ValueError('토론 준비 또는 진행 기간이 아닙니다.')
        candidate=db.execute("SELECT id,number FROM nexus_president_candidates WHERE election_id=? AND user_id=? AND status='REGISTERED'",(row['id'],interaction.user.id)).fetchone()
        if not candidate:raise ValueError('현재 선거의 후보자만 참여할 수 있습니다.')
        async with self.lock:
            with transaction(db) as cursor:
                cursor.execute('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(f'debate-consent:{row["id"]}:{interaction.user.id}',mode))
        self.bridge.cancel_slot(int(row['id'][:15],16),candidate['number'],int(time.time()))
        await interaction.response.send_message('직접 음성 참여 동의를 저장했습니다. 별도 녹음·음성 복제는 하지 않습니다.',ephemeral=True)

    async def speech(self,interaction,text):
        """본인에게 균등 배정된 토론 시간에 텍스트 발언을 대기열에 기록한다."""
        self.require(interaction)
        now=int(time.time())
        async with self.lock:
            with transaction(db) as cursor:
                row=current_election(cursor)
                if not row or row['phase']!='DEBATE':raise ValueError('토론회 진행 기간이 아닙니다.')
                candidates=cursor.execute("SELECT * FROM nexus_president_candidates WHERE election_id=? AND status='REGISTERED' ORDER BY number",(row['id'],)).fetchall()
                position=next((i for i,c in enumerate(candidates) if c['user_id']==interaction.user.id),None)
                if position is None:raise ValueError('현재 후보자만 발언할 수 있습니다.')
                seconds=min(configuration()['debate']['speaking_seconds'],max(1,(row['ends_at']-row['starts_at'])//len(candidates)))
                start=row['starts_at']+position*seconds;end=start+seconds
                if not start<=now<end:raise ValueError(f'본인 발언 시간은 <t:{start}:F> ~ <t:{end}:F>입니다.')
                cursor.execute('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(f'debate-consent:{row["id"]}:{interaction.user.id}','tts'))
                enqueue(cursor,f'debate:{interaction.id}','tts',dict(election=row['id'],stream=int(row['id'][:15],16),slot=candidates[position]['number'],user=interaction.user.id,text=text[:2000],start=start,end=end),now)
        await interaction.response.send_message('본인 발언 시간의 TTS 대기열에 저장했습니다.',ephemeral=True)

    async def deliver(self,guild):
        """확정된 결과를 재처리하지 않고 뉴스·역할·TTS 외부 작업만 재시도한다."""
        rows=db.execute("SELECT * FROM nexus_game_outbox WHERE status='PENDING' AND next_at<=? ORDER BY next_at,event_key LIMIT 10",(int(time.time()),)).fetchall()
        for row in rows:
            try:
                payload=json.loads(row['payload'])
                if row['kind']=='news':
                    channel=guild.get_channel(int(self.bot.public_config.get('NATIONAL_NEWS_CHANNEL_ID') or 0))
                    if not channel:raise ValueError('국가 뉴스 채널을 설정하세요.')
                    marker='Nexus · '+row['event_key']
                    previous=None
                    async for message in channel.history(limit=None,after=datetime.fromtimestamp(max(0,payload.get('_created_at',0)-5),timezone.utc)):
                        if message.author.id==self.bot.user.id and message.embeds and message.embeds[0].footer.text==marker:previous=message;break
                    if not previous:
                        embed=create_embed(payload['title'],payload['description'][:4000]);embed.set_footer(text=marker)
                        await channel.send(embed=embed,allowed_mentions=discord.AllowedMentions.none())
                elif row['kind']=='role':
                    raw=self.bot.public_config.get('ELECTION_PRESIDENT_ROLE_ID')
                    role=guild.get_role(int(raw or 0))
                    if not role:raise ValueError('대통령 역할을 설정하세요.')
                    if any(getattr(role.permissions,name) for name in ('administrator','manage_guild','manage_roles','manage_channels','ban_members','kick_members','moderate_members')):
                        raise ValueError('대통령 게임 역할에는 실제 서버 관리 권한을 둘 수 없습니다.')
                    try:member=await guild.fetch_member(payload['user'])
                    except discord.NotFound:member=None
                    if member:
                        desired=db.execute('SELECT 1 FROM nexus_president_terms WHERE active=1 AND user_id=?',(member.id,)).fetchone() is not None
                        if desired and role not in member.roles:await member.add_roles(role,reason='대통령 임기 동기화')
                        elif not desired and role in member.roles:await member.remove_roles(role,reason='대통령 임기 종료')
                elif row['kind']=='refund':
                    with transaction(db) as cursor:
                        refund=cursor.execute('''SELECT r.*,p.paid FROM nexus_president_refunds r
                            JOIN nexus_president_refund_payments p USING(election_id,candidate_id)
                            WHERE r.election_id=? AND r.candidate_id=?''',(payload['election'],payload['candidate'])).fetchone()
                        balance=cursor.execute('SELECT balance FROM citizens WHERE user_id=?',(payload['user'],)).fetchone()[0]
                        payment=min(refund['amount']-refund['paid'],max(0,MAX_BALANCE-balance))
                        if payment:
                            move_money(cursor,'mint',f'user:{payload["user"]}',payment,'election_fee_refund',refund['request_key']+f':part:{refund["paid"]}',int(time.time()),'대통령 등록금 미지급 반환')
                            cursor.execute('UPDATE nexus_president_refund_payments SET paid=paid+? WHERE election_id=? AND candidate_id=?',(payment,payload['election'],payload['candidate']))
                        remaining=refund['amount']-refund['paid']-payment
                    if remaining:raise ValueError('계좌 보유 한도로 등록금 일부 반환 대기 중입니다.')
                else:
                    preference=db.execute('SELECT value FROM settings WHERE key=?',(f'debate-consent:{payload.get("election")}:{payload["user"]}',)).fetchone()
                    valid=db.execute("SELECT 1 FROM nexus_president_candidates c JOIN nexus_president_elections e ON e.id=c.election_id WHERE c.election_id=? AND c.user_id=? AND c.status='REGISTERED' AND e.active=1 AND e.phase='DEBATE'",(payload.get('election'),payload['user'])).fetchone()
                    if time.time()<payload['end'] and preference and preference[0]=='tts' and valid:
                        self.bridge.submit(payload['stream'],payload['slot'],payload['user'],payload['text'],payload['start'],payload['end'],row['event_key'],int(time.time()))
                with transaction(db) as cursor:cursor.execute("UPDATE nexus_game_outbox SET status='DONE',completed_at=? WHERE event_key=?",(int(time.time()),row['event_key']))
            except Exception as error:
                with transaction(db) as cursor:cursor.execute('UPDATE nexus_game_outbox SET attempts=attempts+1,next_at=?,last_error=? WHERE event_key=?',(int(time.time())+min(3600,30*2**min(row['attempts'],7)),type(error).__name__,row['event_key']))
                if row['attempts']==0:LOGGER.warning('정치 이벤트 외부 반영 대기: %s · %s',row['kind'],type(error).__name__)

    @tasks.loop(seconds=30)
    async def worker(self):
        """단계 복구와 제한된 외부 작업을 분리하여 진행한다."""
        try:
            guild=self.bot.get_guild(self.bot.target_guild.id)
            if not guild:return
            async with self.lock:self.service.tick()
            row=current_election(db.cursor())
            active_stream=int(row['id'][:15],16) if row and row['phase']=='DEBATE' else None
            self.bridge.close_except(guild.id,active_stream,int(time.time()))
            if row:
                voice=int(self.bot.public_config.get('ELECTION_DEBATE_VOICE_CHANNEL_ID') or 0)
                self.bridge.stream(int(row['id'][:15],16),guild.id,voice,'active' if row['phase']=='DEBATE' else 'closed',row['starts_at'],row['ends_at'])
            await self.deliver(guild)
            channel=guild.get_channel(int(self.bot.public_config.get('ELECTION_BALLOT_CHANNEL_ID') or 0))
            signature=(row['id'],row['revision']) if row else None
            try:
                if channel and signature!=self.panel_signature:
                    await ensure_panel(self.bot,db,channel,'president.panel',display_election(),self.panel)
                    self.panel_signature=signature
                self.panel_error=None
            except Exception as error:
                if self.panel_error!=type(error).__name__:LOGGER.warning('투표소 패널 갱신 대기: %s',type(error).__name__)
                self.panel_error=type(error).__name__
            try:
                await self.refresh_directory(guild)
                self.directory_error=None
            except Exception as error:
                if self.directory_error!=type(error).__name__:LOGGER.warning('후보자 목록 갱신 대기: %s',type(error).__name__)
                self.directory_error=type(error).__name__
        except Exception:LOGGER.exception('정치 게임 처리 오류')


async def setup(bot):
    """구 정치기관 없이 단일 대통령 선거·가상 혁명 Cog만 연결한다."""
    await bot.add_cog(Politics(bot))
