import sqlite3
import logging

from util.db_utils import *
from util.embed import *
from util.db_setup import *

LOGGER = logging.getLogger(__name__)

def rules_pages(cursor):
    """DB 규칙을 보존하고 긴 본문만 디스코드 제한 이내의 표시 페이지로 나눈다."""
    pages=[]
    for row in sorted(select_data(cursor,'rules'),key=lambda row:row['page']):
        body=str(row['content'] or '내용이 없습니다.');chunk='';units=0
        for char in body:
            size=2 if ord(char)>0xffff else 1
            if units+size>3500:
                pages.append((str(row['title'])[:128],chunk));chunk='';units=0
            chunk+=char;units+=size
        if chunk:pages.append((str(row['title'])[:128],chunk))
    return pages

def create_rules_embed(cursor, page: int = 1):
    """
    데이터베이스에서 규칙을 불러와 임베드를 생성한다.
    cursor: 데이터베이스 커서
    page: 표시할 규칙 페이지 번호 (기본값: 1)
    반환값: (Embed 객체, 국장 첨부파일) 튜플 또는 None
    """
    pages=rules_pages(cursor)
    if not pages:
        return None
    page=max(1,min(page if type(page) is int else 1,len(pages)))
    title,content=pages[page-1]
    total_pages=len(pages)

    embed = create_embed(
        title=title,
        description=content,
        color=discord.Color.gold()
    )

    embed.set_footer(
        text=f"Nexus 제1공화국 | {page}/{total_pages}"
    )
    leader = discord.File(
            "asset/coat_of_arms.png",
            filename="leader.png"
        )


    embed.set_thumbnail(url="attachment://leader.png")
    return embed, leader


class RulesView(discord.ui.View):
    """재시작 후에도 표시 페이지를 읽어 헌법과 세부 법률을 넘기는 영구 버튼이다."""

    def __init__(self, cursor, page: int = 1):
        """기존 규칙 DB 커서와 영구 페이지 버튼을 초기화한다."""
        super().__init__(timeout=None)
        self.cursor = cursor
        self.page = page

    async def change_page(self, interaction: discord.Interaction, direction: int):
        """클릭을 먼저 확인한 뒤 표시 페이지를 기준으로 규칙 임베드를 갱신한다."""
        try:
            await interaction.response.defer()
        except discord.NotFound as error:
            if error.code==10062:
                LOGGER.debug('이미 만료된 규칙 페이지 클릭을 무시합니다.')
                return
            raise
        pages=list(range(1,len(rules_pages(self.cursor))+1))
        if not pages:
            await interaction.followup.send("등록된 규칙이 없습니다.", ephemeral=True)
            return

        # 메시지에 표시된 페이지를 읽어 재시작 후에도 이어서 넘깁니다.
        current_page = self.page
        if interaction.message and interaction.message.embeds:
            footer = interaction.message.embeds[0].footer.text or ""
            try:
                current_page = int(footer.rsplit("|", 1)[-1].split("/", 1)[0].strip())
            except ValueError:
                pass

        if direction == 2:
            self.page=pages[-1]
        elif direction == 0 or current_page not in pages:
            self.page = pages[0]
        else:
            index = pages.index(current_page)
            self.page = pages[(index + direction) % len(pages)]

        result = create_rules_embed(self.cursor, self.page)
        if result is None:
            await interaction.followup.send("해당 규칙을 찾을 수 없습니다.", ephemeral=True)
            return
        embed, leader = result
        try:
            kwargs={'embed':embed,'view':self}
            if not interaction.message or not any(item.filename=='leader.png' for item in getattr(interaction.message,'attachments',())):
                kwargs['attachments']=[leader]
            await interaction.edit_original_response(**kwargs)
            client=getattr(interaction,'client',None)
            tutorial=client.get_cog('Tutorial') if client else None
            if tutorial:tutorial.service.mark(interaction.user.id,'rules_seen')
        except discord.NotFound as error:
            if error.code not in (10008,10015,10062):
                raise
            LOGGER.debug('삭제된 메시지 또는 만료된 규칙 페이지 요청입니다: %s',error.code)
        finally:
            leader.close()

    @discord.ui.button(
        label="이전", style=discord.ButtonStyle.secondary, custom_id="nexus:rules:previous"
    )
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        """직전 규칙 페이지로 이동한다."""
        await self.change_page(interaction, -1)

    @discord.ui.button(
        label="처음으로", style=discord.ButtonStyle.secondary, custom_id="nexus:rules:first"
    )
    async def first_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        """규칙의 첫 페이지로 이동한다."""
        await self.change_page(interaction, 0)

    @discord.ui.button(label="마지막",style=discord.ButtonStyle.secondary,custom_id="nexus:rules:last")
    async def last_page(self,interaction:discord.Interaction,button:discord.ui.Button):
        """규칙의 마지막 표시 페이지로 바로 이동한다."""
        await self.change_page(interaction,2)
        
    @discord.ui.button(
        label="다음", style=discord.ButtonStyle.primary, custom_id="nexus:rules:next"
    )
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        """다음 규칙 페이지로 이동한다."""
        await self.change_page(interaction, 1)


