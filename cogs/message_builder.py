"""관리자 슬래시 제작 명령이 공유하는 개인 편집기와 영구 컴포넌트."""

import asyncio
from copy import deepcopy
import json
import logging
import time
import uuid
import re
import discord
from discord import app_commands
from discord.ext import commands,tasks

from util.message_builder import BuilderStore,BUTTON_ACTIONS,STYLES,validate,make_embed,text_values
from util.moderation import transaction,find_violations
from util.embed import create_embed
from util.tickets import ticket_staff
from util.command_guide import require_admin,is_staff

LOGGER=logging.getLogger(__name__)
SCREENS={'embed':'Embed','fields':'추가 필드','buttons':'버튼','menu':'Select Menu','text':'일반 본문','responses':'응답 결과'}


async def explain(interaction,error):
    """실패 원인을 개인에게만 안내하고 내부 예외는 로그에 보관한다."""
    from util.audit_logs import mark_command_failure
    mark_command_failure(interaction,error)
    if not isinstance(error,ValueError):LOGGER.error('메시지 제작 오류',exc_info=(type(error),error,error.__traceback__))
    text=str(error) if isinstance(error,ValueError) else '메시지를 처리하지 못했습니다. 잠시 후 다시 시도해주세요.'
    if interaction.response.is_done():await interaction.followup.send(text,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
    else:await interaction.response.send_message(text,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())


class EditorButton(discord.ui.Button):
    """제작기에서 사용할 수 있는 미리 정한 편집 동작만 실행한다."""

    def __init__(self,panel,action,label,row=2,style=discord.ButtonStyle.secondary):
        """편집 동작을 이름과 버튼에 묶는다."""
        super().__init__(label=label,row=row,style=style);self.panel,self.action=panel,action

    async def callback(self,interaction):
        """소유자 확인을 거쳐 동일 제작 세션에서 처리한다."""
        await self.panel.perform(interaction,self.action)


class EditorSelect(discord.ui.Select):
    """섹션·필드·버튼·선택지·미리 정의된 기능을 고른다."""

    def __init__(self,panel,action,options,row=0):
        """서버에서 구성한 최대 25개 선택지만 전달한다."""
        super().__init__(placeholder='제작 항목 선택',options=options,row=row);self.panel,self.action=panel,action

    async def callback(self,interaction):
        """선택값을 코드나 명령어로 해석하지 않는다."""
        await self.panel.perform(interaction,self.action,self.values[0])


class BuilderModal(discord.ui.Modal):
    """다섯 입력 제한에 맞춰 기본 내용·이미지·필드·컴포넌트 입력을 나눈다."""

    def __init__(self,panel,kind):
        """현재 편집 내용을 기본값으로 표시한다."""
        super().__init__(title='메시지 제작 · '+kind,timeout=600);self.panel,self.kind=panel,kind;self.inputs={}
        self.revision,self.screen,self.index,self.adding=panel.row['revision'],panel.screen,panel.index,panel.adding
        value=panel.value;source=value.get('embed') or dict(title='',description='',color=0x7F77D9)
        selected=panel.current() or {}
        if kind=='기본 정보':fields=[('title','제목',source.get('title',''),256),('description','본문',source.get('description',''),4000),('color','강조 색상 (#RRGGBB)',f'#{source.get("color",0x7F77D9):06X}',7)]
        elif kind=='작성자·푸터':fields=[('author','작성자 별칭',source.get('author',''),180),('author_icon','작성자 아이콘 HTTPS 주소',source.get('author_icon',''),1000),('footer','푸터',source.get('footer',''),1800),('footer_icon','푸터 아이콘 HTTPS 주소',source.get('footer_icon',''),1000)]
        elif kind=='이미지':fields=[('thumbnail','썸네일 HTTPS 주소',source.get('thumbnail',''),1000),('image','본문 이미지 HTTPS 주소',source.get('image',''),1000)]
        elif kind=='일반 본문':fields=[('text','일반 본문',value.get('text',''),1700)]
        elif kind=='필드':fields=[('name','필드 이름',selected.get('name',''),256),('value','필드 내용',selected.get('value',''),1024),('inline','같은 줄 표시 (예/아니오)','예' if selected.get('inline') else '아니오',3)]
        elif kind=='버튼':fields=[('label','버튼 이름',selected.get('label',''),80),('emoji','이모지 (선택)',selected.get('emoji',''),80),('response','안내 메시지',selected.get('response',''),1500),('url','외부 링크 HTTPS 주소',selected.get('url',''),1000)]
        elif kind=='메뉴 설정':fields=[('placeholder','Placeholder',value['menu'].get('placeholder',''),150),('description','메뉴 안내',value['menu'].get('description',''),1500),('minimum','최소 선택 개수',str(value['menu']['minimum']),2),('maximum','최대 선택 개수',str(value['menu']['maximum']),2),('record','선택 결과 저장 (예/아니오)','예' if value['menu'].get('record',True) else '아니오',3)]
        else:fields=[('label','선택지 이름',selected.get('label',''),100),('description','선택지 설명',selected.get('description',''),100),('emoji','선택지 이모지',selected.get('emoji',''),80),('response','선택 시 비공개 안내',selected.get('response',''),1500)]
        for key,label,default,maximum in fields:
            field=discord.ui.TextInput(label=label,default=default,max_length=maximum,required=False,style=discord.TextStyle.paragraph if maximum>1000 else discord.TextStyle.short)
            self.inputs[key]=field;self.add_item(field)

    async def on_submit(self,interaction):
        """입력은 문자열로만 처리하고 제작자 외 제출은 거부한다."""
        if (self.revision,self.screen,self.index,self.adding)!=(self.panel.row['revision'],self.panel.screen,self.panel.index,self.panel.adding):raise ValueError('편집 대상이 변경되었습니다. 입력창을 다시 열어주세요.')
        if getattr(self.panel,'initial_modal',False):
            await interaction.response.defer(ephemeral=True,thinking=True);self.panel.initial_modal=False
        await self.panel.perform(interaction,'form:'+self.kind,{key:str(field).strip() for key,field in self.inputs.items()})

    async def on_error(self,interaction,error):
        """입력 오류를 개인 안내로 전달한다."""
        await explain(interaction,error)


class BuilderEditor(discord.ui.View):
    """한 초안에서 Embed·텍스트·버튼·메뉴를 함께 편집한다."""

    def __init__(self,cog,row,screen):
        """저장 판본과 선택 항목을 개인 편집 상태로 보관한다."""
        super().__init__(timeout=900);self.cog,self.row,self.screen=cog,row,screen
        self.value=json.loads(row['definition']);self.index=None;self.adding=False;self.confirm=None;self.guard=asyncio.Lock();self.closed=False

    def current(self):
        """현재 섹션에서 선택한 항목만 가져온다."""
        items=self.items()
        return items[self.index] if self.index is not None and self.index<len(items) else None

    def items(self):
        """섹션에 따라 필드·버튼·선택지의 공통 목록을 반환한다."""
        if self.screen=='fields':return (self.value.get('embed') or {}).get('fields',[])
        if self.screen=='buttons':return self.value['buttons']
        if self.screen=='menu':return self.value['menu']['options']
        return []

    async def interaction_check(self,interaction):
        """제작자와 지정 서버를 검사하며 종료된 화면을 거부한다."""
        if self.closed or interaction.user.id!=self.row['owner_id']:
            await interaction.response.send_message('본인의 활성 제작 화면에서 이용해주세요.',ephemeral=True);return False
        self.cog.require_editor(interaction);return True

    def build(self):
        """행·버튼 개수 제한 안에서 현재 섹션의 편집 기능만 배치한다."""
        self.clear_items();self.add_item(EditorSelect(self,'screen',[discord.SelectOption(label=name,value=key,default=key==self.screen) for key,name in SCREENS.items()]))
        items=self.items()
        if items:self.add_item(EditorSelect(self,'select',[discord.SelectOption(label=f'{index+1}. '+item.get('name',item.get('label','항목'))[:85],value=str(index)) for index,item in enumerate(items)],row=1))
        if self.screen=='embed':
            actions=[('modal:기본 정보','기본 정보'),('modal:작성자·푸터','작성자·푸터'),('modal:이미지','이미지'),('timestamp','시간 표시 전환'),('clear_embed','Embed 제거')]
        elif self.screen=='text':actions=[('modal:일반 본문','일반 본문 수정')]
        elif self.screen=='responses':actions=[]
        else:actions=[('add','추가'),('edit','수정'),('remove','제거'),('up','앞으로'),('down','뒤로')]
        for action,label in actions:self.add_item(EditorButton(self,action,label))
        if self.screen=='buttons' and self.current():
            item=self.current()
            self.add_item(EditorSelect(self,'style',[discord.SelectOption(label=name,value=name,default=name==item['style']) for name in STYLES],row=3))
        elif self.screen=='menu':self.add_item(EditorButton(self,'modal:메뉴 설정','메뉴 설정',row=3))
        if self.screen=='buttons' and self.current():
            self.add_item(EditorButton(self,'choose_action','버튼 기능',row=4));self.add_item(EditorButton(self,'enabled','활성 전환',row=4))
        if self.confirm:
            self.add_item(EditorButton(self,'confirm_delete','삭제 확정',row=4,style=discord.ButtonStyle.danger))
        else:self.add_item(EditorButton(self,'publish','게시',row=4,style=discord.ButtonStyle.success))
        self.add_item(EditorButton(self,'cancel','취소',row=4))
        self.add_item(EditorButton(self,'preview','구성 미리보기',row=4))
        if self.row['message_id'] and self.screen!='buttons':
            if self.row['source_message_id']>0:self.add_item(EditorButton(self,'delete_source','원본 삭제',row=4))
            self.add_item(EditorButton(self,'delete_post','게시물 삭제',row=4))

    async def refresh(self,interaction):
        """모든 제작 화면과 조합된 실제 미리보기를 본인에게만 표시한다."""
        self.build();embed=create_embed('🛠️ 메시지 제작 · '+SCREENS[self.screen],
            '관리자 제작 메시지입니다. 게시 전까지 본인에게만 보이며 선택한 채널에 게시됩니다.\n'+('삭제 확정 버튼을 눌러야 삭제됩니다.' if self.confirm else '필요한 항목을 함께 구성한 뒤 게시하세요.'))
        preview=make_embed(self.value,self.row['owner_id'],interaction.user.display_name)
        if self.screen=='responses':
            counts={};options={item['id']:item['label'] for item in self.value['menu']['options']}
            for row in self.cog.db.execute('SELECT component,response FROM user_message_responses WHERE message_key=?',(self.row['id'],)):
                result=json.loads(row['response']);labels=result if isinstance(result,list) else [result]
                for label in labels:
                    text=options.get(label,label);counts[text]=counts.get(text,0)+1
            embed.add_field(name='집계 결과',value=('\n'.join(f'{name}: {count}명' for name,count in counts.items()) or '아직 응답이 없습니다.')[:1024],inline=False)
        embeds=[embed]+([preview] if preview else [])
        if sum(len(item) for item in embeds)>6000:
            embeds=[embed];embed.description+='\n긴 내용은 구성 미리보기에서 전체를 확인해주세요.'
        await interaction.edit_original_response(content=self.value.get('text') or None,embeds=embeds,view=self,allowed_mentions=discord.AllowedMentions.none())

    async def perform(self,interaction,action,value=None):
        """정의된 편집 동작만 실행하고 게시 전 콘텐츠·권한을 재확인한다."""
        try:
            if not await self.interaction_check(interaction):return
            if action=='preview':
                roles=self.cog.allowed_roles(interaction.guild,interaction.user,self.row['channel_id'])
                validate(self.cog.db,self.value,self.cog.store.config,roles)
                preview=PublishedView(self.cog,self.row,deepcopy(self.value),revision=self.row['revision']);preview.preview=True;preview.timeout=180
                await interaction.response.send_message(content=self.value.get('text') or '사용자 제작 메시지 미리보기',embed=make_embed(self.value,self.row['owner_id'],interaction.user.display_name),
                    view=preview,ephemeral=True,allowed_mentions=discord.AllowedMentions.none());return
            if action.startswith('modal:') or action in ('add','edit'):
                if self.guard.locked():raise ValueError('변경 중입니다. 잠시 후 다시 시도해주세요.')
                if action in ('add','edit'):
                    if action=='edit' and not self.current():raise ValueError('수정할 항목을 먼저 선택해주세요.')
                    self.adding=action=='add'
                    if self.adding:self.index=None
                    kind={'fields':'필드','buttons':'버튼','menu':'선택지'}[self.screen]
                else:kind=action[6:]
                await interaction.response.send_modal(BuilderModal(self,kind));return
            if action=='choose_action':
                if not self.current():raise ValueError('버튼을 먼저 선택해주세요.')
                await interaction.response.send_message('버튼 기능을 선택하세요.',view=ActionPicker(self),ephemeral=True);return
            if not interaction.response.is_done():await interaction.response.defer()
            async with self.guard:
                if self.closed:raise ValueError('종료된 제작 화면입니다.')
                old=deepcopy(self.value)
                try:
                    if action=='screen':self.screen=value;self.index=None;self.confirm=None
                    elif action=='select':self.index=int(value)
                    elif action=='style':
                        if not self.current():raise ValueError('버튼을 먼저 선택해주세요.')
                        self.current()['style']=value
                        if value=='Link':self.current()['action']='link'
                        elif self.current()['action']=='link':self.current()['action']='private'
                    elif action=='action':
                        self.current()['action']=value
                        self.current()['style']='Link' if value=='link' else 'Secondary'
                    elif action=='enabled':self.current()['enabled']=not self.current().get('enabled',True)
                    elif action=='timestamp':
                        self.value['embed']=self.value.get('embed') or dict(title='',description='',color=0x7F77D9,fields=[])
                        self.value['embed']['timestamp']=not self.value['embed'].get('timestamp')
                    elif action=='clear_embed':self.value['embed']=None
                    elif action in ('remove','up','down'):
                        if not self.current():raise ValueError('항목을 먼저 선택해주세요.')
                        items=self.items();index=self.index
                        if action=='remove':items.pop(index);self.index=None
                        else:
                            new=max(0,min(len(items)-1,index+(-1 if action=='up' else 1)));items[index],items[new]=items[new],items[index];self.index=new
                    elif action.startswith('form:'):self.apply_form(action[5:],value)
                    elif action=='publish':
                        self.row=self.cog.store.save(self.row['id'],self.row['owner_id'],self.row['revision'],self.value)
                        await self.cog.publish(interaction,self.row);self.row=self.cog.store.row(self.row['id'])
                    elif action in ('delete_source','delete_post'):self.confirm=action
                    elif action=='confirm_delete':
                        if self.confirm not in ('delete_source','delete_post'):raise ValueError('삭제할 대상을 먼저 선택해주세요.')
                        await self.cog.delete(interaction,self.row,self.confirm=='delete_source')
                        if self.confirm=='delete_post':self.closed=True;self.stop();await interaction.edit_original_response(content='게시물을 삭제했습니다.',embeds=[],view=None);return
                        self.confirm=None
                    elif action=='cancel':
                        with transaction(self.cog.store.db) as cursor:
                            cursor.execute("UPDATE user_messages SET definition=COALESCE(published,definition),status=CASE WHEN published IS NULL THEN 'CANCELLED' ELSE status END,revision=revision+1 WHERE id=? AND owner_id=? AND revision=?",
                                (self.row['id'],self.row['owner_id'],self.row['revision']))
                        self.closed=True;self.stop();await interaction.edit_original_response(content='제작을 취소했습니다. 이미 게시된 내용은 유지됩니다.',embeds=[],view=None);return
                    if self.value!=old:
                        roles=self.cog.allowed_roles(interaction.guild,interaction.user,self.row['channel_id'])
                        validate(self.cog.db,self.value,self.cog.store.config,roles,partial=True)
                        self.row=self.cog.store.save(self.row['id'],self.row['owner_id'],self.row['revision'],self.value)
                    await self.refresh(interaction)
                except Exception:self.value=old;raise
        except Exception as error:await explain(interaction,error)

    def apply_form(self,kind,value):
        """입력 문자열을 정해진 데이터 필드로만 변환한다."""
        if kind=='일반 본문':self.value['text']=value['text'];return
        if kind in ('필드','버튼','선택지'):
            item=dict(value)
            if kind=='필드':
                if not value['name'] or not value['value']:raise ValueError('필드 이름과 내용을 입력해주세요.')
                item['inline']=value['inline']=='예'
                if self.value.get('embed') is None:self.value['embed']=dict(title='',description='',color=0x7F77D9,fields=[])
                target=self.value['embed'].setdefault('fields',[])
            elif kind=='버튼':
                if not value['label']:raise ValueError('버튼 이름을 입력해주세요.')
                target=self.value['buttons'];previous={} if self.adding else self.current()
                item.update(style=previous.get('style','Secondary'),action=previous.get('action','private'),enabled=previous.get('enabled',True))
            else:
                if not value['label']:raise ValueError('선택지 이름을 입력해주세요.')
                target=self.value['menu']['options'];item['id']=uuid.uuid4().hex if self.adding else self.current()['id']
            maximum=self.cog.store.config['maximum_buttons'] if kind=='버튼' else 25
            if self.adding:
                if len(target)>=maximum:raise ValueError('추가할 수 있는 항목 수를 초과했습니다.')
                target.append(item);self.index=len(target)-1;self.adding=False
            else:target[self.index]=item
        elif kind=='메뉴 설정':
            try:minimum,maximum=int(value['minimum']),int(value['maximum'])
            except ValueError:raise ValueError('최소·최대 선택 개수는 정수로 입력해주세요.') from None
            self.value['menu'].update(value,minimum=minimum,maximum=maximum,record=value['record']=='예')
        else:
            source=self.value.get('embed') or dict(title='',description='',color=0x7F77D9,fields=[])
            if kind=='기본 정보':
                color=value.pop('color').removeprefix('#')
                if len(color)!=6 or any(char not in '0123456789abcdefABCDEF' for char in color):raise ValueError('색상은 #RRGGBB 형식으로 입력해주세요.')
                value['color']=int(color,16)
            source.update(value);self.value['embed']=source

    async def on_error(self,interaction,error,item):
        """제작 화면 오류를 개인에게만 안내한다."""
        await explain(interaction,error)


class ActionPicker(discord.ui.View):
    """사용자에게 허용한 여섯 가지 버튼 기능만 선택한다."""

    def __init__(self,panel):
        """별도 개인 선택창에서 원래 제작 세션을 참조한다."""
        super().__init__(timeout=120);self.panel=panel;self.index=panel.index;self.revision=panel.row['revision']
        self.add_item(EditorSelect(self,'action',[discord.SelectOption(label=name,value=key) for key,name in BUTTON_ACTIONS.items()]))

    async def perform(self,interaction,action,value):
        """기능 변경만 저장하고 게시를 대신 실행하지 않는다."""
        if self.panel.index!=self.index or self.panel.row['revision']!=self.revision or self.panel.screen!='buttons':
            await interaction.response.send_message('편집 대상이 변경되었습니다. 버튼 기능을 다시 선택해주세요.',ephemeral=True);return
        await self.panel.perform(interaction,action,value)


class PublishedButton(discord.ui.Button):
    """게시된 사용자 버튼의 고정된 허용 기능만 실행한다."""

    def __init__(self,panel,index,button):
        """작품·게시 판본·항목 번호를 영구 ID에 묶는다."""
        options=dict(label=button['label'],emoji=button.get('emoji') or None,disabled=not button.get('enabled',True),row=index//5,style=discord.ButtonStyle(STYLES[button['style']]))
        if button['action']=='link':options['url']=button['url']
        else:options['custom_id']=f'um:{panel.ident}:{panel.revision}:b{index}'
        super().__init__(**options);self.panel,self.index=panel,index

    async def callback(self,interaction):
        """게시 상태를 다시 확인한 후 안내 또는 단순 응답만 제공한다."""
        await self.panel.button(interaction,self.index)


class PublishedSelect(discord.ui.Select):
    """사용자 메뉴 선택은 공식 선거와 분리된 응답으로 처리한다."""

    def __init__(self,panel,row=4):
        """제작한 선택지 순서와 최소·최대 값을 그대로 적용한다."""
        menu=panel.value['menu'];self.panel=panel
        super().__init__(placeholder=menu['placeholder'] or '선택해주세요',row=row,min_values=menu['minimum'],max_values=menu['maximum'],
            custom_id=f'um:{panel.ident}:{panel.revision}:menu',options=[discord.SelectOption(label=item['label'],description=item.get('description') or None,
                emoji=item.get('emoji') or None,value=item['id']) for item in menu['options']])

    async def callback(self,interaction):
        """선택 결과를 비공개 안내하고 필요한 경우에만 저장한다."""
        await self.panel.select(interaction,self.values)


class AnswerButton(discord.ui.Button):
    """사용자 제작 찬반 응답을 기록한다."""

    def __init__(self,panel,answer):
        """허용된 찬성·반대 값만 보관한다."""
        super().__init__(label=answer,style=discord.ButtonStyle.secondary);self.panel,self.answer=panel,answer

    async def callback(self,interaction):
        """현재 작품이 유효한 경우 본인의 최신 응답을 남긴다."""
        try:
            self.panel.root.check(interaction)
            if interaction.user.id!=self.panel.user:raise ValueError('본인의 응답 화면을 사용해주세요.')
            self.panel.root.cog.store.answer(self.panel.root.ident,'approval:'+str(self.panel.index),interaction.user.id,self.answer,int(time.time()))
            await interaction.response.send_message('응답을 기록했습니다: '+self.answer,ephemeral=True)
        except Exception as error:await explain(interaction,error)


class AnswerView(discord.ui.View):
    """공식 선거를 변경할 수 없는 개인 찬반 응답창."""

    def __init__(self,root,index,user):
        """원래 작품과 해당 버튼의 응답을 연결한다."""
        super().__init__(timeout=180);self.root,self.index,self.user=root,index,user
        self.add_item(AnswerButton(self,'찬성'));self.add_item(AnswerButton(self,'반대'))


class PublishedView(discord.ui.View):
    """DB의 게시 정의로 복원되는 사용자 전용 컴포넌트 모음."""

    def __init__(self,cog,row,value,revision=None):
        """게시된 정의와 게시 판본만 사용하며 미저장 편집은 반영하지 않는다."""
        super().__init__(timeout=None);self.cog,self.ident,self.value=cog,row['id'],value
        self.revision=revision if revision is not None else row['published_revision']
        for index,button in enumerate(value['buttons']):self.add_item(PublishedButton(self,index,button))
        if value['menu']['options']:self.add_item(PublishedSelect(self))

    def check(self,interaction):
        """종료되거나 판본이 바뀐 작품과 다른 서버의 응답을 거부한다."""
        if getattr(self,'preview',False):raise ValueError('구성 미리보기입니다. 실제 응답은 게시한 뒤 이용할 수 있습니다.')
        self.cog.require(interaction);row=self.cog.store.row(self.ident)
        if row['status']!='PUBLISHED' or row['published_revision']!=self.revision:raise ValueError('변경되었거나 종료된 메시지입니다. 최신 화면을 이용해주세요.')
        if any(find_violations(self.cog.db.cursor(),text) for text in text_values(self.value)):raise ValueError('현재 콘텐츠 정책에 따라 이 안내를 표시할 수 없습니다.')
        return row

    async def button(self,interaction,index):
        """역할·화폐·관리 명령 없이 안내·메뉴·찬반 기능만 실행한다."""
        try:
            self.check(interaction);button=self.value['buttons'][index]
            if not button.get('enabled',True):raise ValueError('비활성화된 버튼입니다.')
            if button['action'] in ('approval','menu','choice'):
                with transaction(self.cog.store.db) as cursor:self.cog.store.rate(cursor,interaction.user.id,'open-response',self.cog.store.config['response_interval_seconds'],int(time.time()))
            if button['action']=='approval':await interaction.response.send_message('찬반을 선택해주세요.',view=AnswerView(self,index,interaction.user.id),ephemeral=True)
            elif button['action'] in ('menu','choice'):
                panel=discord.ui.View(timeout=180);panel.add_item(PublishedSelect(self,row=0))
                await interaction.response.send_message(self.value['menu'].get('description') or '선택해주세요.',view=panel,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
            else:
                with transaction(self.cog.store.db) as cursor:self.cog.store.rate(cursor,interaction.user.id,'response',self.cog.store.config['response_interval_seconds'],int(time.time()))
                await interaction.response.send_message(button.get('response') or '안내 내용이 없습니다.',ephemeral=button['action']!='guide',allowed_mentions=discord.AllowedMentions.none())
        except Exception as error:await explain(interaction,error)

    async def select(self,interaction,values):
        """선택지별 안내와 최신 선택 기록만 제공한다."""
        try:
            self.check(interaction);options={item['id']:item for item in self.value['menu']['options']}
            if any(value not in options for value in values):raise ValueError('최신 선택지를 이용해주세요.')
            if self.value['menu'].get('record',True):self.cog.store.answer(self.ident,'menu',interaction.user.id,values,int(time.time()))
            else:
                with transaction(self.cog.store.db) as cursor:self.cog.store.rate(cursor,interaction.user.id,'response',self.cog.store.config['response_interval_seconds'],int(time.time()))
            text='\n\n'.join(options[value].get('response') or options[value]['label'] for value in values) or '선택을 해제했습니다.'
            await interaction.response.send_message(text[:1900],ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
        except Exception as error:await explain(interaction,error)

    async def on_error(self,interaction,error,item):
        """삭제되거나 잘못된 컴포넌트는 개인 안내로 처리한다."""
        await explain(interaction,error)


class RemoveView(discord.ui.View):
    """타인의 작품을 수정할 수 없는 관리자 전용 비활성화·제거 화면."""

    def __init__(self,cog,row):
        """제거 대상 작품을 고정한다."""
        super().__init__(timeout=120);self.cog,self.row=cog,row

    @discord.ui.button(label='비활성화',style=discord.ButtonStyle.danger)
    async def disable(self,interaction:discord.Interaction,button:discord.ui.Button):
        """최신 관리자 권한을 확인해 사용자 컴포넌트만 제거한다."""
        try:
            self.cog.require(interaction)
            if not self.cog.staff(interaction):raise ValueError('관리자만 이용할 수 있습니다.')
            await interaction.response.defer(ephemeral=True);self.cog.store.disable(self.row['id'])
            channel=interaction.guild.get_channel_or_thread(self.row['channel_id'])
            await channel.get_partial_message(self.row['message_id']).edit(view=None)
            await interaction.followup.send('사용자 제작 메시지를 비활성화했습니다.',ephemeral=True)
        except Exception as error:await explain(interaction,error)

    @discord.ui.button(label='게시물 제거',style=discord.ButtonStyle.danger)
    async def delete(self,interaction:discord.Interaction,button:discord.ui.Button):
        """관리자는 수정 대신 게시물을 제거할 수 있다."""
        try:
            self.cog.require(interaction)
            if not self.cog.staff(interaction):raise ValueError('관리자만 이용할 수 있습니다.')
            await interaction.response.defer(ephemeral=True);await self.cog.delete(interaction,self.row,False,admin=True)
            await interaction.followup.send('게시물을 제거했습니다.',ephemeral=True)
        except Exception as error:await explain(interaction,error)


class MessageBuilder(commands.Cog):
    """공통 제작 저장·게시·소유권 검사와 재시작 복원을 담당한다."""

    messages=app_commands.Group(name='메시지',description='관리자가 Embed·버튼·선택 메뉴를 제작합니다.',guild_only=True)

    def __init__(self,bot,db):
        """사용자 코드 실행기 없이 공통 제작 저장소를 준비한다."""
        self.bot,self.db,self.store=bot,db,BuilderStore(db);self.lock=asyncio.Lock();self.views={}

    def require(self,interaction):
        """단일 서버의 실제 사용자만 제작·응답 기능을 이용한다."""
        if interaction.guild_id!=self.bot.target_guild.id or not isinstance(interaction.user,discord.Member) or interaction.user.bot:raise ValueError('지정 서버의 사용자만 이용할 수 있습니다.')

    def staff(self,interaction):
        """기존 국왕·민원 관리자 및 Discord 관리자만 타인 작품 제거를 허용한다."""
        return is_staff(interaction.user,self.bot.public_config)

    def require_editor(self,interaction):
        """편집·게시도 관리자 신분과 관리자 명령 채널을 재검사한다."""
        require_admin(interaction,self.bot.public_config,self.bot.target_guild.id)

    def allowed_roles(self,guild,member,channel_id):
        """원본 채널에서 제작자가 실제로 멘션할 수 있는 역할만 반환한다."""
        channel=guild.get_channel_or_thread(channel_id)
        if channel is None:raise ValueError('원본 채널을 찾을 수 없습니다.')
        permissions=channel.permissions_for(member)
        return {role.id for role in guild.roles if role.mentionable or permissions.mention_everyone}

    def can_send(self,channel,member):
        """스레드 전송·잠금 상태를 포함해 제작자의 실제 채널 권한을 검사한다."""
        permissions=channel.permissions_for(member)
        if not permissions.view_channel or not permissions.send_messages:return False
        if isinstance(channel,discord.Thread) and (channel.archived or channel.locked or not permissions.send_messages_in_threads):return False
        return True

    @messages.command(name='임베드',description='관리자가 게시 채널을 골라 Embed 제작창을 엽니다.')
    async def embed_menu(self,interaction:discord.Interaction,채널:discord.TextChannel,메시지링크:str|None=None):
        """새 Embed 또는 링크로 지정한 기존 제작물의 편집기를 연다."""
        await self.open_slash(interaction,채널,메시지링크,'embed')

    @messages.command(name='버튼',description='관리자가 게시 채널을 골라 버튼 제작창을 엽니다.')
    async def button_menu(self,interaction:discord.Interaction,채널:discord.TextChannel,메시지링크:str|None=None):
        """별도 시스템 대신 같은 작품의 버튼 편집 섹션을 연다."""
        await self.open_slash(interaction,채널,메시지링크,'buttons')

    @messages.command(name='선택메뉴',description='관리자가 게시 채널을 골라 Select Menu 제작창을 엽니다.')
    async def select_menu(self,interaction:discord.Interaction,채널:discord.TextChannel,메시지링크:str|None=None):
        """같은 제작 세션에서 Select Menu와 다른 구성 요소를 조합한다."""
        await self.open_slash(interaction,채널,메시지링크,'menu')

    async def open_slash(self,interaction,channel,link,screen):
        """관리 채널에서 선택한 게시 채널의 새 초안 또는 기존 작품을 연다."""
        try:
            self.require_editor(interaction)
            if channel.guild.id!=interaction.guild_id or not self.can_send(channel,interaction.user):raise ValueError('게시할 수 있는 서버 텍스트 채널을 선택해주세요.')
            if link:
                match=re.fullmatch(r'https://(?:canary\.|ptb\.)?discord(?:app)?\.com/channels/([0-9]+)/([0-9]+)/([0-9]+)',link.strip())
                if not match or int(match[1])!=interaction.guild_id or int(match[2])!=channel.id:raise ValueError('선택한 게시 채널에 있는 Discord 메시지 링크를 입력하세요.')
                message=await channel.fetch_message(int(match[3]));await self.open(interaction,message,screen);return
            # 음수 식별자는 원본 메시지가 없는 슬래시 초안을 구분한다.
            row=self.store.create(interaction.user.id,interaction.guild_id,channel.id,-interaction.id,'')
            panel=BuilderEditor(self,row,screen)
            if screen=='embed':
                panel.initial_modal=True;await interaction.response.send_modal(BuilderModal(panel,'기본 정보'))
            else:
                await interaction.response.defer(ephemeral=True,thinking=True);await panel.refresh(interaction)
        except Exception as error:await explain(interaction,error)

    async def open(self,interaction,message,screen):
        """타인 원본 변환을 거부하고 본인 작품만 편집하거나 관리자 제거만 허용한다."""
        try:
            self.require_editor(interaction)
            if message.guild is None or message.guild.id!=interaction.guild_id:raise ValueError('현재 서버의 메시지만 제작할 수 있습니다.')
            row=self.db.execute('SELECT * FROM user_messages WHERE message_id=? AND guild_id=?',(message.id,interaction.guild_id)).fetchone()
            if row and row['owner_id']!=interaction.user.id:
                if not self.staff(interaction):raise ValueError('다른 시민이 제작한 메시지는 수정할 수 없습니다.')
                await interaction.response.send_message('관리자는 이 작품을 수정할 수 없으며 제거·비활성화할 수 있습니다.',view=RemoveView(self,row),ephemeral=True);return
            if row and row['status'] not in ('DRAFT','PUBLISHED'):raise ValueError('게시 확인 중이거나 종료된 메시지입니다.')
            if not row and message.author.id!=interaction.user.id:raise ValueError('본인이 작성한 메시지만 제작할 수 있습니다.')
            permissions=message.channel.permissions_for(interaction.user)
            if not self.can_send(message.channel,interaction.user):raise ValueError('메시지를 보낼 수 있는 채널에서 이용해주세요.')
            if not row:row=self.store.create(interaction.user.id,interaction.guild_id,message.channel.id,message.id,message.content)
            panel=BuilderEditor(self,row,screen)
            if screen=='embed':
                panel.initial_modal=True
                await interaction.response.send_modal(BuilderModal(panel,'기본 정보'))
            else:
                await interaction.response.defer(ephemeral=True,thinking=True)
                await panel.refresh(interaction)
        except Exception as error:await explain(interaction,error)

    async def publish(self,interaction,row):
        """최종 권한·필터·길이를 확인하고 고유 nonce로 중복 게시를 막는다."""
        self.require_editor(interaction)
        async with self.lock:
            row=self.store.row(row['id']);channel=interaction.guild.get_channel_or_thread(row['channel_id'])
            if row['owner_id']!=interaction.user.id or channel is None:raise ValueError('본인의 게시 가능한 채널을 확인해주세요.')
            permissions=channel.permissions_for(interaction.user);bot_permissions=channel.permissions_for(interaction.guild.me)
            if not self.can_send(channel,interaction.user) or not bot_permissions.send_messages or not bot_permissions.embed_links:raise ValueError('이 채널에 메시지를 게시할 권한이 없습니다.')
            roles={role.id for role in interaction.guild.roles if role.mentionable or permissions.mention_everyone}
            value=json.loads(row['definition']);validate(self.db,value,self.store.config,roles)
            if value.get('embed') and not permissions.embed_links:raise ValueError('이 채널에 Embed를 게시할 권한이 없습니다.')
            now=int(time.time())
            with transaction(self.db) as cursor:
                self.store.rate(cursor,interaction.user.id,'publish',self.store.config['publish_interval_seconds'],now)
                changed=cursor.execute("UPDATE user_messages SET status='SENDING' WHERE id=? AND revision=? AND status IN ('DRAFT','PUBLISHED')",(row['id'],row['revision'])).rowcount
                if not changed:raise ValueError('이미 게시 처리 중입니다.')
            await self.deliver(interaction.guild,self.store.row(row['id']))

    async def deliver(self,guild,row):
        """미완료 게시를 기존 메시지·작품 표식·동일 nonce로 재연결한다."""
        member=guild.get_member(row['owner_id']) or await guild.fetch_member(row['owner_id'])
        if not is_staff(member,self.bot.public_config):raise ValueError('제작자의 관리자 권한이 없습니다.')
        channel=guild.get_channel_or_thread(row['channel_id'])
        if channel is None:raise ValueError('게시 채널이 없습니다.')
        permissions=channel.permissions_for(member)
        if not self.can_send(channel,member):raise ValueError('제작자의 게시 권한이 없습니다.')
        value=json.loads(row['definition']);roles={role.id for role in guild.roles if role.mentionable or permissions.mention_everyone}
        validate(self.db,value,self.store.config,roles)
        if value.get('embed') and not permissions.embed_links:raise ValueError('제작자의 Embed 게시 권한이 없습니다.')
        marker=f'작품 #{row["id"][:12]}'
        view=PublishedView(self,row,value,revision=row['revision']);message=None
        if row['message_id']:message=await channel.fetch_message(row['message_id'])
        else:
            async for candidate in channel.history(limit=100):
                if candidate.author.id==self.bot.user.id and marker in candidate.content:message=candidate;break
        embed=make_embed(value,row['owner_id'],member.display_name)
        if message:message=await message.edit(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
        else:message=await channel.send(embed=embed,view=view,nonce=int(row['id'][:15],16),allowed_mentions=discord.AllowedMentions.none())
        with transaction(self.db) as cursor:cursor.execute("UPDATE user_messages SET message_id=?,published=definition,published_revision=revision,status='PUBLISHED',updated_at=? WHERE id=? AND status='SENDING'",(message.id,int(time.time()),row['id']))
        previous=self.views.pop(row['id'],None)
        if previous:previous.stop()
        if view.children:self.bot.add_view(view,message_id=message.id);self.views[row['id']]=view

    def forget(self,message_id):
        """삭제된 작품의 메모리 View와 저장된 상세 설정을 함께 정리한다."""
        row=self.db.execute('SELECT id FROM user_messages WHERE message_id=?',(message_id,)).fetchone()
        if row:
            previous=self.views.pop(row[0],None)
            if previous:previous.stop()
        self.store.forget_deleted(message_id)

    async def delete(self,interaction,row,source,admin=False):
        """원본 삭제는 제작자·게시 성공·원본 작성자를 모두 확인한다."""
        row=self.store.row(row['id'])
        if row['guild_id']!=interaction.guild_id or (row['owner_id']!=interaction.user.id and not admin):raise ValueError('삭제 권한이 없습니다.')
        channel=interaction.guild.get_channel_or_thread(row['channel_id'])
        if source:
            if row['source_message_id']<=0:raise ValueError('새 초안에는 삭제할 원본 메시지가 없습니다.')
            if admin or row['owner_id']!=interaction.user.id or row['status']!='PUBLISHED':raise ValueError('본인의 게시를 마친 뒤 원본 삭제를 선택해주세요.')
            message=await channel.fetch_message(row['source_message_id'])
            if message.author.id!=interaction.user.id:raise ValueError('본인의 원본만 삭제할 수 있습니다.')
            await message.delete()
        else:
            self.store.disable(row['id'])
            try:await channel.get_partial_message(row['message_id']).delete()
            except discord.NotFound:pass
            self.forget(row['message_id'])

    async def cog_load(self):
        """기존 사용자 메시지의 게시 정의와 고정 컴포넌트를 복원한다."""
        for row in self.db.execute("SELECT * FROM user_messages WHERE status='PUBLISHED'"):
            view=PublishedView(self,row,json.loads(row['published']))
            if view.children:self.bot.add_view(view,message_id=row['message_id']);self.views[row['id']]=view
        if self.bot.is_ready() and not self.worker.is_running():self.worker.start()

    @commands.Cog.listener()
    async def on_ready(self):
        """재시작 후 미완료 게시 복구를 시작한다."""
        if not self.worker.is_running():self.worker.start()

    @commands.Cog.listener()
    async def on_raw_message_delete(self,payload):
        """원본이 아닌 실제 제작 게시물 삭제에 연결된 응답만 정리한다."""
        if payload.guild_id==self.bot.target_guild.id:self.forget(payload.message_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self,payload):
        """일괄 삭제된 제작물도 활성 컴포넌트를 남기지 않는다."""
        if payload.guild_id==self.bot.target_guild.id:
            for ident in payload.message_ids:self.forget(ident)

    def cog_unload(self):
        """메모리의 영구 View와 작업만 종료한다."""
        self.worker.cancel()
        for view in self.views.values():view.stop()

    @tasks.loop(seconds=30)
    async def worker(self):
        """미완료 게시만 복구하며 오래된 미게시 상세 자료를 정리한다."""
        guild=self.bot.get_guild(self.bot.target_guild.id)
        if not guild:return
        async with self.lock:
            for row in self.db.execute("SELECT * FROM user_messages WHERE status='SENDING' LIMIT 5").fetchall():
                try:await self.deliver(guild,row)
                except (ValueError,discord.Forbidden,discord.NotFound):self.store.disable(row['id'])
                except Exception:LOGGER.exception('사용자 제작 메시지 게시 복구 오류')
            with transaction(self.db) as cursor:cursor.execute("DELETE FROM user_messages WHERE status IN ('DRAFT','CANCELLED') AND updated_at<?",(int(time.time())-self.store.config['draft_retention_days']*86400,))


async def setup(bot):
    """공식 동기화 전에 세 메뉴와 공통 제작 저장소를 준비한다."""
    from util.db_setup import db
    await bot.add_cog(MessageBuilder(bot,db))
