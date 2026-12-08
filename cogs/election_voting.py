"""공개 투표함과 개인 확인 화면을 분리한 비밀투표 서비스를 제공한다."""

import asyncio
from datetime import datetime,timezone
import hashlib
import json
import logging
from pathlib import Path
import time

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.embed import create_embed
from util.election_schedule import load_elections,KINDS
from util.election_voting import (migrate_voting,prepare_voting,voting_context,voter_contest,create_session,proposal,finish_vote)
from util.election_vote_views import PublicVoteItem,BrowseVoteItem,DraftVoteItem
from util.moderation import transaction
from cogs.parties import safe

LOGGER=logging.getLogger(__name__)
ASSETS=Path(__file__).resolve().parents[1]/'asset'
PAGE_SIZE=4


class ElectionVoting(commands.Cog):
    """투표 선택을 운영 로그에 전달하지 않고 영구 화면과 비공개 원장만 연결한다."""

    def __init__(self,bot):
        """짧은 경제 DB 잠금과 패널 전송 잠금을 분리한다."""
        self.bot,self.lock=bot,bot.get_cog('Economy').lock
        self.panel_lock=asyncio.Lock()
        self.errors={}
        self.next_boundary=None

    async def cog_load(self):
        """보존형 마이그레이션 후 동적 영구 버튼을 등록한다."""
        migrate_voting(db)
        prepare_voting(db,int(time.time()))
        self.bot.add_dynamic_items(PublicVoteItem,BrowseVoteItem,DraftVoteItem)
        self.worker.start()
        self.boundary_worker.start()

    def cog_unload(self):
        """소유한 주기 작업과 동적 버튼 클래스만 해제한다."""
        self.worker.cancel()
        self.boundary_worker.cancel()
        self.bot.remove_dynamic_items(PublicVoteItem,BrowseVoteItem,DraftVoteItem)

    def config(self):
        """토큰 없이 공개 선거 정책만 읽는다."""
        return load_elections()

    def require(self,interaction):
        """지정 서버의 실제 사람 사용자만 투표 화면을 사용할 수 있게 한다."""
        self.bot.get_cog('Economy').require_guild(interaction)

    async def citizen(self,user):
        """최종 접수 전 실제 현재 시민 역할과 활성 계좌를 다시 확인한다."""
        return await self.bot.get_cog('Parties').citizen(user)

    async def private_error(self,interaction,error):
        """선택값·버튼 데이터·예외 원문을 일반 로그에 남기지 않고 본인에게 안내한다."""
        original=getattr(error,'original',error)
        if isinstance(original,(ValueError,discord.app_commands.CheckFailure)):
            text=str(original)
        elif isinstance(original,discord.HTTPException):
            text='투표 화면 또는 시민 상태를 확인하지 못했습니다. 연결·권한 상태를 확인한 뒤 다시 이용하세요.'
        else:
            text='비밀투표 처리 중 오류가 발생했습니다. 기존 투표를 임의로 변경하지 않았습니다. 다시 확인해주세요.'
            LOGGER.warning('비밀투표 처리 오류 종류: %s',type(original).__name__)
        interaction.extras['audit_result']='failed'
        if interaction.response.is_done():
            await interaction.followup.send(text,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
        else:
            await interaction.response.send_message(text,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def acknowledge(self,interaction):
        """공개 버튼에서 실행돼도 언제나 별도의 비공개 응답을 먼저 예약한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)

    def context(self,election,number,user):
        """시간·회차·고정 선거구와 자격을 공개 집계 없이 확인한다."""
        return voting_context(db.cursor(),election,number,user,int(time.time()),self.config())

    async def open_ballot(self,interaction,election,number):
        """공개 투표함 버튼에서 본인만 볼 수 있는 후보 목록을 연다."""
        await self.acknowledge(interaction)
        guild=self.bot.get_guild(self.bot.target_guild.id)
        channel=await self.bot.get_cog('ElectionRuntime').channel(guild,'ballot',self.config())
        if channel is None or channel.id!=interaction.channel_id:
            raise ValueError('현재 설정된 투표소에서 이용하세요.')
        await self.citizen(interaction.user.id)
        async with self.lock:
            prepare_voting(db,int(time.time()))
            session=create_session(db,election,number,interaction.user.id,int(time.time()),self.config())
        await self.show_browser(interaction,session,0)

    def session(self,ident,user):
        """비공개 세션의 소유자와 저장 개정을 확인한다."""
        row=db.execute('SELECT * FROM election_ballot_sessions WHERE id=? AND voter_id=?',(ident,user)).fetchone()
        if row is None:
            raise ValueError('본인의 최신 투표 화면에서 이용하세요.')
        election,ballot,roll=self.context(row['election_id'],row['round_no'],user)
        if row['revision']!=election['revision']:
            raise ValueError('일정이 변경되었습니다. 새 투표 화면을 여세요.')
        return row,election,ballot

    def options(self,election,number):
        """개표 값 없이 공개 후보 스냅샷만 순서대로 읽는다."""
        return db.execute('SELECT o.*,c.is_active FROM election_ballot_options o JOIN candidates c ON c.id=o.candidate_id WHERE o.election_id=? AND o.round_no=? ORDER BY o.position',(election,number)).fetchall()

    def candidate_embed(self,option,title=None,limit=400):
        """기호·고유 ID·정당·러닝메이트·공약을 개인 화면에 표시한다."""
        data=json.loads(option['public_data'])
        embed=create_embed(title or f'🗳️ 기호 {data["candidate_number"]} · 후보 ID {data["id"]}',safe(data['party_name'] or '무소속'),discord.Color(0x3498DB))
        embed.add_field(name='후보',value=f'<@{data["user_id"]}>'+ (f' · <@{data["running_mate_id"]}>' if data['running_mate_id'] else ''),inline=False)
        content=safe(data['pledges']) if data['pledges'] else '공약 미제출'
        embed.add_field(name='공동 공약',value=content[:limit]+('… 전문 버튼에서 확인' if len(content)>limit else ''),inline=False)
        return embed

    def attach_image(self,embed,candidate,files):
        """공개 설정의 HTTPS 이미지 또는 asset 내부 이미지 파일만 연결한다."""
        value=self.config().get('advertising',{}).get('campaign_images',{}).get(str(candidate))
        if not isinstance(value,str) or not value:
            return
        if value.startswith('https://'):
            embed.set_image(url=value)
            return
        path=(ASSETS.parent/value).resolve()
        if not path.is_relative_to(ASSETS.resolve()) or path.suffix.lower() not in ('.png','.jpg','.jpeg','.webp','.gif') or any(word in path.name.lower() for word in ('secret','.env','token')) or not path.is_file():
            return
        name=f'candidate-{candidate}{path.suffix.lower()}'
        files.append(discord.File(path,filename=name))
        embed.set_image(url=f'attachment://{name}')

    async def show_browser(self,interaction,session,page):
        """후보 최대 네 명을 한 화면에 보여주며 단독 후보는 찬반 버튼을 제공한다."""
        row,election,ballot=self.session(session,interaction.user.id)
        options=self.options(election['id'],row['round_no'])
        if not options:
            raise ValueError('등록된 후보가 없습니다.')
        pages=(len(options)+PAGE_SIZE-1)//PAGE_SIZE
        page=max(0,min(page,pages-1))
        view=discord.ui.View(timeout=None)
        embeds,files=[],[]
        for slot,option in enumerate(options[page*PAGE_SIZE:(page+1)*PAGE_SIZE]):
            data=json.loads(option['public_data'])
            embed=self.candidate_embed(option)
            embed.set_footer(text=f'{election["name"]} · {page+1}/{pages} · 선택 후 최종 확인 필요')
            self.attach_image(embed,option['candidate_id'],files)
            embeds.append(embed)
            if ballot['mode']=='approval':
                view.add_item(BrowseVoteItem(session,page,'yes','찬성 선택',discord.ButtonStyle.success,not option['is_active'],row=0))
                view.add_item(BrowseVoteItem(session,page,'no','반대 선택',discord.ButtonStyle.danger,not option['is_active'],row=0))
            else:
                view.add_item(BrowseVoteItem(session,page,f'pick{slot}',f'기호 {data["candidate_number"]} 선택',discord.ButtonStyle.primary,not option['is_active'],row=slot))
            view.add_item(BrowseVoteItem(session,page,f'full{slot}-0','공약 전문',row=slot if ballot['mode']!='approval' else 1))
        view.add_item(BrowseVoteItem(session,page,'prev','이전 후보',disabled=page==0,row=4))
        view.add_item(BrowseVoteItem(session,page,'next','다음 후보',disabled=page+1>=pages,row=4))
        try:
            await interaction.followup.send(embeds=embeds,view=view,files=files,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
        finally:
            for file in files:
                file.close()

    async def browse(self,interaction,session,page,action):
        """고정된 페이지 위치를 해석하고 표 대신 최종 확인 초안을 만든다."""
        await self.acknowledge(interaction)
        row,election,ballot=self.session(session,interaction.user.id)
        if action in ('prev','next','back'):
            return await self.show_browser(interaction,session,page+(-1 if action=='prev' else 1 if action=='next' else 0))
        options=self.options(election['id'],row['round_no'])
        slot=0 if action in ('yes','no') else int(action[4] if action.startswith('full') else action[4:])
        position=page*PAGE_SIZE+slot
        if not 0<=position<len(options):
            raise ValueError('후보 화면을 다시 여세요.')
        option=options[position]
        if action.startswith('full'):
            part=int(action.split('-',1)[1])
            data=json.loads(option['public_data'])
            text=safe(data['pledges']) if data['pledges'] else '공약 미제출'
            chunks=[text[index:index+3000] for index in range(0,len(text),3000)]
            part=max(0,min(part,len(chunks)-1))
            embed=create_embed(f'🗳️ 기호 {data["candidate_number"]} 공약 전문',chunks[part],discord.Color(0x3498DB))
            embed.set_footer(text=f'{part+1}/{len(chunks)} · 공개 후보 공약 · 비공개 열람 화면')
            view=discord.ui.View(timeout=None)
            view.add_item(BrowseVoteItem(session,page,f'full{slot}-{max(0,part-1)}','이전 내용',disabled=part==0))
            view.add_item(BrowseVoteItem(session,page,f'full{slot}-{part+1}','다음 내용',disabled=part+1>=len(chunks)))
            view.add_item(BrowseVoteItem(session,page,'back','후보 목록'))
            await interaction.followup.send(embed=embed,view=view,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
            return
        await self.citizen(interaction.user.id)
        async with self.lock:
            draft=proposal(db,election['id'],row['round_no'],interaction.user.id,option['candidate_id'],action!='no',f'private-vote:{interaction.id}',int(time.time()),self.config())
        await self.show_confirmation(interaction,draft)

    async def show_confirmation(self,interaction,ident):
        """선택한 후보·찬반은 본인에게만 보이며 아직 접수되지 않았음을 안내한다."""
        row=db.execute('SELECT * FROM election_ballot_drafts WHERE id=? AND voter_id=?',(ident,interaction.user.id)).fetchone()
        if row is None:
            raise ValueError('본인의 확인 화면이 아닙니다.')
        if row['status']!='pending':
            await interaction.followup.send('이미 처리되었거나 새 확인 화면으로 대체되었습니다. 기존 표는 바꾸지 않았습니다.',ephemeral=True)
            return
        option=db.execute('SELECT * FROM election_ballot_options WHERE election_id=? AND round_no=? AND candidate_id=?',(row['election_id'],row['round_no'],row['candidate_id'])).fetchone()
        embed=self.candidate_embed(option,'🗳️ 최종 투표 확인',600)
        ballot=db.execute('SELECT mode FROM election_voting_rounds WHERE election_id=? AND round_no=?',(row['election_id'],row['round_no'])).fetchone()
        embed.add_field(name='선택',value=('찬성' if row['support'] else '반대') if ballot['mode']=='approval' else '이 후보 조에 투표',inline=False)
        embed.add_field(name='확인 전에는 접수되지 않습니다',value='확인하면 이 선거의 기존 표를 대체합니다. 취소하면 기존 표를 그대로 유지합니다.',inline=False)
        view=discord.ui.View(timeout=None)
        view.add_item(DraftVoteItem(ident,True))
        view.add_item(DraftVoteItem(ident,False))
        await interaction.followup.send(embed=embed,view=view,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def finish(self,interaction,ident,confirm):
        """최종 접수를 원자적으로 처리하고 완료 응답에 후보 선택을 반복 노출하지 않는다."""
        await self.acknowledge(interaction)
        await self.citizen(interaction.user.id)
        async with self.lock:
            result=finish_vote(db,ident,interaction.user.id,confirm,int(time.time()),self.config())
        messages={'cast':'투표가 접수되었습니다. 마감 전에는 다시 투표하여 변경할 수 있습니다.',
            'already_cast':'이미 처리된 확인입니다. 추가 투표나 이전 선택으로의 변경은 하지 않았습니다.',
            'cancelled':'확인을 취소했습니다. 기존 표는 그대로 유지됩니다.'}
        await interaction.followup.send(messages[result],ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def command_vote(self,interaction,kind,candidate):
        """공식 명령의 후보 고유 ID도 바로 투표하지 않고 개인 확인 화면으로 연결한다."""
        await self.acknowledge(interaction)
        await self.citizen(interaction.user.id)
        async with self.lock:
            election=voter_contest(db,kind,interaction.user.id,int(time.time()),self.config())
            number=2 if election['status']=='runoff' else 1
            session=create_session(db,election['id'],number,interaction.user.id,int(time.time()),self.config())
            options=self.options(election['id'],number)
            option=next((r for r in options if r['candidate_id']==candidate),None)
            if option is None:
                raise ValueError('현재 선거구의 후보 고유 ID를 확인하세요.')
            ballot=db.execute('SELECT mode FROM election_voting_rounds WHERE election_id=? AND round_no=?',(election['id'],number)).fetchone()
            if ballot['mode']!='approval':
                draft=proposal(db,election['id'],number,interaction.user.id,candidate,True,f'private-vote:{interaction.id}',int(time.time()),self.config())
            else:
                draft=None
        interaction.extras['audit_result']='confirmation'
        if draft is None:
            await self.show_browser(interaction,session,0)
        else:
            await self.show_confirmation(interaction,draft)

    def public_panel(self,row,force_disabled=False):
        """국가 두 선거와 도지사 열 선거를 두 메시지의 독립 Embed로 배치한다."""
        config=self.config()
        now=int(time.time())
        condition="election_type='governor'" if row['group_key']=='governors' else "election_type!='governor'"
        elections=db.execute(f'SELECT * FROM elections WHERE cycle_key=? AND {condition} ORDER BY id',(row['cycle_key'],)).fetchall()
        embeds=[]
        view=discord.ui.View(timeout=None)
        timely=False
        for index,election in enumerate(elections):
            number=2 if election['status']=='runoff' else 1
            ballot=db.execute('SELECT * FROM election_voting_rounds WHERE election_id=? AND round_no=?',(election['id'],number)).fetchone()
            period=ballot is not None and ballot['starts_at']<=now<ballot['ends_at']
            timely=timely or period
            disabled=force_disabled or not config['enabled'] or not period or bool(election['review_pending']) or election['status'] in ('void','cancelled','finalized') or ballot['mode']=='empty'
            state='진행 중' if not disabled else ('관리자 검토 중' if election['review_pending'] else '접수 불가 / 종료')
            embed=create_embed(f'🗳️ {election["name"]}'+(' · 결선' if number==2 else ''),
                f'**{state}**\n버튼을 누르면 후보·정당·공약을 본인에게만 표시합니다.\n최종 확인 후에만 접수되며 마감 전 변경할 수 있습니다.',discord.Color(0x3498DB))
            if ballot:
                embed.add_field(name='투표 마감',value=f'<t:{ballot["ends_at"]}:F>',inline=False)
            embed.set_footer(text=f'Nexus | 비밀투표 · 투표함 #{row["id"]}')
            embeds.append(embed)
            label=(f'{election["department"]:02d} 지역 투표' if election['department'] else KINDS[election['election_type']])
            view.add_item(PublicVoteItem(election['id'],number,label,disabled,row=index//2 if row['group_key']=='governors' else index))
        return embeds,view,timely and config['enabled']

    async def send_panels(self,guild):
        """변경된 공개 패널만 전송·편집하고 응답 유실을 footer 이력으로 조정한다."""
        async with self.panel_lock:
            channel=await self.bot.get_cog('ElectionRuntime').channel(guild,'ballot',self.config())
            if channel is None:
                return
            now=int(time.time())
            rows=db.execute('SELECT * FROM election_ballot_panels WHERE next_run<=? ORDER BY id',(now,)).fetchall()
            for row in rows:
                sending=False
                try:
                    embeds,view,timely=self.public_panel(row)
                    fingerprint=hashlib.sha256(json.dumps({'embeds':[e.to_dict() for e in embeds],'components':view.to_components()},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                    if row['channel_id'] is not None and row['channel_id']!=channel.id:
                        with transaction(db) as cursor:
                            cursor.execute('INSERT INTO election_ballot_panel_history VALUES (?,?,?,?)',(row['id'],row['channel_id'],row['message_id'],now))
                            cursor.execute("UPDATE election_ballot_panels SET message_id=NULL,channel_id=?,state='pending',fingerprint=NULL,attempt_at=NULL WHERE id=?",(channel.id,row['id']))
                        row=db.execute('SELECT * FROM election_ballot_panels WHERE id=?',(row['id'],)).fetchone()
                    if row['message_id'] is not None and row['fingerprint']==fingerprint:
                        continue
                    message=None
                    if row['message_id'] is not None:
                        try:
                            message=channel.get_partial_message(row['message_id'])
                            await message.edit(embeds=embeds,view=view,allowed_mentions=discord.AllowedMentions.none())
                        except discord.NotFound:
                            message=None
                    elif row['state'] in ('sending','uncertain'):
                        marker=f'Nexus | 비밀투표 · 투표함 #{row["id"]}'
                        async for candidate in channel.history(limit=None,after=datetime.fromtimestamp(row['attempt_at']-30,timezone.utc),before=datetime.fromtimestamp(row['attempt_at']+120,timezone.utc),oldest_first=True):
                            if candidate.author.id==self.bot.user.id and any(getattr(e.footer,'text',None)==marker for e in candidate.embeds):
                                message=candidate
                                await message.edit(embeds=embeds,view=view,allowed_mentions=discord.AllowedMentions.none())
                                break
                        if message is None and now<row['attempt_at']+120:
                            raise ValueError('투표함 전송 결과 확인 대기')
                    if message is None and timely:
                        with transaction(db) as cursor:
                            cursor.execute("UPDATE election_ballot_panels SET state='sending',channel_id=?,attempt_at=? WHERE id=?",(channel.id,now,row['id']))
                        sending=True
                        message=await channel.send(embeds=embeds,view=view,allowed_mentions=discord.AllowedMentions.none(),nonce=f'ballot-{row["id"]}')
                    with transaction(db) as cursor:
                        cursor.execute("UPDATE election_ballot_panels SET state=?,channel_id=?,message_id=?,fingerprint=?,error=NULL WHERE id=?",('ready' if message else 'closed',channel.id,message.id if message else None,fingerprint,row['id']))
                        if message:
                            cursor.execute('UPDATE elections SET message_id=? WHERE cycle_key=? AND '+("election_type='governor'" if row['group_key']=='governors' else "election_type!='governor'"),(message.id,row['cycle_key']))
                except Exception as error:
                    uncertain=sending or row['state'] in ('sending','uncertain')
                    if sending and isinstance(error,(discord.Forbidden,discord.NotFound)):
                        uncertain=False
                    detail=type(error).__name__
                    with transaction(db) as cursor:
                        cursor.execute('UPDATE election_ballot_panels SET state=?,next_run=?,error=? WHERE id=?',('uncertain' if uncertain else row['state'],now+120,detail,row['id']))
                    if self.errors.get(row['id'])!=detail:
                        LOGGER.warning('공개 투표함 처리 보류 · 패널 %s · 오류 종류 %s',row['id'],detail)
                    self.errors[row['id']]=detail

    @tasks.loop(seconds=30)
    async def worker(self):
        """현재 투표 회차를 준비하고 공개 패널 상태만 동기화한다."""
        if not self.bot.is_ready():
            return
        try:
            async with self.lock:
                if self.config()['enabled']:
                    prepare_voting(db,int(time.time()))
                boundaries=db.execute('SELECT vote_start,vote_end,runoff_start,runoff_end FROM elections WHERE cycle_key IS NOT NULL AND status NOT IN (\'void\',\'cancelled\',\'finalized\')').fetchall()
                future=[value for row in boundaries for value in row if value is not None and value>int(time.time())]
                self.next_boundary=min(future) if future else None
            guild=self.bot.get_guild(self.bot.target_guild.id)
            if guild is not None:
                await self.send_panels(guild)
        except Exception as error:
            detail=type(error).__name__
            if self.errors.get('worker')!=detail:
                LOGGER.warning('공개 투표함 작업 오류 종류: %s',detail)
            self.errors['worker']=detail

    @tasks.loop(seconds=1)
    async def boundary_worker(self):
        """예약 경계에만 공개 화면을 갱신하고 매초 API나 DB 조회를 반복하지 않는다."""
        if self.next_boundary is not None and int(time.time())>=self.next_boundary and self.bot.is_ready():
            self.next_boundary=None
            await self.worker.coro(self)


async def setup(bot):
    """일정 처리기 뒤에 비밀투표·동적 영구 View를 등록한다."""
    await bot.add_cog(ElectionVoting(bot))
