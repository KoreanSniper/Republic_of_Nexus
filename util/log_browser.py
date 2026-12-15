"""관리자 개인 로그 화면의 스냅샷 페이지 이동과 다중 종류 선택을 제공한다."""

import json
import asyncio

import discord

from util.log_store import KINDS, BITS, LogReader
from util.log_embeds import log_time, log_text


def selected_label(kinds):
    """사용자 선택 종류를 footer용 한 줄로 표시한다."""
    return '종합' if 'all' in kinds else ' · '.join(KINDS[key] for key in KINDS if key in kinds)


def render_log(row):
    """해당하는 필드만 표시하며 원문·변경 내용을 로그 한 건의 길이에 맞춘다."""
    lines = []
    if row.get('actor_id'):
        actor=str(row['actor_id'])
        lines.append(f'실행자: <@{actor}>' if actor.isdecimal() else f'실행자: {log_text(actor,100)}')
    if row.get('target_id'):lines.append(f"대상: `{row['target_id']}`")
    if row.get('channel_id'):lines.append(f"발생 채널: <#{row['channel_id']}>")
    for key,value in json.loads(row['details']).items():
        if value is None or value == [] or value == {} or value == '':continue
        text = json.dumps(value,ensure_ascii=False) if isinstance(value,(dict,list)) else str(value)
        lines.append(f'{key}: {log_text(text,230)}')
    for key,value in json.loads(row['body']).items():
        if value:
            lines.append(f"{'수정 전' if key=='before_content' else '메시지 내용'}: {log_text(value,250)}")
    if row.get('result'):lines.append('처리 결과: '+log_text(row['result'],150))
    return '\n'.join(lines)[:1000] or '기록된 추가 정보가 없습니다.'


class KindSelect(discord.ui.Select):
    """여러 종류를 합집합으로 선택하거나 종합 한 항목으로 전부 조회한다."""

    def __init__(self,panel):
        """현재 종류가 기본 선택된 최대 여덟 항목 메뉴를 만든다."""
        super().__init__(placeholder='조회할 로그 종류를 여러 개 선택하세요',min_values=1,max_values=8,row=3,
            options=[discord.SelectOption(label=label,value=key,default=key in panel.reader.kinds)
                     for key,label in [*KINDS.items(),('all','종합')]])
        self.panel = panel

    async def callback(self,interaction):
        """종류를 바꿀 때만 최신 스냅샷의 첫 페이지를 연다."""
        self.panel.reader.kinds = ['all'] if 'all' in self.values else list(self.values)
        self.panel.reader.refresh();self.panel.index=0
        self.panel.show_select=False
        await self.panel.update(interaction)


class LogButton(discord.ui.Button):
    """기존 비공개 메시지만 수정하는 탐색 버튼이다."""

    def __init__(self,panel,action,label,row,disabled=False):
        """현재 이동 가능 범위를 버튼 상태에 반영한다."""
        super().__init__(label=label,row=row,disabled=disabled,style=discord.ButtonStyle.danger if action=='exit' else discord.ButtonStyle.secondary)
        self.panel,self.action = panel,action

    async def callback(self,interaction):
        """조회 상태만 바꾸며 버튼 조작을 명령 로그로 추가 기록하지 않는다."""
        panel = self.panel
        if self.action == 'exit':
            panel.closed=True;panel.stop()
            panel.cog.views.discard(panel)
        elif self.action == 'refresh':
            panel.reader.refresh()
        elif self.action == 'oldest':panel.index=panel.pages-1
        elif self.action == 'older':panel.index+=1
        elif self.action == 'newer':panel.index-=1
        elif self.action == 'latest':panel.index=0
        elif self.action == 'kinds':panel.show_select=True
        await panel.update(interaction)


