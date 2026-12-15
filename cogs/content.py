"""가상 인벤토리·업적·지역 퀘스트의 개인 화면과 영구 지역 게시판."""

import json
import hashlib
import logging
import time
import discord
from discord import app_commands
from discord.ext import commands,tasks
from util.content import ContentService,TYPES,week_start
from util.content_events import install_sources
from util.quest_forum import ensure_forum_board
from util.embed import create_embed
from util.moderation import transaction
from util.quest_remote import REGIONS as REMOTE_REGIONS,quote as remote_quote

LOGGER=logging.getLogger(__name__)


async def explain(interaction,error):
    """이용 가능한 안내만 시민에게 표시하고 내부 오류는 운영 로그에 남긴다."""
    from util.audit_logs import mark_command_failure
    mark_command_failure(interaction,error)
    text=str(error) if isinstance(error,ValueError) else '처리하지 못했습니다. 잠시 후 다시 시도해주세요.'
    if not isinstance(error,ValueError):LOGGER.error('수집 콘텐츠 처리 실패',exc_info=(type(error),error,error.__traceback__))
    if interaction.response.is_done():await interaction.followup.send(text,ephemeral=True)
    else:await interaction.response.send_message(text,ephemeral=True)


class ContentButton(discord.ui.Button):
    """지역 게시판 또는 개인 페이지의 동작을 연결한다."""

    def __init__(self,panel,action,label,row=2,persistent=None):
        """정적 게시판은 고정 ID를, 개인 화면은 자동 ID를 사용한다."""
        super().__init__(label=label,style=discord.ButtonStyle.secondary,row=row,custom_id=persistent)
        self.panel,self.action=panel,action
        if hasattr(panel,'user'):
            self.custom_id=f'nexus:content:personal:{panel.user}:{panel.screen}:{action}'

    async def callback(self,interaction):
        """공통 소유권·시민 검사를 거쳐 화면 동작을 처리한다."""
        await self.panel.perform(interaction,self.action)


class ContentSelect(discord.ui.Select):
    """개인 인벤토리·업적·퀘스트의 분류와 항목을 선택한다."""

    def __init__(self,panel,kind,options,row=0):
        """페이지에 실제 존재하는 선택지만 받는다."""
        super().__init__(placeholder='분류 선택' if kind=='filter' else '상세 정보 선택',options=options,row=row)
        self.panel,self.kind=panel,kind
        self.custom_id=f'nexus:content:personal:{panel.user}:{panel.screen}:{kind}'

    async def callback(self,interaction):
        """선택 값을 소유자 화면에서만 처리한다."""
        await self.panel.perform(interaction,self.kind,self.values[0])


class SearchModal(discord.ui.Modal):
    """아이템 이름을 검색하는 개인 입력창."""

    query=discord.ui.TextInput(label='아이템 이름',max_length=80,required=False)

    def __init__(self,panel):
        """원래 개인 화면에 검색 조건을 연결한다."""
        super().__init__(title='인벤토리 검색');self.panel=panel

    async def on_submit(self,interaction):
        """검색어만 바꾸고 소유권은 변경하지 않는다."""
        await self.panel.perform(interaction,'search',str(self.query))


