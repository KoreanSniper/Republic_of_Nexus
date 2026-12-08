"""정기 선거 일정·권한·공지·소유자 검토를 실제 Discord 처리기에 연결한다."""

import asyncio
from datetime import datetime,timedelta,timezone
import json
import logging
import time

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.economy import KST
from util.embed import create_embed
from util.moderation import transaction
from util.election_schedule import load_elections,KINDS
from util.election_candidates import ensure_elections,reconcile_candidates
from util.election_runtime import (migrate_election_runtime,seed_election_clock,capture_outage_review,
    record_clock_heartbeat,advance_election_clock,permission_modes,PHASE_NAMES,approve_original_schedule,revise_schedule,extend_voting)
from util.election_permissions import sync_election_permissions

LOGGER=logging.getLogger(__name__)


def parse_kst(value):
    """설정 모달의 한국 날짜·시각을 UTC 정수 타임스탬프로 바꾼다."""
    try:
        return int(datetime.strptime(value.strip(),'%Y-%m-%d %H:%M').replace(tzinfo=KST).timestamp())
    except ValueError as error:
        raise ValueError('시각은 2027-01-02 22:00 형식의 KST로 입력하세요.') from error


def parse_range(value):
    """세로선으로 구분한 시작·마감 시각을 검사한다."""
    parts=value.split('|')
    if len(parts)!=2:
        raise ValueError('시작 | 마감 두 시각을 입력하세요.')
    return tuple(parse_kst(part) for part in parts)


