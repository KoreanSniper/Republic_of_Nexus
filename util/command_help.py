"""실제 명령 목록을 페이지별 권한·사용법·인자 도움말로 표시한다."""

import math

import discord

from util.command_guide import leaf_commands,command_entry
from util.embed import create_embed


def help_embed(entries,page=0):
    """Embed 길이 제한 안에서 명령 설명과 사용법을 표시한다."""
    pages=max(1,math.ceil(len(entries)/5));page=max(0,min(page,pages-1))
    embed=create_embed('📚 명령어 사용 안내',f'<필수 인자> · [선택 인자]\n관리 명령은 관리자 권한이 필요합니다.\n{page+1}/{pages}페이지')
    for entry in entries[page*5:page*5+5]:
        text=entry['description']+'\n권한: '+entry['permission']+'\n사용: `'+entry['usage']+'`'
        for name,description in entry['parameters']:text+=f'\n• **{name}**: {description}'
        embed.add_field(name=entry['name'],value=text[:1024],inline=False)
    return embed


class CommandHelp(discord.ui.View):
    """명령어 도움말을 요청자만 페이지 이동하도록 제공한다."""

    def __init__(self,user,entries):
        """조회 대상 목록과 사용자 번호를 보관한다."""
        super().__init__(timeout=300);self.user,self.entries,self.page=user,entries,0

    async def interaction_check(self,interaction):
        """다른 사용자의 도움말 화면 조작을 막는다."""
        if interaction.user.id==self.user:return True
        await interaction.response.send_message('본인의 도움말 화면에서 이용해주세요.',ephemeral=True);return False

    @discord.ui.button(label='이전',style=discord.ButtonStyle.secondary)
    async def previous(self,interaction:discord.Interaction,button:discord.ui.Button):
        """이전 다섯 명령을 표시한다."""
        self.page=max(0,self.page-1);await interaction.response.edit_message(embed=help_embed(self.entries,self.page),view=self)

    @discord.ui.button(label='다음',style=discord.ButtonStyle.secondary)
    async def following(self,interaction:discord.Interaction,button:discord.ui.Button):
        """다음 다섯 명령을 표시한다."""
        self.page=min(max(0,math.ceil(len(self.entries)/5)-1),self.page+1)
        await interaction.response.edit_message(embed=help_embed(self.entries,self.page),view=self)


async def send_help(bot,interaction,name=None):
    """특정 명령 검색 또는 실제 등록 명령의 전체 도움말을 비공개로 보낸다."""
    entries=[command_entry(command) for command in leaf_commands(bot.tree,bot.target_guild)]
    if name:
        query=name.strip().removeprefix('/')
        exact=[entry for entry in entries if entry['name']==query]
        entries=exact or [entry for entry in entries if query.casefold() in entry['name'].casefold()]
        if not entries:raise ValueError('등록된 명령어를 찾을 수 없습니다. 이름을 확인해주세요.')
    await interaction.response.send_message(embed=help_embed(entries),view=CommandHelp(interaction.user.id,entries),ephemeral=True)