class PersonalContent(discord.ui.View):
    """다른 시민이 조작할 수 없는 수집·목표 조회 화면."""

    def __init__(self,cog,user,screen,region=None):
        """개인 화면 종류와 선택·검색 상태를 준비한다."""
        super().__init__(timeout=600);self.cog,self.user,self.screen,self.region=cog,user,screen,region
        self.page=0;self.filter=None;self.query='';self.selected=None;self.entries=[]

    async def interaction_check(self,interaction):
        """본인과 지정 서버 시민만 화면을 조작한다."""
        if interaction.user.id!=self.user:
            await interaction.response.send_message('본인의 화면에서 이용해주세요.',ephemeral=True);return False
        self.cog.require(interaction);return True

    def render(self):
        """공개하지 않는 개인 조회 결과와 실제 수행 가능한 버튼을 만든다."""
        self.clear_items();service=self.cog.service;db=service.db;now=int(time.time())
        if self.screen=='inventory':
            self.entries=service.inventory(self.user,self.filter,self.query)
            self.add_item(ContentSelect(self,'filter',[discord.SelectOption(label='모든 유형',value='all'),*[discord.SelectOption(label=name,value=key) for key,name in TYPES.items()]]))
            self.add_item(ContentButton(self,'search_modal','이름 검색'))
            lines=[f'**{item["name"]}** × {item["quantity"]} · {item["rarity"]}' for item in self.entries]
            title='내 인벤토리'
        elif self.screen=='achievements':
            self.entries=[]
            for definition in service.config['achievements']:
                row=db.execute('SELECT * FROM citizen_achievements WHERE user_id=? AND achievement_id=?',(self.user,definition['id'])).fetchone()
                self.entries.append(dict(definition,progress=row['progress'] if row else 0,unlocked_at=row['unlocked_at'] if row else None))
            done=sum(bool(item['unlocked_at']) for item in self.entries);lines=[]
            for item in self.entries:
                hidden=item.get('hidden') and not item['unlocked_at'];name='숨겨진 업적' if hidden else item['name']
                target=item['target'];status='해금 완료' if item['unlocked_at'] else ('목표 설정 대기' if target is None else f'{item["progress"]}/{target} · {item["progress"]*100//target}%')
                lines.append(f'{"✅" if item["unlocked_at"] else "◇"} **{name}** · {"미해금" if hidden else status}')
            title=f'내 업적 · {done}/{len(self.entries)} ({done*100//max(1,len(self.entries))}%)'
        else:
            if self.screen=='quests':
                rows=db.execute("SELECT * FROM regional_quests WHERE region=? AND week=? AND accept_until>? AND deadline>? AND json_extract(definition,'$.tutorial_user') IS NULL",(self.region,week_start(now),now,now)).fetchall()
                tutorial=self.cog.bot.get_cog('Tutorial')
                if tutorial:
                    candidates=tutorial.service.candidates(db.cursor(),self.user,now)
                    if candidates is not None:rows=candidates
                self.entries=[dict(json.loads(row['definition']),key=row['id'],deadline=row['deadline']) for row in rows]
            else:
                rows=db.execute('''SELECT r.*,q.definition,q.deadline FROM citizen_quests r JOIN regional_quests q ON q.id=r.quest_id WHERE user_id=? AND r.status='ACTIVE' ORDER BY accepted_at DESC LIMIT 100''',(self.user,)).fetchall()
                tutorial=self.cog.bot.get_cog('Tutorial')
                state=tutorial.service.get(self.user) if tutorial else None
                if state and state['active']:rows=[row for row in rows if row['id']==state['quest_run']]
                self.entries=[dict(json.loads(row['definition']),key=row['id'],deadline=row['deadline'],status=row['status'],progress=row['progress']) for row in rows]
            statuses={'ACTIVE':'진행 중','DONE':'완료','ABANDONED':'포기','EXPIRED':'기한 종료'}
            lines=[f'**{item["name"]}** · {statuses.get(item.get("status"),"수락 가능")} · {item.get("progress",0)}/{item["target"]}\n완료 기한 <t:{item["deadline"]}:R>' for item in self.entries]
            title='지역 퀘스트' if self.screen=='quests' else '내 퀘스트'
        pages=max(1,(len(lines)+9)//10);self.page=max(0,min(self.page,pages-1));start=self.page*10
        embed=create_embed(title,'\n\n'.join(lines[start:start+10]) or '표시할 항목이 없습니다.',discord.Color(0xA889D9))
        embed.set_footer(text=f'{self.page+1}/{pages}페이지 · 개인 조회')
        shown=self.entries[start:start+10]
        options=[]
        for index,item in enumerate(shown):
            hidden=self.screen=='achievements' and item.get('hidden') and not item.get('unlocked_at')
            options.append(discord.SelectOption(label='숨겨진 업적' if hidden else item['name'][:100],value=str(start+index)))
        if options:self.add_item(ContentSelect(self,'detail',options,row=1))
        if self.selected is not None and self.selected<len(self.entries):
            item=self.entries[self.selected]
            hidden=self.screen=='achievements' and item.get('hidden') and not item.get('unlocked_at')
            if hidden:detail='해금하면 자세한 내용을 확인할 수 있습니다.'
            else:
                detail=item.get('description','')
                if self.screen=='inventory':detail+=f'\n획득 <t:{item["acquired_at"]}:F>\n경로: {item["source"]}\n유형: {TYPES[item["type"]]} · 거래 {"가능" if item.get("tradable") else "불가"}'
                else:detail+='\n보상: '+reward_label(item.get('reward',{}),service)
                if self.screen=='achievements' and item.get('unlocked_at'):detail+=f'\n해금 <t:{item["unlocked_at"]}:F>'
            embed.add_field(name='상세 정보',value=detail[:1024] or '설명 없음',inline=False)
            if self.screen=='inventory' and isinstance(item.get('image'),str) and item['image'].startswith('https://'):embed.set_thumbnail(url=item['image'])
            if self.screen=='quests':self.add_item(ContentButton(self,'accept','퀘스트 수락',row=3))
            elif self.screen=='active' and item.get('status')=='ACTIVE':
                self.add_item(ContentButton(self,'complete','편지 전달' if item['kind']=='delivery' else '완료·보상 받기',row=3))
                self.add_item(ContentButton(self,'abandon','퀘스트 포기',row=3))
        for action,label in [('previous','이전'),('next','다음'),('refresh','새로고침')]:self.add_item(ContentButton(self,action,label,row=4))
        return embed

    async def perform(self,interaction,action,value=None):
        """버튼만으로 목표를 달성하지 않고 저장된 실제 진행도를 검사한다."""
        try:
            if not await self.interaction_check(interaction):return
            if action=='search_modal':await interaction.response.send_modal(SearchModal(self));return
            await interaction.response.defer()
            self.cog.service.process_events(self.user)
            completion_notice=None
            if action=='filter':self.filter=None if value=='all' else value;self.page=0;self.selected=None
            elif action=='search':self.query=value;self.page=0;self.selected=None
            elif action=='detail':self.selected=int(value)
            elif action=='previous':self.page=max(0,self.page-1);self.selected=None
            elif action=='next':self.page+=1;self.selected=None
            elif action in ('accept','complete','abandon'):
                if self.selected is None:raise ValueError('퀘스트를 먼저 선택해주세요.')
                item=self.entries[self.selected];stamp=int(time.time())
                if action=='accept':self.cog.service.accept(self.user,item['key'],stamp);self.screen='active'
                else:
                    result=self.cog.service.close_quest(self.user,item['key'],'abandon' if action=='abandon' else 'complete',stamp)
                    if action=='complete' and result=='DONE':
                        saved=self.cog.service.db.execute('SELECT reward FROM content_rewards WHERE request_key=? AND user_id=?',
                            ('quest:'+item['key'],self.user)).fetchone()
                        reward=json.loads(saved['reward']) if saved else {}
                        label=reward_label(reward,self.cog.service)
                        completion_notice=f'**{discord.utils.escape_markdown(item["name"])}** 의뢰를 완료했습니다.\n'
                        completion_notice+=f'완료 보상을 지급했습니다: **{label}**' if label!='별도 보상 없음' else '별도 지급 보상은 없습니다.'
                self.selected=None
            embed=self.render()
            if completion_notice:embed.add_field(name='✅ 퀘스트 완료',value=completion_notice[:1024],inline=False)
            await interaction.edit_original_response(embed=embed,view=self,allowed_mentions=discord.AllowedMentions.none())
        except Exception as error:await explain(interaction,error)


def reward_label(reward,service):
    """보상을 기술 용어 없이 시민이 알아볼 수 있는 이름으로 표시한다."""
    values=[]
    if reward.get('nex'):values.append(f'{reward["nex"]:,} Nex')
    for ident,count in reward.get('items',{}).items():values.append(f'{service.item(service.db.cursor(),ident)["name"]} × {count}')
    return ', '.join(values) or '별도 보상 없음'


class RegionalBoard(discord.ui.View):
    """지역별 기존 게시판과 재시작 후에도 연결되는 고정 진입 버튼."""

    def __init__(self,cog,region):
        """지역 번호를 안정된 버튼 ID에 넣는다."""
        super().__init__(timeout=None);self.cog,self.region=cog,region
        for action,label in [('quests','지역 퀘스트'),('active','내 퀘스트'),('inventory','인벤토리'),('achievements','업적')]:
            self.add_item(ContentButton(self,action,label,row=0,persistent=f'nexus:content:{region}:{action}'))

    async def perform(self,interaction,action):
        """공개 게시판에서는 내용 대신 개인 조회 화면만 연다."""
        await self.cog.open(interaction,action,self.region)

    async def on_error(self,interaction,error,item):
        """공개 게시판 오류를 개인 안내로 전달한다."""
        await explain(interaction,error)


class Content(commands.Cog):
    """개별 활동 이벤트와 주간 경계에서만 콘텐츠 상태를 갱신한다."""

    quests=app_commands.Group(name='퀘스트',description='지역 퀘스트 열람 기능입니다.',guild_only=True)

    def __init__(self,bot,db):
        """인벤토리 제공자와 지역별 영구 버튼을 준비한다."""
        self.bot,self.db=bot,db;self.service=ContentService(db);self.boards={region:RegionalBoard(self,region) for region in range(1,11)};self.posted={}

    async def cog_load(self):
        """기존 설정·자료를 보존한 채 정의와 활동 수집 어댑터를 연결한다."""
        self.service.sync_definitions();install_sources(self.db)
        for view in self.boards.values():self.bot.add_view(view)
        profile=self.bot.get_cog('Profiles')
        if profile:profile.service.provider.register_source('inventory',self.service.profile_items)

    @commands.Cog.listener()
    async def on_ready(self):
        """서비스 최초 준비 후 제한된 이벤트·주간 작업을 시작한다."""
        if not self.worker.is_running():self.worker.start()

    def cog_unload(self):
        """작업과 영구 View만 종료하며 보유품과 진행 상태는 남긴다."""
        self.worker.cancel()
        for view in self.boards.values():view.stop()
        profile=self.bot.get_cog('Profiles')
        if profile:profile.service.provider.extensions.pop('inventory',None)

    def require(self,interaction):
        """단일 서버의 실제 활성 시민을 요구한다."""
        if interaction.guild_id!=self.bot.target_guild.id or not isinstance(interaction.user,discord.Member) or interaction.user.bot:raise ValueError('지정 서버의 시민만 이용할 수 있습니다.')
        from util.economy import active_account
        active_account(self.db.cursor(),interaction.user.id)

    async def open(self,interaction,screen,region=None):
        """프로필 및 지역 게시판에서 인벤토리·업적·퀘스트를 개인 화면으로 연다."""
        try:
            self.require(interaction);await interaction.response.defer(ephemeral=True,thinking=True)
            tutorial=self.bot.get_cog('Tutorial')
            if tutorial and screen=='quests':tutorial.service.ensure_quest(interaction.user.id,int(time.time()))
            self.service.process_events(interaction.user.id)
            with transaction(self.db) as cursor:self.service.unlock(cursor,interaction.user.id,int(time.time()))
            panel=PersonalContent(self,interaction.user.id,screen,region)
            await interaction.edit_original_response(embed=panel.render(),view=panel,allowed_mentions=discord.AllowedMentions.none())
        except Exception as error:await explain(interaction,error)

    @quests.command(name='원격열람',description='지역 퀘스트를 열람권 또는 현지 무료열람으로 확인합니다.')
    @app_commands.rename(region='지역')
    @app_commands.choices(region=[app_commands.Choice(name=f'{index:02} {name}',value=index) for index,name in enumerate(REMOTE_REGIONS,1)])
    async def remote_view(self,interaction:discord.Interaction,region:app_commands.Choice[int]):
        """열 지역 중 선택한 곳의 비용·기간을 확인하고 조회 전용 결제로 연결한다."""
        try:
            from cogs.quest_remote_views import RemotePayment
            self.require(interaction);await interaction.response.defer(ephemeral=True,thinking=True)
            stamp=int(time.time());access=remote_quote(self.db.cursor(),interaction.user.id,region.value,stamp)
            if not self.db.execute('SELECT 1 FROM quest_weeks WHERE week=?',(access['week'],)).fetchone():raise ValueError('이번 주 퀘스트 목록을 준비 중입니다. 잠시 후 다시 이용해주세요.')
            count=self.db.execute("SELECT count(*) FROM regional_quests WHERE week=? AND region=? AND json_extract(definition,'$.tutorial_user') IS NULL",(access['week'],region.value)).fetchone()[0]
            reason={'local':'현재 체류 지역이므로 무료입니다. 이동 중에는 현지 무료열람을 이용할 수 없습니다.',
                'pass':'이번 주 열람권을 보유하고 있어 추가 비용이 없습니다.',
                'purchase':'결제하면 이 지역의 이번 주 퀘스트를 기간 내 추가 비용 없이 다시 볼 수 있습니다.'}[access['access']]
            embed=create_embed('🔭 퀘스트 원격열람 확인',reason,discord.Color(0x7F77D9))
            embed.add_field(name='대상 지역',value=REMOTE_REGIONS[region.value-1],inline=True)
            embed.add_field(name='열람 비용',value=f'{access["cost"]:,} Nex',inline=True)
            embed.add_field(name='열람 가능 기간',value=f'지금부터 <t:{access["expires_at"]}:F>까지\n다음 주 월요일 00:00 (KST) 갱신 전까지',inline=False)
            embed.add_field(name='이번 주 의뢰',value=f'{count}개',inline=True)
            embed.add_field(name='이용 안내',value='원격 화면은 조회 전용입니다. 수락·수행·완료·보상 수령은 원격 화면에서 제공하지 않습니다. 수락하려면 해당 지역을 직접 방문해주세요.',inline=False)
            view=RemotePayment(self,interaction.user.id,access,f'quest-remote:{interaction.id}')
            if access['access']=='local':view.confirm.label='무료로 열람'
            elif access['access']=='pass':view.confirm.label='열람권으로 열람'
            elif access['cost']==0:view.confirm.label='무료 열람권 받기'
            await interaction.edit_original_response(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
        except Exception as error:await explain(interaction,error)

    @tasks.loop(seconds=30)
    async def worker(self):
        """활동 대기열·현재 주차·기한 종료·개인 해금 알림을 제한된 양만 처리한다."""
        try:
            now=int(time.time());guild=self.bot.get_guild(self.bot.target_guild.id)
            if guild is None:return
            regions=set()
            for region,role_id in self.bot.department_role_ids.items():
                role=guild.get_role(role_id);raw=self.bot.public_config.get(f'TERMINAL_CHANNEL_{region}_ID')
                terminal=guild.get_channel(int(raw)) if str(raw or '').isdigit() else None
                if role and not role.managed and guild.me and role<guild.me.top_role and isinstance(terminal,discord.TextChannel):regions.add(region)
            self.service.generate_week(regions,{role.id for role in guild.roles},now);self.service.process_events()
            exclusion=''
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='tutorial_progress'").fetchone():
                exclusion=' AND NOT EXISTS(SELECT 1 FROM tutorial_progress t WHERE t.user_id=r.user_id AND t.active=1 AND t.quest_run=r.id)'
            for run in self.db.execute("SELECT r.id,r.user_id FROM citizen_quests r JOIN regional_quests q ON q.id=r.quest_id WHERE status='ACTIVE' AND deadline<=?"+exclusion+' LIMIT 50',(now,)).fetchall():
                self.service.close_quest(run['user_id'],run['id'],'expire',now)
            for region,view in self.boards.items():
                raw=self.bot.public_config.get(f'QUEST_CHANNEL_{region}_ID')
                if not str(raw or '').isdigit():continue
                channel=guild.get_channel(int(raw))
                if not isinstance(channel,discord.ForumChannel) or self.posted.get(region)==(week_start(now),channel.id):continue
                quests=self.db.execute("SELECT definition,deadline FROM regional_quests WHERE region=? AND week=? AND accept_until>? AND deadline>? AND json_extract(definition,'$.tutorial_user') IS NULL",(region,week_start(now),now,now)).fetchall()
                lines=[]
                for quest in quests[:10]:
                    definition=json.loads(quest['definition'])
                    lines.append(f'**{definition["name"]}** · {definition.get("client","지역 의뢰")}\n{definition["description"][:150]}\n완료 기한 <t:{quest["deadline"]}:R>')
                body='\n\n'.join(lines) or '이번 주 등록된 의뢰가 없습니다.'
                embed=create_embed('📜 지역 퀘스트',f'이번 주 의뢰 {len(quests)}개\n매주 월요일 00시 갱신 · 수락한 의뢰는 각 완료 기한까지 유지됩니다.\n\n{body[:3200]}\n\n아래 버튼에서 전체 목록과 개인 진행 상황을 확인하세요.')
                await ensure_forum_board(self.bot,self.db,channel,region,embed,view);self.posted[region]=(week_start(now),channel.id)
            for notice in self.db.execute('SELECT * FROM content_notices WHERE delivered=0 ORDER BY created_at LIMIT 5').fetchall():
                member=guild.get_member(notice['user_id'])
                if not member:continue
                try:await member.send(embed=create_embed(notice['title'],notice['body']),nonce=int(hashlib.sha256(notice['id'].encode()).hexdigest()[:15],16),allowed_mentions=discord.AllowedMentions.none())
                except discord.Forbidden:pass
                with self.db:self.db.execute('UPDATE content_notices SET delivered=1 WHERE id=?',(notice['id'],))
        except Exception:LOGGER.exception('수집 콘텐츠 갱신 오류')


async def setup(bot):
    """운영 실행부에서만 기존 DB 연결을 전달받아 콘텐츠를 준비한다."""
    from util.db_setup import db
    await bot.add_cog(Content(bot,db))
