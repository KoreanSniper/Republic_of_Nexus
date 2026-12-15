"""시민 대시보드와 독립된 PNG 프로필 조회·꾸미기 화면을 제공한다."""

import asyncio
from copy import deepcopy
from io import BytesIO
import logging
import re

import discord
from discord import app_commands
from discord.ext import commands

from util.db_setup import db
from util.embed import create_embed
from util.profiles.configuration import ProfileError,FIELDS
from util.profiles.service import ProfileService

LOGGER=logging.getLogger(__name__)
SECTIONS={
    'visibility':'공개 항목','bio':'자기소개','title':'대표 칭호','collectibles':'대표 수집품',
    'order':'수집품 순서','background':'배경','border':'테두리','theme':'테마','colors':'직접 색상 지정','preview':'미리보기',
}


class ProfileButton(discord.ui.Button):
    """개인 편집 화면의 동작을 하나의 처리 경로로 전달한다."""

    def __init__(self,panel,action,label,row=3,style=discord.ButtonStyle.secondary,disabled=False):
        """동작 식별자와 사용자에게 보일 버튼을 연결한다."""
        super().__init__(label=label,row=row,style=style,disabled=disabled)
        self.panel,self.action=panel,action

    async def callback(self,interaction):
        """저장·이동·취소 동작을 소유자 편집 화면에 맡긴다."""
        await self.panel.perform(interaction,self.action)


class ProfileSelect(discord.ui.Select):
    """프로필 분류·공개 항목·소유 상품의 선택 결과를 전달한다."""

    def __init__(self,panel,kind,options,maximum=1,minimum=1,row=1,disabled=False):
        """한 화면에 최대 25개 항목만 표시한다."""
        super().__init__(placeholder='꾸밀 분야 선택' if kind=='section' else '항목 선택',
            options=options,min_values=minimum,max_values=maximum,row=row,disabled=disabled)
        self.panel,self.kind=panel,kind

    async def callback(self,interaction):
        """선택 내용을 즉시 저장하지 않고 미리보기 초안에 반영한다."""
        await self.panel.perform(interaction,self.kind,list(self.values))


class ProfileModal(discord.ui.Modal):
    """자기소개 또는 네 가지 색상을 편집하는 개인 입력창."""

    def __init__(self,panel,kind):
        """초안의 현재 값을 입력창에 표시한다."""
        super().__init__(title='자기소개 작성' if kind=='bio' else '프로필 색상 지정',timeout=600)
        self.panel,self.kind=panel,kind;self.inputs={}
        if kind=='bio':
            field=discord.ui.TextInput(label='자기소개',style=discord.TextStyle.paragraph,required=False,
                max_length=panel.cog.service.config['bio_limit'],default=panel.draft['bio'])
            self.inputs['bio']=field;self.add_item(field)
        else:
            for key,label in [('background','배경'),('accent','강조'),('text','글자'),('card','정보 카드')]:
                field=discord.ui.TextInput(label=label+' 색상 · 비우면 테마 색상',required=False,max_length=7,
                    placeholder='#D4AF37',default=panel.draft.get(key+'_color') or '')
                self.inputs[key]=field;self.add_item(field)

    async def interaction_check(self,interaction):
        """입력창을 연 당사자만 제출할 수 있도록 제한한다."""
        return await self.panel.interaction_check(interaction)

    async def on_submit(self,interaction):
        """제출 값을 검토해 초안 미리보기를 갱신한다."""
        values={key:str(item).strip() for key,item in self.inputs.items()}
        await self.panel.perform(interaction,'modal_'+self.kind,values)

    async def on_error(self,interaction,error):
        """내부 오류 대신 이해 가능한 비공개 안내를 보낸다."""
        await self.panel.cog.error(interaction,error)