class ElectionScheduleModal(discord.ui.Modal,title='정기 선거 전체 일정 조정'):
    """기존 기록과 임기 종료를 보존하는 소유자 일정 수정 화면이다."""

    def __init__(self,cog,cycle):
        """현재 저장된 일정으로 입력란을 채우며 임의 연장 시간을 선택하지 않는다."""
        super().__init__()
        self.cog,self.cycle=cog,cycle
        row=db.execute('SELECT schedule_json FROM elections WHERE cycle_key=? ORDER BY id LIMIT 1',(cycle,)).fetchone()
        schedule=json.loads(row[0])
        def text(key):
            """기존 예정 시각을 한국 시간 입력 문자열로 바꾼다."""
            return datetime.fromtimestamp(schedule[key],KST).strftime('%Y-%m-%d %H:%M')
        self.registration=discord.ui.TextInput(label='후보 등록 시작 | 마감 (KST)',default=text('registration_start')+' | '+text('registration_end'))
        self.debate=discord.ui.TextInput(label='토론회 날짜 (YYYY-MM-DD)',default=datetime.fromtimestamp(schedule['debate'],KST).strftime('%Y-%m-%d'))
        self.campaign=discord.ui.TextInput(label='선거운동 종료 (YYYY-MM-DD HH:MM)',default=text('campaign_end'))
        self.voting=discord.ui.TextInput(label='투표 시작 | 마감 (KST)',default=text('vote_start')+' | '+text('vote_end'))
        self.result=discord.ui.TextInput(label='개표 발표 예정 (YYYY-MM-DD HH:MM)',default=text('result'))
        for item in (self.registration,self.debate,self.campaign,self.voting,self.result):
            self.add_item(item)

    async def on_submit(self,interaction):
        """소유자 권한과 투표 유무를 재검사하고 일정 개정을 저장한다."""
        self.cog.require_owner(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        start,end=parse_range(str(self.registration))
        vote_start,vote_end=parse_range(str(self.voting))
        schedule=dict(registration_start=start,registration_end=end,debate=parse_kst(str(self.debate)+' 00:00'),
            campaign_end=parse_kst(str(self.campaign)),vote_start=vote_start,vote_end=vote_end,result=parse_kst(str(self.result)))
        async with self.cog.lock:
            revision=revise_schedule(db,self.cycle,schedule,interaction.user.id,int(time.time()))
        await interaction.followup.send(f'일정 개정 {revision}을 저장했습니다. 기존 후보·납부·사퇴 기록과 원래 임기 종료일은 유지합니다.',ephemeral=True)

    async def on_error(self,interaction,error):
        """일정 입력 오류를 비공개로 설명한다."""
        await self.cog.error(interaction,error)


class VotingExtensionModal(discord.ui.Modal,title='기존 표 보존 투표 기간 연장'):
    """개표 전 투표의 새 마감·발표 시각만 소유자가 지정한다."""

    def __init__(self,cog,cycle):
        """후보 등록·선거운동·원래 임기를 바꾸는 입력은 제공하지 않는다."""
        super().__init__()
        self.cog,self.cycle=cog,cycle
        self.end=discord.ui.TextInput(label='새 투표 마감 (KST YYYY-MM-DD HH:MM)')
        self.result=discord.ui.TextInput(label='새 개표 발표 (KST YYYY-MM-DD HH:MM)')
        self.add_item(self.end)
        self.add_item(self.result)

    async def on_submit(self,interaction):
        """소유자 권한과 개표 여부를 재검사하고 기존 표를 유지하여 연장한다."""
        self.cog.require_owner(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.cog.lock:
            ident=extend_voting(db,self.cycle,parse_kst(str(self.end)),parse_kst(str(self.result)),interaction.user.id,int(time.time()))
        await interaction.followup.send(f'투표 연장 #{ident}을 저장했습니다. 기존 표·선거구를 유지하며 후보 등록과 선거운동은 다시 열지 않습니다.',ephemeral=True)

    async def on_error(self,interaction,error):
        """기간·권한 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class ElectionReviewView(discord.ui.View):
    """정기 선거 검토 결정을 소유자에게만 허용하는 영구 버튼이다."""

    def __init__(self,cog,cycle):
        """선거 월을 고정하여 이전 화면의 다른 선거 조작을 막는다."""
        super().__init__(timeout=None)
        self.cog,self.cycle=cog,cycle
        for row,(key,label,callback) in enumerate((('approve','검토 후 원래 일정 유지',self.approve),('revise','투표 전 일정 조정',self.revise))):
            button=discord.ui.Button(label=label,style=discord.ButtonStyle.secondary,custom_id=f'nexus:election-review:{cycle}:{key}',row=row)
            button.callback=callback
            self.add_item(button)
        runoff_button=discord.ui.Button(label='미확정 결선 시간 조정',style=discord.ButtonStyle.secondary,
            custom_id=f'nexus:election-review:{cycle}:runoff',row=2)
        runoff_button.callback=self.runoff
        self.add_item(runoff_button)
        rerun_button=discord.ui.Button(label='기록 보존 무효·재선거',style=discord.ButtonStyle.danger,
            custom_id=f'nexus:election-review:{cycle}:rerun',row=4)
        rerun_button.callback=self.rerun
        self.add_item(rerun_button)
        extension_button=discord.ui.Button(label='기존 표 보존 투표 연장',style=discord.ButtonStyle.primary,
            custom_id=f'nexus:election-review:{cycle}:extend',row=4)
        extension_button.callback=self.extend
        self.add_item(extension_button)
        rows=db.execute('SELECT cycle_key FROM elections WHERE review_pending=1 GROUP BY cycle_key ORDER BY cycle_key LIMIT 24').fetchall()
        months=[r[0] for r in rows]
        if cycle not in months:
            months.append(cycle)
        if len(months)>1:
            select=discord.ui.Select(placeholder='현재 또는 이전 검토 선거 월 선택',options=[discord.SelectOption(label=value,value=value) for value in sorted(months)],custom_id=f'nexus:election-review:{cycle}:month',row=3)
            select.callback=self.month
            self.add_item(select)

    async def month(self,interaction):
        """장기 중단으로 지난 선거도 소유자가 명시적으로 선택하여 검토한다."""
        self.cog.require_owner(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        cycle=interaction.data['values'][0]
        row=db.execute('SELECT election_type FROM elections WHERE cycle_key=? ORDER BY id LIMIT 1',(cycle,)).fetchone()
        if not row:
            raise ValueError('해당 선거 주기가 없습니다.')
        await self.cog.info_cycle(interaction,row['election_type'],cycle)

    async def approve(self,interaction):
        """검토 경고를 해제하되 이미 저장한 결과나 기록을 초기화하지 않는다."""
        self.cog.require_owner(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.cog.lock:
            approve_original_schedule(db,self.cycle,interaction.user.id,int(time.time()))
        await interaction.followup.send('원래 일정을 유지하도록 승인했습니다. 저장된 현재 단계에서 처리를 이어갑니다.',ephemeral=True)

    async def revise(self,interaction):
        """실제 기록 변경 전 현재 일정과 조건을 모달로 보여준다."""
        self.cog.require_owner(interaction)
        await interaction.response.send_modal(ElectionScheduleModal(self.cog,self.cycle))

    async def runoff(self,interaction):
        """소유자만 기존 표를 보존하는 미확정 결선 일정 창을 연다."""
        self.cog.require_owner(interaction)
        from cogs.election_results import RunoffScheduleModal
        await interaction.response.send_modal(RunoffScheduleModal(self.cog.bot.get_cog('ElectionResults'),self.cycle))

    async def rerun(self,interaction):
        """소유자가 정확한 선거를 골라 기존 표를 보존하는 무효·재선거를 관리한다."""
        self.cog.require_owner(interaction)
        law=self.cog.bot.get_cog('ElectionLaw')
        if law is None:
            raise ValueError('선거법 관리 처리기가 아직 준비되지 않았습니다.')
        await law.open_rerun_picker(interaction,self.cycle)

    async def extend(self,interaction):
        """소유자에게 기존 표를 삭제하지 않는 마감 연장 창을 제공한다."""
        self.cog.require_owner(interaction)
        await interaction.response.send_modal(VotingExtensionModal(self.cog,self.cycle))

    async def on_error(self,interaction,error,item):
        """검토 권한 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class ElectionRuntime(commands.Cog):
    """달력 사건과 외부 효과를 분리하여 반복 요청·재접속을 복구한다."""

    def __init__(self,bot):
        """짧은 DB 잠금과 외부 전송 잠금을 분리한다."""
        self.bot,self.lock=bot,bot.get_cog('Economy').lock
        self.delivery_lock=asyncio.Lock()
        self.views={}
        self.errors={}

    def config(self):
        """토큰 없는 공개 선거 설정을 읽는다."""
        return load_elections()

    def require_owner(self,interaction):
        """지정 서버의 소유자만 선거 검토와 일정 변경을 실행하게 한다."""
        self.bot.get_cog('Economy').require_guild(interaction)
        if interaction.user.id!=interaction.guild.owner_id:
            raise ValueError('서버 소유자만 선거 일정 검토·조정을 실행할 수 있습니다.')

    async def error(self,interaction,error):
        """기존 경제 처리기의 비공개 오류 응답을 사용한다."""
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    def report(self,key,detail):
        """동일 설정·권한 오류는 원인이 바뀔 때만 기록한다."""
        if self.errors.get(key)!=detail:
            LOGGER.warning('선거 처리 보류 · %s · %s',key,detail)
        self.errors[key]=detail

    async def cog_load(self):
        """DB 복구와 영구 검토 버튼 등록 후 정상 접속 중에만 자동 작업한다."""
        migrate_election_runtime(db)
        config=self.config()
        seed_election_clock(db,int(time.time()),config)
        if config['enabled']:
            self.advance(int(time.time()))
        else:
            record_clock_heartbeat(db,int(time.time()))
        for row in db.execute('SELECT DISTINCT cycle_key FROM elections WHERE cycle_key IS NOT NULL').fetchall():
            self.review_view(row['cycle_key'])
        self.worker.start()

    def cog_unload(self):
        """자동 작업과 소유 View만 종료한다."""
        self.worker.cancel()
        for view in self.views.values():
            view.stop()

    def review_view(self,cycle):
        """동일 선거 월의 소유자 버튼을 한 번만 등록한다."""
        if cycle not in self.views:
            self.views[cycle]=ElectionReviewView(self,cycle)
            self.bot.add_view(self.views[cycle])
        return self.views[cycle]

    def advance(self,stamp):
        """마지막 정상 시각과 누락 사건을 처리한 뒤 현재 하트비트를 저장한다."""
        old=db.execute("SELECT value FROM settings WHERE key='election.clock.heartbeat'").fetchone()
        capture_outage_review(db,int(old[0]) if old else None,stamp)
        advance_election_clock(db,stamp)
        record_clock_heartbeat(db,stamp)

    async def channel(self,guild,name,config):
        """루트 채널 ID를 우선하고 미사용 홍보 채널의 빈 설정은 조용히 건너뛴다."""
        mapping={'ballot':'ELECTION_BALLOT_CHANNEL_ID','campaign':'ELECTION_CAMPAIGN_CHANNEL_ID','news':'NATIONAL_NEWS_CHANNEL_ID'}
        ident=getattr(self.bot,'public_config',{}).get(mapping[name]) or config['channels'].get(name)
        if not ident:
            if name=='ballot':
                self.report(name,f'{mapping[name]} 설정이 비어 있습니다.')
            else:
                self.errors.pop(name,None)
            return None
        if not str(ident).isascii() or not str(ident).isdecimal():
            raise ValueError(f'{mapping[name]}에는 채널 ID 숫자를 입력하세요.')
        channel=guild.get_channel(int(ident))
        if channel is None:
            channel=await guild.fetch_channel(int(ident))
        if not isinstance(channel,discord.TextChannel) or channel.guild.id!=guild.id:
            raise ValueError(f'{mapping[name]}가 지정 서버의 텍스트 채널이 아닙니다.')
        self.errors.pop(name,None)
        return channel

    async def sync_permissions(self,guild,config):
        """현재 시각 권한만 적용하며 과거 단계의 공개·잠금을 순서대로 재연하지 않는다."""
        if not config['enabled']:
            await sync_election_permissions(db,guild,None,None,None,None,None)
            return
        channels={}
        for name in ('ballot','campaign'):
            try:
                channels[name]=await self.channel(guild,name,config)
            except discord.NotFound:
                channels[name]=None
                self.report(name,'설정된 채널이 삭제되었거나 서버에 없습니다. 해당 채널만 건너뜁니다.')
            except (discord.HTTPException,ValueError) as error:
                channels[name]=None
                self.report(name,f'채널 확인 실패: {error}. 해당 채널만 건너뜁니다.')
        ballot,campaign=channels['ballot'],channels['campaign']
        modes=permission_modes(db,int(time.time()),config['enabled'])
        citizen=guild.get_role(self.bot.citizen_role_id) if self.bot.citizen_role_id else None
        await sync_election_permissions(db,guild,ballot,campaign,citizen,*modes)

    def news_embed(self,row):
        """개별 투표 정보 없이 저장된 일정 공지와 재전송 식별자만 만든다."""
        data=json.loads(row['payload'])
        embed=create_embed(data['title'],data['description'],discord.Color(0x3498DB))
        embed.set_footer(text=f'Nexus | 선거 일정 · 공지 #{row["id"]}')
        return embed

    async def flush_news(self,guild,config):
        """응답 유실은 최근 이력으로 확인하고 확인 불가 상태에서 중복 전송하지 않는다."""
        async with self.delivery_lock:
            stamp=int(time.time())
            rows=db.execute("SELECT * FROM election_news_outbox WHERE status IN ('pending','sending','uncertain') AND next_attempt_at<=? ORDER BY id LIMIT 3",(stamp,)).fetchall()
            if not rows:
                return
            for row in rows:
                current=db.execute('SELECT status FROM election_news_outbox WHERE id=?',(row['id'],)).fetchone()
                if current is None or current['status'] not in ('pending','sending','uncertain'):
                    continue
                sending=False
                try:
                    channel=await self.channel(guild,'news',config)
                    if channel is None:
                        raise ValueError('NATIONAL_NEWS_CHANNEL_ID를 설정하세요.')
                    message=None
                    if row['status'] in ('sending','uncertain'):
                        if row['channel_id']!=channel.id:
                            raise ValueError('전송 결과 확인 전에 뉴스 채널을 변경했습니다. 이전 채널 이력을 먼저 확인해야 합니다.')
                        after=datetime.fromtimestamp(row['attempt_at']-30,timezone.utc)
                        before=datetime.fromtimestamp(row['attempt_at']+120,timezone.utc)
                        marker=f'Nexus | 선거 일정 · 공지 #{row["id"]}'
                        async for candidate in channel.history(limit=None,after=after,before=before,oldest_first=True):
                            if candidate.author.id==self.bot.user.id and any(getattr(embed.footer,'text',None)==marker for embed in candidate.embeds):
                                message=candidate
                                break
                        if message is None and stamp<row['attempt_at']+120:
                            raise ValueError('전송 응답 확인 유예 중입니다. 기존 메시지를 확인한 뒤 재시도합니다.')
                    if message is None:
                        if row['event_key'].startswith('candidate-intro:'):
                            from util.election_advertising import campaign_open
                            candidate_id=int(row['event_key'].split(':')[-1])
                            candidate=db.execute('SELECT c.is_active,e.* FROM candidates c JOIN elections e ON e.id=c.election_id WHERE c.id=?',(candidate_id,)).fetchone()
                            if not candidate or not candidate['is_active'] or not campaign_open(db.cursor(),candidate,stamp):
                                with transaction(db) as cursor:
                                    cursor.execute("UPDATE election_news_outbox SET status='expired' WHERE id=?",(row['id'],))
                                continue
                        with transaction(db) as cursor:
                            claimed=cursor.execute("UPDATE election_news_outbox SET status='sending',attempt_at=?,channel_id=? WHERE id=? AND status IN ('pending','sending','uncertain')",(stamp,channel.id,row['id'])).rowcount
                        if not claimed:
                            continue
                        from cogs.election_advertising import attach_ad_image
                        files=[]
                        try:
                            payload=json.loads(row['payload'])
                            embed=self.news_embed(row)
                            attach_ad_image(embed,payload,files)
                            sending=True
                            message=await channel.send(embed=embed,files=files,
                                view=self.review_view(row['cycle_key']) if row['event_key'].startswith(('review:','runoff-review:')) else None,
                                allowed_mentions=discord.AllowedMentions.none(),nonce=f'election-{row["id"]}')
                        finally:
                            for file in files:
                                file.close()
                    with transaction(db) as cursor:
                        cursor.execute("UPDATE election_news_outbox SET status=CASE WHEN status='superseded' THEN 'delivered_superseded' ELSE 'delivered' END,message_id=?,channel_id=?,error=NULL WHERE id=?",(message.id,channel.id,row['id']))
                    self.errors.pop(f'news:{row["id"]}',None)
                except Exception as error:
                    detail=str(error) if isinstance(error,ValueError) else type(error).__name__
                    uncertain=row['status'] in ('sending','uncertain') or sending
                    if isinstance(error,(discord.Forbidden,discord.NotFound)) and sending:
                        uncertain=False
                    with transaction(db) as cursor:
                        changed=cursor.execute("UPDATE election_news_outbox SET status=?,next_attempt_at=?,error=? WHERE id=? AND status IN ('pending','sending','uncertain')",('uncertain' if uncertain else 'pending',stamp+120,detail[:500],row['id'])).rowcount
                    if changed:
                        self.report(f'news:{row["id"]}',detail)

    async def cleanup_ads(self,guild):
        """만료되거나 선거운동이 끝난 등록 광고 채널만 삭제한다."""
        advertising=self.bot.get_cog('ElectionAdvertising')
        if advertising is not None:
            await advertising.cleanup()
            return
        stamp=int(time.time())
        rows=db.execute("SELECT a.* FROM election_voice_ads a WHERE a.status='active' AND a.next_run<=? AND (a.expires_at<=? OR EXISTS(SELECT 1 FROM elections e WHERE e.cycle_key=a.cycle_key AND e.campaign_end<=?))",(stamp,stamp,stamp)).fetchall()
        for row in rows:
            try:
                channel=guild.get_channel(row['channel_id']) if row['channel_id'] is not None else None
                if channel is None and row['channel_id'] is not None:
                    try:
                        channel=await guild.fetch_channel(row['channel_id'])
                    except discord.NotFound:
                        channel=None
                if channel is not None:
                    if not isinstance(channel,discord.VoiceChannel) or channel.guild.id!=guild.id:
                        raise ValueError('기록된 광고 채널 종류·서버가 달라 삭제하지 않았습니다.')
                    await channel.delete(reason='Nexus 선거 광고 만료·선거운동 종료')
                with transaction(db) as cursor:
                    cursor.execute("UPDATE election_voice_ads SET status='deleted',error=NULL WHERE id=?",(row['id'],))
            except Exception as error:
                detail=str(error) if isinstance(error,ValueError) else type(error).__name__
                with transaction(db) as cursor:
                    cursor.execute('UPDATE election_voice_ads SET next_run=?,error=? WHERE id=?',(stamp+120,detail[:500],row['id']))
                self.report(f'ad:{row["id"]}',detail)

    async def run_effects(self):
        """후속 개표·취임 처리기가 연결되면 보관된 사건을 한 번씩 전달한다."""
        handler=self.bot.get_cog('ElectionResults')
        if handler is None:
            return
        rows=db.execute("SELECT v.* FROM election_clock_events v WHERE v.status='done' AND v.effect_status='pending' AND EXISTS(SELECT 1 FROM elections e WHERE e.cycle_key=v.cycle_key AND e.revision=v.revision AND e.review_pending=0) ORDER BY v.due_at,v.sequence,v.id").fetchall()
        for row in rows:
            if await handler.handle_clock_event(dict(row)):
                with transaction(db) as cursor:
                    cursor.execute("UPDATE election_clock_events SET effect_status='done' WHERE id=?",(row['id'],))

    async def info(self,interaction,kind):
        """현재 선거 단계와 검토 상태를 보여주되 실시간 득표는 조회하지 않는다."""
        self.bot.get_cog('Economy').require_guild(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        cycle=ensure_elections(db,int(time.time()),self.config())
        account=db.execute('SELECT is_active FROM citizens WHERE user_id=?',(interaction.user.id,)).fetchone()
        if account and account[0]:
            from util.election_candidates import select_contest
            selected=select_contest(db,kind,interaction.user.id,int(time.time()),self.config(),purpose='active')
            cycle=selected['cycle_key']
        await self.info_cycle(interaction,kind,cycle)

    async def info_cycle(self,interaction,kind,cycle):
        """시민 계좌가 없는 소유자도 선택한 선거 월의 공개 상태를 확인한다."""
        if kind not in KINDS:
            raise ValueError('알 수 없는 선거 유형입니다.')
        account=db.execute('SELECT registered_department FROM citizens WHERE user_id=?',(interaction.user.id,)).fetchone()
        region=account[0] if account else 1
        if kind=='governor' and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='election_voter_roll'").fetchone():
            fixed=db.execute('SELECT r.department FROM election_voter_roll r JOIN elections e ON e.cycle_key=r.cycle_key AND e.revision=r.revision WHERE r.cycle_key=? AND r.voter_id=? LIMIT 1',(cycle,interaction.user.id)).fetchone()
            if fixed:
                region=fixed[0]
        row=db.execute('SELECT * FROM elections WHERE cycle_key=? AND election_type=? AND COALESCE(department,0)=?',(cycle,kind,region if kind=='governor' else 0)).fetchone()
        if row is None and interaction.user.id==interaction.guild.owner_id:
            row=db.execute('SELECT * FROM elections WHERE cycle_key=? AND election_type=? ORDER BY id LIMIT 1',(cycle,kind)).fetchone()
        if row is None:
            raise ValueError('해당 월·지역 선거가 없습니다.')
        embed=create_embed(f'🗳️ {row["name"]} 정보','모든 일정 계산은 한국 표준시 기준입니다.',discord.Color(0x3498DB))
        for name,value in [('현재 일정 단계',PHASE_NAMES.get(row['clock_phase'],'예정')),('일정 개정',str(row['revision'])),
            ('후보 등록',f'<t:{row["registration_start"]}:F>\n~ <t:{row["registration_end"]}:F>'),('투표 일정',f'<t:{row["vote_start"]}:F>\n~ <t:{row["vote_end"]}:F>'),
            ('개표 예정',f'<t:{row["result_at"]}:F>'),('관리자 검토',row['review_reason'] if row['review_pending'] else '대기 없음')]:
            embed.add_field(name=name,value=value,inline=False)
        pending=db.execute("SELECT count(*) FROM election_news_outbox WHERE cycle_key=? AND status IN ('pending','sending','uncertain')",(row['cycle_key'],)).fetchone()[0]
        embed.add_field(name='공지 전달',value=f'미전달 {pending}건 · 권한/설정 오류는 운영 로그 확인',inline=False)
        embed.set_footer(text='Nexus | 비밀투표 · 마감 개표 · 직책 역할 동기화')
        view=self.review_view(row['cycle_key']) if interaction.user.id==interaction.guild.owner_id else None
        if view is not None:
            count=db.execute('SELECT COUNT(*) FROM elections WHERE cycle_key=?',(cycle,)).fetchone()[0]
            embed.add_field(name='소유자 일정 조정 대상',value=f'해당 주기 {count}개 선거구 · 후보·납부·사퇴 기록과 원래 임기 종료일 보존',inline=False)
        await interaction.followup.send(embed=embed,view=view,ephemeral=True)
        advertising=self.bot.get_cog('ElectionAdvertising')
        if advertising is not None:
            await interaction.followup.send(embed=create_embed('📢 후보 홍보 관리',
                '공식 선거운동 중인 본인 후보 조만 사용할 수 있습니다.\n'
                '홍보 문구·이미지 설정, 시간당 선불 음성 광고, 후보 조당 1회 무료 국가 뉴스 소개를 관리합니다.'),
                view=advertising.view(row['cycle_key']),ephemeral=True)
        debate=self.bot.get_cog('ElectionDebate')
        if debate is not None:
            await interaction.followup.send(embed=debate.embed(row['cycle_key'],interaction.user.id),
                view=debate.view(row['cycle_key']),ephemeral=True)
        law=self.bot.get_cog('ElectionLaw')
        if law is not None:
            await interaction.followup.send(embed=create_embed('⚖️ 선거법·신고·이의제기',
                '신고 접수만으로 처벌하지 않습니다. 증거 확인·소유자 최종 승인 후 집행합니다.\n'
                '본인 사건과 이의를 확인할 수 있으며 담당자 외에는 다른 시민의 사건을 볼 수 없습니다.'),
                view=law.hub(row['id']),ephemeral=True)

    @tasks.loop(seconds=30)
    async def worker(self):
        """정상 연결 중에만 시각 복구 후 현재 권한·광고·공지·후속 효과를 처리한다."""
        if not self.bot.is_ready():
            return
        try:
            config=self.config()
            async with self.lock:
                seed_election_clock(db,int(time.time()),config)
                if config['enabled']:
                    self.advance(int(time.time()))
                    reconcile_candidates(db,int(time.time()))
                else:
                    record_clock_heartbeat(db,int(time.time()))
            guild=self.bot.get_guild(self.bot.target_guild.id)
            if guild is None:
                return
            try:
                await self.sync_permissions(guild,config)
                self.errors.pop('permissions',None)
            except Exception as error:
                self.report('permissions',str(error) if isinstance(error,ValueError) else type(error).__name__)
            if config['enabled']:
                await self.cleanup_ads(guild)
                await self.flush_news(guild,config)
                await self.run_effects()
        except Exception:
            LOGGER.exception('선거 일정 자동 처리 오류')


async def setup(bot):
    """후보 처리기 뒤에 일정 자동화·소유자 검토·외부 효과를 연결한다."""
    await bot.add_cog(ElectionRuntime(bot))
