"""결제 확인과 수락·완료 버튼이 없는 퀘스트 읽기 전용 화면."""

import asyncio
import json
import time

import discord
from util.embed import create_embed
from util.quest_remote import REGIONS,quote,purchase
from cogs.content import explain,reward_label
from util.content import ROOT


def goal_text(definition,service,guild=None):
    """목표 조건을 시스템 식별자 대신 시민용 문장으로 표시한다."""
    kind=definition['kind'];target=definition['target'];lines=[]
    if kind=='delivery':lines.append(f'{REGIONS[definition["destination"]-1]}에 직접 도착한 뒤 배송 물품 전달')
    elif kind=='tour':lines.append('직접 방문할 지역: '+', '.join(REGIONS[region-1] for region in definition['destinations']))
    elif kind=='level':lines.append(f'목표 직업 레벨 {target} 달성')
    else:
        labels={'travel':'지정 지역 이동','harvest':'실제 작물 수확','work':'직업 업무 성과','shop':'실제 상점 구매','stock.buy':'실제 주식 매수',
            'attendance':'출석','vote':'대통령 선거 참여','revolution':'가상 혁명 참여','collection':'수집품 획득','quest':'퀘스트 완료','economy.in':'입금','economy.out':'출금'}
        lines.append(f'{labels.get(kind,"지정 활동")} 목표 {target}'+('개' if kind=='harvest' else '회'))
        if definition.get('destination'):lines.append('목적지: '+REGIONS[definition['destination']-1])
    match=definition.get('match',{});jobs={'office':'사무직','construction':'노가다','technical':'기술직','farming':'농업직','management':'관리직'}
    if 'job' in match:lines.append('대상 직업: '+jobs.get(match['job'],'지정 직업'))
    if 'region' in match:lines.append('활동 지역: '+REGIONS[match['region']-1])
    if 'symbol' in match:lines.append('대상 종목: '+str(match['symbol']))
    if 'species' in match:
        lines.append('이 작물 의뢰는 직업 시스템 종료로 더 이상 진행할 수 없습니다.')
    if 'item' in match:lines.append('대상 아이템: '+service.item(service.db.cursor(),match['item'])['name'])
    if 'role' in match:
        role=guild.get_role(int(match['role'])) if guild else None
        lines.append('대상 역할 상품: '+(role.name if role else '현재 존재하지 않는 역할 상품'))
    conditions=definition.get('conditions',{})
    names={'balance':'보유 Nex','regions':'서로 다른 방문 지역 수','attendance':'출석 기록','work':'업무 성과','salary':'급여 수령 기록','collection':'보유 수집품 수'}
    for key,value in conditions.items():
        label=(jobs.get(key.split('.',1)[1],'지정 직업')+' 레벨') if key.startswith('level.') else names.get(key,'선행 활동 조건')
        lines.append(f'{label}: {value} 이상')
    return '\n'.join(lines)


class RemoteSelect(discord.ui.Select):
    """조회할 의뢰만 고르는 선택 메뉴."""

    def __init__(self,panel,entries):
        """현재 페이지에 표시한 의뢰만 상세 조회 대상으로 제공한다."""
        super().__init__(placeholder='의뢰 상세 열람',options=[discord.SelectOption(label=item['definition']['name'][:100],value=item['id']) for item in entries])
        self.panel=panel

    async def callback(self,interaction):
        """선택한 의뢰를 조회하며 진행 상태는 바꾸지 않는다."""
        await self.panel.perform(interaction,'detail',self.values[0])


class RemoteButton(discord.ui.Button):
    """읽기 전용 화면에는 페이지 이동만 배치한다."""

    def __init__(self,panel,action,label,disabled=False):
        """수락·진행·완료·보상 기능 없이 조회 동작만 연결한다."""
        super().__init__(label=label,style=discord.ButtonStyle.secondary,row=1,disabled=disabled)
        self.panel,self.action=panel,action

    async def callback(self,interaction):
        """페이지를 이동하기 전에 현재 열람 권한을 다시 확인한다."""
        await self.panel.perform(interaction,self.action)