class ProfileEditor(discord.ui.View):
    """저장 전 초안·취소·충돌 방지를 갖춘 소유자 전용 꾸미기 화면."""

    def __init__(self,cog,user,prefs):
        """원래 저장 판본과 별도의 초안을 보관한다."""
        super().__init__(timeout=600)
        self.cog,self.user=cog,user;self.draft=deepcopy(prefs);self.revision=prefs['revision']
        self.section='preview';self.page=0;self.selected=None;self.closed=False;self.guard=asyncio.Lock();self.message=None

    async def interaction_check(self,interaction):
        """다른 사람·다른 서버·만료된 편집 화면의 동작을 차단한다."""
        if interaction.user.id!=self.user or interaction.guild_id!=self.cog.bot.target_guild.id:
            await interaction.response.send_message('본인의 프로필 설정에서 변경해주세요.',ephemeral=True);return False
        if self.closed:
            await interaction.response.send_message('종료된 화면입니다. 프로필 설정을 다시 열어주세요.',ephemeral=True);return False
        return True

    def options(self,items,selected):
        """목록의 이름과 선택 여부만 Discord 선택지로 만든다."""
        return [discord.SelectOption(label=item['name'][:100],value=item['id'],default=item['id'] in selected) for item in items]

    def build(self,member):
        """현재 분류에 맞는 버튼과 선택 목록만 배치한다."""
        self.clear_items();service=self.cog.service
        self.add_item(ProfileSelect(self,'section',[discord.SelectOption(label=label,value=key,default=key==self.section) for key,label in SECTIONS.items()],row=0))
        items,owned,interests=service.provider.inventory(member);self.display_items=items
        self.page_ids=[];self.pages=1
        if self.section=='visibility':
            self.add_item(ProfileSelect(self,'visibility',[discord.SelectOption(label=label,value=key,default=key in self.draft['visible_fields']) for key,label in FIELDS.items()],maximum=len(FIELDS),minimum=0))
        elif self.section in ('title','collectibles','background','border','theme'):
            listing=([item for item in items if item.get('title_eligible',True)] if self.section=='title' else items) if self.section in ('title','collectibles') else service.registry.choices(self.section,owned)
            self.pages=max(1,(len(listing)+24)//25);self.page=max(0,min(self.page,self.pages-1))
            shown=listing[self.page*25:(self.page+1)*25];self.page_ids=[item['id'] for item in shown]
            selected=([self.draft['featured_title_id']] if self.section=='title' else self.draft['featured_collectible_ids']) if self.section in ('title','collectibles') else [self.draft[self.section+'_id']]
            if shown:self.add_item(ProfileSelect(self,'pick',self.options(shown,selected),maximum=min(5,len(shown)) if self.section=='collectibles' else 1,minimum=0 if self.section in ('title','collectibles') else 1))
            if self.pages>1:
                self.add_item(ProfileButton(self,'previous','이전',row=2,disabled=self.page==0))
                self.add_item(ProfileButton(self,'next','다음',row=2,disabled=self.page==self.pages-1))
            if self.section in ('title','collectibles'):self.add_item(ProfileButton(self,'clear','선택 비우기',row=2))
        elif self.section=='order':
            by_id={item['id']:item for item in items}
            chosen=[by_id[ident] for ident in self.draft['featured_collectible_ids'] if ident in by_id]
            if chosen:
                self.add_item(ProfileSelect(self,'order_pick',self.options(chosen,[self.selected])))
                for action,label in [('up','앞으로'),('down','뒤로'),('remove','전시 해제')]:
                    self.add_item(ProfileButton(self,action,label,row=2,disabled=self.selected not in {item['id'] for item in chosen}))
        elif self.section in ('bio','colors'):
            self.add_item(ProfileButton(self,'edit_'+self.section,'자기소개 작성' if self.section=='bio' else '색상 입력',row=1))
        self.add_item(ProfileButton(self,'save','저장',style=discord.ButtonStyle.success))
        self.add_item(ProfileButton(self,'cancel','취소'))
        self.add_item(ProfileButton(self,'reset','초기화',style=discord.ButtonStyle.danger))
        if self.cog.bot.get_cog('Content'):
            self.add_item(ProfileButton(self,'content_inventory','인벤토리',row=4))
            self.add_item(ProfileButton(self,'content_achievements','업적',row=4))
        if self.section=='reset_confirm':
            self.add_item(ProfileButton(self,'reset_confirm','정말 초기화',row=4,style=discord.ButtonStyle.danger))

    async def refresh(self,interaction,member,notice=None):
        """초안의 공개 설정대로 만든 PNG를 편집 메시지에만 첨부한다."""
        image=await self.cog.service.image(member,self.draft,mode='preview')
        self.build(member)
        description=notice or '변경 내용은 저장 버튼을 눌러야 적용됩니다. 취소하면 기존 설정을 유지합니다.'
        if self.section=='reset_confirm':description='프로필 꾸미기와 공개 항목만 초기화합니다. 재산·출석·역할은 유지됩니다. 정말 초기화 버튼으로 확정해주세요.'
        elif self.section=='visibility':description+='\n선택된 항목만 프로필에 표시됩니다. 재산·급여도 직접 선택해야 공개됩니다.'
        elif self.section in ('title','collectibles'):description+='\n실제로 보유한 칭호·수집품만 전시할 수 있습니다. 대표 수집품은 최대 5개입니다.'
        elif self.section in ('background','border','theme'):description+='\n현재 사용할 수 있는 디자인만 표시됩니다.'
        if self.pages>1:description+=f'\n목록 {self.page+1}/{self.pages}페이지'
        embed=create_embed('프로필 꾸미기 · '+SECTIONS.get(self.section,'초기화 확인'),description,discord.Color(0xD4AF37))
        embed.set_image(url='attachment://profile-preview.png')
        self.message=await interaction.edit_original_response(embed=embed,attachments=[discord.File(BytesIO(image),filename='profile-preview.png')],view=self,
            allowed_mentions=discord.AllowedMentions.none())

    async def perform(self,interaction,action,values=None):
        """편집을 순서대로 처리하며 저장할 때만 설정 저장소를 변경한다."""
        try:
            if not await self.interaction_check(interaction):return
            if action.startswith('content_'):
                content=self.cog.bot.get_cog('Content')
                if content:await content.open(interaction,action.removeprefix('content_'));return
            if action.startswith('edit_'):
                if self.guard.locked():raise ProfileError('변경 내용을 반영하는 중입니다. 잠시 후 다시 시도해주세요.')
                await interaction.response.send_modal(ProfileModal(self,action[5:]));return
            await interaction.response.defer()
            async with self.guard:
                if self.closed:raise ProfileError('종료된 화면입니다. 프로필 설정을 다시 열어주세요.')
                async with self.cog.service.lock(self.user):
                    member=await self.cog.member(interaction,self.user);notice=None
                    self.cog.service.refresh_assets()
                    if action=='section':self.section=values[0];self.page=0
                    elif action=='visibility':self.draft['visible_fields']=values
                    elif action=='pick':
                        if any(ident not in self.page_ids for ident in values):raise ProfileError('목록을 다시 선택해주세요.')
                        if self.section=='title':self.draft['featured_title_id']=values[0] if values else None
                        elif self.section=='collectibles':
                            selected=[ident for ident in self.draft['featured_collectible_ids'] if ident not in self.page_ids]+values
                            if len(selected)>5:raise ProfileError('대표 수집품은 최대 5개입니다. 다른 페이지의 선택을 먼저 해제해주세요.')
                            self.draft['featured_collectible_ids']=selected
                        else:
                            _,owned,_=self.cog.service.provider.inventory(member)
                            self.cog.service.registry.resolve(values[0],self.section,owned)
                            self.draft[self.section+'_id']=values[0]
                    elif action=='clear':
                        if self.section=='title':self.draft['featured_title_id']=None
                        elif self.section=='collectibles':self.draft['featured_collectible_ids']=[]
                    elif action=='order_pick':self.selected=values[0]
                    elif action in ('up','down','remove'):
                        selected=self.draft['featured_collectible_ids']
                        if self.selected not in selected:raise ProfileError('수집품을 먼저 선택해주세요.')
                        index=selected.index(self.selected)
                        if action=='remove':selected.remove(self.selected);self.selected=None
                        else:
                            dest=max(0,min(len(selected)-1,index+(-1 if action=='up' else 1)))
                            selected[index],selected[dest]=selected[dest],selected[index]
                    elif action in ('previous','next'):self.page+=-1 if action=='previous' else 1
                    elif action=='modal_bio':self.draft['bio']=self.cog.service.validate_bio(values['bio'])
                    elif action=='modal_colors':
                        if any(value and not re.fullmatch(r'#[0-9a-fA-F]{6}',value) for value in values.values()):
                            raise ProfileError('색상은 #RRGGBB 형식으로 입력해주세요. 예: #D4AF37')
                        for key,value in values.items():self.draft[key+'_color']=value.upper() or None
                    elif action=='save':
                        self.draft=self.cog.service.save(member,self.draft,self.revision);self.revision=self.draft['revision'];notice='프로필 설정을 저장했습니다.'
                    elif action=='reset':self.section='reset_confirm'
                    elif action=='reset_confirm':
                        if self.section!='reset_confirm':raise ProfileError('초기화 확인 화면에서 다시 시도해주세요.')
                        self.draft=self.cog.service.reset(member,self.revision);self.revision=self.draft['revision'];self.section='preview';notice='프로필 설정을 초기화했습니다.'
                    elif action=='cancel':
                        self.closed=True;self.stop()
                        await interaction.edit_original_response(content='프로필 편집을 취소했습니다. 저장 전 변경 내용은 적용하지 않았습니다.',embed=None,attachments=[],view=None);return
                    await self.refresh(interaction,member,notice)
        except Exception as error:await self.cog.error(interaction,error)

    async def on_error(self,interaction,error,item):
        """컴포넌트 오류를 일반 사용자용 문장으로 안내한다."""
        await self.cog.error(interaction,error)

    async def on_timeout(self):
        """시간이 지난 편집 화면은 비활성화하고 초안을 폐기한다."""
        self.closed=True
        for item in self.children:item.disabled=True
        if self.message:
            try:await self.message.edit(view=self)
            except discord.HTTPException:pass


class ProfileReset(discord.ui.View):
    """명령어 초기화를 별도의 확인 버튼으로 확정한다."""

    def __init__(self,cog,user,revision):
        """현재 설정 판본을 묶어 중복 초기화를 방지한다."""
        super().__init__(timeout=120);self.cog,self.user,self.revision=cog,user,revision;self.guard=asyncio.Lock();self.done=False

    async def interaction_check(self,interaction):
        """본인만 초기화 확인을 사용할 수 있다."""
        if interaction.user.id!=self.user:
            await interaction.response.send_message('본인의 프로필에서 사용해주세요.',ephemeral=True);return False
        return True

    @discord.ui.button(label='초기화 확인',style=discord.ButtonStyle.danger)
    async def confirm(self,interaction:discord.Interaction,button:discord.ui.Button):
        """초기화 확정 이후 프로필 설정만 기본값으로 저장한다."""
        try:
            await interaction.response.defer()
            async with self.guard:
                if self.done:raise ProfileError('이미 처리한 요청입니다.')
                async with self.cog.service.lock(self.user):
                    member=await self.cog.member(interaction,self.user)
                    self.cog.service.refresh_assets();self.cog.service.reset(member,self.revision);self.done=True;self.stop()
                    await interaction.edit_original_response(content='프로필 설정을 초기화했습니다.',embed=None,view=None)
        except Exception as error:await self.cog.error(interaction,error)

    @discord.ui.button(label='취소',style=discord.ButtonStyle.secondary)
    async def cancel(self,interaction:discord.Interaction,button:discord.ui.Button):
        """설정 변경 없이 초기화 확인을 닫는다."""
        async with self.guard:
            self.done=True;self.stop()
            await interaction.response.edit_message(content='초기화를 취소했습니다.',embed=None,view=None)

    async def on_error(self,interaction,error,item):
        """초기화 컴포넌트 오류를 비공개로 전달한다."""
        await self.cog.error(interaction,error)


class Profiles(commands.Cog):
    """독립 명령과 사용자 우클릭 메뉴에서 이미지 프로필을 연결한다."""

    profiles=app_commands.Group(name='프로필',description='시민 프로필을 보고 꾸밉니다.',guild_only=True)

    def __init__(self,bot):
        """기존 데이터와 설정 전용 프로필 서비스를 연결한다."""
        self.bot=bot;self.service=ProfileService(db,bot.public_config)
        self.context_menu=app_commands.ContextMenu(name='프로필 보기',callback=self.context_profile)

    async def cog_unload(self):
        """HTTP 자원과 보관 이미지를 정리한다."""
        await self.service.close()

    async def member(self,interaction,user):
        """지정 서버의 실제 회원과 활성 시민 자격을 최신 정보로 확인한다."""
        if interaction.guild_id!=self.bot.target_guild.id or interaction.guild is None:
            raise ProfileError('지정 서버에서만 사용할 수 있습니다.')
        try:member=await interaction.guild.fetch_member(user)
        except discord.NotFound:raise ProfileError('현재 서버에 있는 시민의 프로필만 볼 수 있습니다.') from None
        if member.bot:raise ProfileError('봇 계정은 시민 프로필을 사용하지 않습니다.')
        row=db.execute('SELECT is_active FROM citizens WHERE user_id=?',(user,)).fetchone()
        if not row or not row['is_active']:raise ProfileError('시민권을 가진 사용자만 프로필을 사용할 수 있습니다.')
        return member

    async def error(self,interaction,error):
        """기술적인 상세는 운영 로그에만 남기고 시민에게는 짧게 안내한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        if isinstance(error,ProfileError):message=str(error)
        else:
            LOGGER.error('프로필 처리 오류',exc_info=(type(error),error,error.__traceback__))
            message='프로필 이미지를 불러오지 못했습니다. 잠시 후 다시 시도해주세요.'
        if interaction.response.is_done():await interaction.followup.send(message,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
        else:await interaction.response.send_message(message,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def show(self,interaction,user):
        """대상 소유자가 공개한 자료만 PNG 첨부로 제공하며 관리자 예외를 두지 않는다."""
        try:
            await interaction.response.defer(ephemeral=True,thinking=True)
            async with self.service.lock(user):
                member=await self.member(interaction,user)
                self.service.refresh_assets();prefs=self.service.preferences(user)
                image=await self.service.image(member,prefs)
                await interaction.edit_original_response(attachments=[discord.File(BytesIO(image),filename='citizen-profile.png')],allowed_mentions=discord.AllowedMentions.none())
        except Exception as error:await self.error(interaction,error)

    async def context_profile(self,interaction:discord.Interaction,member:discord.Member):
        """사용자 우클릭 앱 메뉴에서 선택 시민의 PNG 프로필을 연다."""
        await self.show(interaction,member.id)

    @profiles.command(name='보기',description='자신이나 다른 시민의 이미지 프로필을 봅니다.')
    @app_commands.rename(user='사용자')
    @app_commands.describe(user='생략하면 본인 프로필을 표시합니다.')
    async def view_profile(self,interaction:discord.Interaction,user:discord.Member|None=None):
        """명세의 선택 사용자 인자로 프로필 조회를 연결한다."""
        await self.show(interaction,(user or interaction.user).id)

    @profiles.command(name='설정',description='본인의 프로필 공개 항목과 디자인을 변경합니다.')
    async def settings(self,interaction:discord.Interaction):
        """현재 PNG 미리보기와 저장 전 초안을 가진 개인 편집 화면을 연다."""
        try:
            await interaction.response.defer(ephemeral=True,thinking=True)
            async with self.service.lock(interaction.user.id):
                member=await self.member(interaction,interaction.user.id)
                self.service.refresh_assets();prefs=self.service.preferences(member.id)
                panel=ProfileEditor(self,member.id,prefs);await panel.refresh(interaction,member)
        except Exception as error:await self.error(interaction,error)

    @profiles.command(name='초기화',description='확인 후 본인의 프로필 꾸미기와 공개 항목을 초기화합니다.')
    async def reset(self,interaction:discord.Interaction):
        """기존 시민 자료가 유지됨을 안내하고 초기화 확인 버튼을 제공한다."""
        try:
            await interaction.response.defer(ephemeral=True,thinking=True)
            async with self.service.lock(interaction.user.id):
                member=await self.member(interaction,interaction.user.id)
                prefs=self.service.preferences(member.id)
                await interaction.edit_original_response(embed=create_embed('프로필 초기화','프로필 꾸미기와 공개 항목만 기본값으로 바꿉니다. 재산·출석·역할은 유지됩니다.'),
                    view=ProfileReset(self,member.id,prefs['revision']),allowed_mentions=discord.AllowedMentions.none())
        except Exception as error:await self.error(interaction,error)


async def setup(bot):
    """공식 명령 동기화 전에 프로필 Cog를 준비한다."""
    await bot.add_cog(Profiles(bot))
