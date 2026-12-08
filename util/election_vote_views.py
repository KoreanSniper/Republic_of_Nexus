"""선택 내용을 공개 ID에 넣지 않는 재시작 가능한 투표 버튼을 정의한다."""

import discord


class PublicVoteItem(discord.ui.DynamicItem[discord.ui.Button],template=r'nexus:vote:open:(?P<election>\d+):(?P<round>\d+)'):
    """공개 투표함에는 선거·회차만 담고 유권자 선택은 담지 않는다."""

    def __init__(self,election,number,label='비밀투표',disabled=False,row=None):
        """공개 패널 버튼의 선거와 회차를 고정한다."""
        self.election,self.number=election,number
        super().__init__(discord.ui.Button(label=label,style=discord.ButtonStyle.primary,disabled=disabled,row=row,custom_id=f'nexus:vote:open:{election}:{number}'))

    @classmethod
    async def from_custom_id(cls,interaction,item,match):
        """재시작 후 공개 버튼을 DB 선거 번호로 다시 연결한다."""
        return cls(int(match['election']),int(match['round']),item.label)

    async def callback(self,interaction):
        """개인 후보 화면만 열고 공개 메시지를 편집하지 않는다."""
        cog=interaction.client.get_cog('ElectionVoting')
        try:
            await cog.open_ballot(interaction,self.election,self.number)
        except Exception as error:
            await cog.private_error(interaction,error)


class BrowseVoteItem(discord.ui.DynamicItem[discord.ui.Button],template=r'nexus:vote:browse:(?P<session>[0-9a-f]{32}):(?P<page>\d+):(?P<action>prev|next|pick[0-3]|yes|no|back|full[0-3]-\d+)'):
    """본인 전용 열람 세션과 고정 페이지 위치로 후보 화면을 연결한다."""

    def __init__(self,session,page,action,label,style=discord.ButtonStyle.secondary,disabled=False,row=None):
        """이전 화면의 버튼도 화면에 표시됐던 후보 위치를 유지한다."""
        self.session,self.page,self.action=session,page,action
        super().__init__(discord.ui.Button(label=label,style=style,disabled=disabled,row=row,custom_id=f'nexus:vote:browse:{session}:{page}:{action}'))

    @classmethod
    async def from_custom_id(cls,interaction,item,match):
        """프로세스 메모리 없이 비공개 후보 화면을 복원한다."""
        return cls(match['session'],int(match['page']),match['action'],item.label,item.style)

    async def callback(self,interaction):
        """실제 후보 선택은 본인·기간 검사 후 새 확인 초안으로만 저장한다."""
        cog=interaction.client.get_cog('ElectionVoting')
        try:
            await cog.browse(interaction,self.session,self.page,self.action)
        except Exception as error:
            await cog.private_error(interaction,error)


class DraftVoteItem(discord.ui.DynamicItem[discord.ui.Button],template=r'nexus:vote:confirm:(?P<draft>[0-9a-f]{32}):(?P<action>yes|no)'):
    """공개 로그·버튼 ID에 후보 번호를 담지 않는 최종 확인 버튼이다."""

    def __init__(self,draft,confirm):
        """무작위 확인 토큰만 저장하고 선택 내용은 개인 DB 초안에서 확인한다."""
        self.draft,self.confirm=draft,confirm
        super().__init__(discord.ui.Button(label='최종 투표 확인' if confirm else '취소',style=discord.ButtonStyle.success if confirm else discord.ButtonStyle.secondary,custom_id=f'nexus:vote:confirm:{draft}:{"yes" if confirm else "no"}'))

    @classmethod
    async def from_custom_id(cls,interaction,item,match):
        """이전에 열린 비공개 확인 버튼도 재시작 뒤 안전하게 복구한다."""
        return cls(match['draft'],match['action']=='yes')

    async def callback(self,interaction):
        """최종 확인·취소를 처리하며 예외에 선택 내용을 노출하지 않는다."""
        cog=interaction.client.get_cog('ElectionVoting')
        try:
            await cog.finish(interaction,self.draft,self.confirm)
        except Exception as error:
            await cog.private_error(interaction,error)