class LogView(discord.ui.View):
    """매 조작마다 관리자 자격을 재검사하는 본인 전용 로그 조회 화면이다."""

    def __init__(self,cog,user,kinds):
        """명령 실행 시점의 로그 범위와 개인 열람 상태를 준비한다."""
        super().__init__(timeout=900)
        self.cog,self.user = cog,user
        self.reader=LogReader(cog.db,kinds)
        self.index,self.pages,self.closed,self.show_select,self.message = 0,1,False,True,None
        self.revoked=False
        self.lock=asyncio.Lock()

    async def interaction_check(self,interaction):
        """다른 사용자는 거부하고 본인은 최신 서버 멤버 권한을 확인한다."""
        if interaction.user.id != self.user:
            await interaction.response.send_message('명령어를 실행한 관리자만 조작할 수 있습니다.',ephemeral=True)
            return False
        await interaction.response.defer(ephemeral=True)
        try:
            await self.cog.require_admin(interaction)
        except (ValueError,discord.HTTPException):
            self.closed=True;self.revoked=True;self.stop()
            self.cog.views.discard(self)
            for item in self.children:item.disabled=True
            await interaction.edit_original_response(content='관리자 권한을 확인할 수 없어 로그 열람을 종료했습니다.',embed=None,view=self)
            return False
        return not self.closed

    async def revoke(self):
        """관리자 권한이 없어지면 기존 메시지에서 로그 본문을 제거한다."""
        async with self.lock:
            self.closed=True;self.revoked=True;self.stop();self.cog.views.discard(self)
            for item in self.children:item.disabled=True
            if self.message:
                try:await self.message.edit(content='관리자 권한이 변경되어 로그 열람을 종료했습니다.',embed=None,view=self)
                except discord.HTTPException:pass

    def render(self):
        """최신 페이지를 1로 표시하되 오래된 방향의 탐색 의미를 유지한다."""
        rows,self.index,self.pages,total=self.reader.page(self.index)
        embed=discord.Embed(title='📚 관리자 로그 열람',color=0x5865F2)
        if not rows:embed.description='선택한 종류의 로그가 존재하지 않습니다.'
        for row in rows:
            kinds=' · '.join(name for key,name in KINDS.items() if row['categories'] & BITS[key])
            embed.add_field(name=f"#{row['id']:06d} · {kinds} · {log_time(row['occurred_at'])}"[:256],value=render_log(row),inline=False)
        embed.set_footer(text=f'{self.index+1}/{self.pages}페이지 · 전체 {total:,}건 · {selected_label(self.reader.kinds)}'+(' · 열람 종료' if self.closed else ''))
        self.clear_items()
        for action,label,row,disabled in [('oldest','처음으로',0,self.index>=self.pages-1),('older','이전',0,self.index>=self.pages-1),
            ('newer','다음',1,self.index==0),('latest','최근으로',1,self.index==0),
            ('refresh','새로고침',2,False),('kinds','종류 변경',2,False),('exit','종료',2,False)]:
            self.add_item(LogButton(self,action,label,row,disabled or self.closed))
        if self.show_select:
            select=KindSelect(self);select.disabled=self.closed;self.add_item(select)
        return embed

    async def update(self,interaction):
        """새 메시지를 보내지 않고 현재 비공개 응답만 갱신한다."""
        async with self.lock:
            if self.revoked:
                await interaction.edit_original_response(content='관리자 권한이 변경되어 로그 열람을 종료했습니다.',embed=None,view=self)
                return
            await interaction.edit_original_response(embed=self.render(),view=self,allowed_mentions=discord.AllowedMentions.none())

    async def on_timeout(self):
        """열람 시간이 지나면 모든 버튼을 비활성화한다."""
        self.closed=True
        self.cog.views.discard(self)
        for item in self.children:item.disabled=True
        if self.message:
            try:await self.message.edit(view=self)
            except discord.HTTPException:pass

    async def on_error(self,interaction,error,item):
        """개발 오류는 콘솔에 남기고 관리자는 간결한 실패 안내만 받는다."""
        import logging
        logging.getLogger(__name__).error('로그 조회 화면 처리 실패',exc_info=(type(error),error,error.__traceback__))
        if interaction.response.is_done():await interaction.followup.send('로그를 조회하지 못했습니다. 잠시 후 다시 시도해주세요.',ephemeral=True)
        else:await interaction.response.send_message('로그를 조회하지 못했습니다. 잠시 후 다시 시도해주세요.',ephemeral=True)