class RemoteQuestView(discord.ui.View):
    """열람권 또는 현지 체류만으로 볼 수 있는 별도의 조회 전용 View."""

    def __init__(self,cog,user,access):
        """확인한 지역·주차를 고정해 다른 주차로 권한이 넘어가지 않게 한다."""
        super().__init__(timeout=600);self.cog,self.user,self.region,self.week=cog,user,access['region'],access['week']
        self.page=0;self.selected=None

    def render(self,stamp):
        """입장 권한을 확인한 뒤 의뢰 내용·조건·보상·기한만 표시한다."""
        access=quote(self.cog.db.cursor(),self.user,self.region,stamp)
        if access['week']!=self.week or access['access']=='purchase':raise ValueError('열람 기간이 끝났거나 현지 무료열람 조건이 바뀌었습니다. 원격열람 명령을 다시 실행해주세요.')
        rows=self.cog.db.execute("SELECT id,definition,deadline,accept_until FROM regional_quests WHERE region=? AND week=? AND json_extract(definition,'$.tutorial_user') IS NULL ORDER BY id",(self.region,self.week)).fetchall()
        entries=[dict(id=row['id'],definition=json.loads(row['definition']),deadline=row['deadline'],accept_until=row['accept_until']) for row in rows]
        pages=max(1,(len(entries)+3)//4);self.page=max(0,min(self.page,pages-1));shown=entries[self.page*4:self.page*4+4]
        self.clear_items()
        if shown:self.add_item(RemoteSelect(self,shown))
        self.add_item(RemoteButton(self,'previous','이전',self.page==0));self.add_item(RemoteButton(self,'next','다음',self.page==pages-1));self.add_item(RemoteButton(self,'list','목록'))
        mode='현재 체류 지역 · 무료열람' if access['access']=='local' else '주간 원격 열람권 사용 중'
        deadline_label='주간 목록 갱신' if access['access']=='local' else '열람권 만료'
        embed=create_embed('🔭 '+REGIONS[self.region-1]+' 퀘스트 원격열람',
            f'{mode}\n{deadline_label}: <t:{access["expires_at"]}:F>\n퀘스트 수락은 해당 지역을 직접 방문한 뒤 이용해주세요.',discord.Color(0x7F77D9))
        selected=next((item for item in entries if item['id']==self.selected),None)
        if selected:
            definition=selected['definition'];embed.add_field(name=definition['name'][:256],value=(definition['description'] or '별도 설명 없음')[:1024],inline=False)
            embed.add_field(name='의뢰인',value=str(definition.get('client','지역 의뢰인'))[:1024],inline=False)
            embed.add_field(name='달성 조건',value=goal_text(definition,self.cog.service,self.cog.bot.get_guild(self.cog.bot.target_guild.id))[:1024],inline=False)
            embed.add_field(name='보상',value=reward_label(definition.get('reward',{}),self.cog.service)[:1024],inline=False)
            embed.add_field(name='완료 기한',value=f'<t:{selected["deadline"]}:F>'+(' · 기한 종료' if stamp>=selected['deadline'] else ''),inline=False)
        else:
            for item in shown:
                definition=item['definition'];body=f'의뢰인: {definition.get("client","지역 의뢰인")}\n{definition["description"][:140]}\n조건: {goal_text(definition,self.cog.service,self.cog.bot.get_guild(self.cog.bot.target_guild.id))[:180]}\n보상: {reward_label(definition.get("reward",{}),self.cog.service)[:200]}\n완료 기한: <t:{item["deadline"]}:F>'
                embed.add_field(name=definition['name'][:256],value=body[:1024],inline=False)
            if not shown:embed.add_field(name='퀘스트 목록',value='이번 주 등록된 의뢰가 없습니다.',inline=False)
        embed.set_footer(text=f'{self.page+1}/{pages}페이지 · 읽기 전용 · 역할·채널 권한 변경 없음')
        return embed

    async def perform(self,interaction,action,value=None):
        """본인만 열람하며 모든 콜백은 조회·페이지 이동으로 한정한다."""
        try:
            self.cog.require(interaction)
            if interaction.user.id!=self.user:raise ValueError('본인의 원격열람 화면에서 이용해주세요.')
            await interaction.response.defer()
            if action=='detail':self.selected=value
            elif action=='previous':self.page-=1;self.selected=None
            elif action=='next':self.page+=1;self.selected=None
            elif action=='list':self.selected=None
            try:embed=self.render(int(time.time()))
            except ValueError as error:
                self.stop();await interaction.edit_original_response(embed=create_embed('원격열람 종료',str(error)),view=None);return
            await interaction.edit_original_response(embed=embed,view=self,allowed_mentions=discord.AllowedMentions.none())
        except Exception as error:await explain(interaction,error)

    async def on_error(self,interaction,error,item):
        """실패 내용은 열람 당사자에게만 안내한다."""
        await explain(interaction,error)


class RemotePayment(discord.ui.View):
    """비용·지역·유효기간을 확인한 본인만 원격 열람권을 결제한다."""

    def __init__(self,cog,user,access,key):
        """확인한 주차와 가격을 고정하고 중복 클릭을 직렬화한다."""
        super().__init__(timeout=300);self.cog,self.user,self.access,self.key=cog,user,access,key
        self.guard=asyncio.Lock();self.done=False

    @discord.ui.button(label='결제 후 열람',style=discord.ButtonStyle.success)
    async def confirm(self,interaction:discord.Interaction,button:discord.ui.Button):
        """변경된 가격·주차·잔액을 확인하며 한 번만 결제한다."""
        try:
            self.cog.require(interaction)
            if interaction.user.id!=self.user:raise ValueError('본인의 결제 화면에서 이용해주세요.')
            await interaction.response.defer()
            async with self.guard:
                if self.done:raise ValueError('이미 처리한 결제입니다. 원격열람 명령으로 다시 볼 수 있습니다.')
                access=purchase(self.cog.db,self.user,self.access['region'],self.access['week'],self.access['cost'],self.key,int(time.time()))
                self.done=True;self.stop();panel=RemoteQuestView(self.cog,self.user,access)
                await interaction.edit_original_response(embed=panel.render(int(time.time())),view=panel,allowed_mentions=discord.AllowedMentions.none())
        except Exception as error:await explain(interaction,error)

    @discord.ui.button(label='취소',style=discord.ButtonStyle.secondary)
    async def cancel(self,interaction:discord.Interaction,button:discord.ui.Button):
        """결제 전에만 취소하고 시민 잔액은 변경하지 않는다."""
        try:
            self.cog.require(interaction)
            if interaction.user.id!=self.user:raise ValueError('본인의 결제 화면에서 이용해주세요.')
            async with self.guard:
                if self.done:raise ValueError('이미 처리한 요청입니다.')
                self.done=True;self.stop();await interaction.response.edit_message(content='원격열람 결제를 취소했습니다.',embed=None,view=None)
        except Exception as error:await explain(interaction,error)
