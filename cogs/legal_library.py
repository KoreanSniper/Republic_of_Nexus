"""헌법 아래 요약 규칙과 법률별 영구 페이지 스레드를 게시한다."""

import asyncio
import logging

import discord
from discord.ext import commands

from util.db_setup import db
from util.embed import create_embed
from util.legal_documents import split_text

LOGGER = logging.getLogger(__name__)


def document_embed(key, page=0):
    """현재 DB 원문에서 요청 페이지와 버전 정보를 표시한다."""
    row = db.execute('SELECT * FROM legal_documents WHERE key=?', (key,)).fetchone()
    if row is None:
        raise ValueError('해당 법률을 찾을 수 없습니다.')
    pages = split_text(row['content'])
    page = max(0, min(page, len(pages) - 1))
    embed = create_embed(row['title'] if key=='user_rules' else '📖 '+row['title'], pages[page], discord.Color.gold())
    embed.set_footer(text=f"Nexus | {page + 1}/{len(pages)} | {row['version']}")
    return embed, len(pages)


class LawPage(discord.ui.DynamicItem[discord.ui.Button], template=r'nexus:law:(?P<key>[a-z_]+):(?P<page>\d+)'):
    """재시작 이후에도 문서 키와 페이지로 작동하는 영구 버튼이다."""

    def __init__(self, key, page, label):
        """문서 식별자와 이동할 페이지를 버튼에 저장한다."""
        self.key, self.page = key, page
        super().__init__(discord.ui.Button(label=label, custom_id=f'nexus:law:{key}:{page}'))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        """기존 메시지 버튼의 식별자로 콜백을 복구한다."""
        return cls(match['key'], int(match['page']), item.label)

    async def callback(self, interaction):
        """법률 조회만 처리하고 멘션이나 서버 권한 변경은 하지 않는다."""
        if interaction.guild_id != interaction.client.target_guild.id:
            return
        embed, total = document_embed(self.key, self.page)
        page = max(0, min(self.page, total - 1))
        await interaction.response.edit_message(embed=embed, view=law_view(self.key, page, total))


def law_view(key, page, total):
    """최대 네 개의 탐색 버튼으로 법률 전체를 열람하게 한다."""
    view = discord.ui.View(timeout=None)
    if key=='user_rules':
        from cogs.legal_adjudication import MyCasesButton
        view.add_item(MyCasesButton())
    if total==1:
        return view
    for target, label in [(0, '처음'), ((page - 1) % total, '이전'), ((page + 1) % total, '다음'), (total - 1, '마지막')]:
        # 같은 목표 페이지의 custom_id 중복을 피한다.
        if any(child.custom_id == f'nexus:law:{key}:{target}' for child in view.children):
            continue
        view.add_item(LawPage(key, target, label))
    return view


class LegalLibrary(commands.Cog):
    """기존 헌법 메시지를 부모로 사용하고 저장한 게시물 ID를 재사용한다."""

    def __init__(self, bot):
        """동시 READY 이벤트의 중복 생성을 잠금으로 방지한다."""
        self.bot, self.lock = bot, asyncio.Lock()

    async def publish_document(self, channel, key):
        """기존 문서 메시지를 수정하고 실제 삭제된 경우에만 다시 게시한다."""
        row = db.execute('SELECT * FROM legal_publications WHERE key=?', (key,)).fetchone()
        embed, total = document_embed(key)
        message = None
        if row and row['channel_id'] == channel.id and row['message_id']:
            try:
                message = await channel.fetch_message(row['message_id'])
            except discord.NotFound:
                pass
        if message is None:
            # 전송 성공 직후 재시작되어 ID 저장이 누락된 경우도 복구한다.
            async for candidate in channel.history(limit=100):
                if candidate.author.id == self.bot.user.id and candidate.embeds and candidate.embeds[0].title == embed.title:
                    message = candidate
                    break
        view = law_view(key, 0, total)
        if message:
            await message.edit(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        else:
            message = await channel.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        with db:
            db.execute('''INSERT INTO legal_publications(key,channel_id,message_id) VALUES (?,?,?)
                ON CONFLICT(key) DO UPDATE SET channel_id=excluded.channel_id,message_id=excluded.message_id''',
                       (key, channel.id, message.id))
        return message

    async def publish(self, channel, constitution_message):
        """헌법 바로 아래 요약 규칙을 게시하고 일반 법률 여섯 개를 스레드로 연결한다."""
        async with self.lock:
            await self.publish_document(channel, 'user_rules')
            if not isinstance(channel, discord.TextChannel):
                LOGGER.warning('법률 스레드는 텍스트 규칙 채널이 필요합니다.')
                return
            for row in db.execute("SELECT * FROM legal_documents WHERE key NOT IN ('constitution','supplement','user_rules') ORDER BY rowid").fetchall():
                try:
                    saved = db.execute('SELECT * FROM legal_publications WHERE key=?', (row['key'],)).fetchone()
                    thread = None
                    if saved and saved['thread_id']:
                        try:
                            thread = self.bot.get_channel(saved['thread_id']) or await self.bot.fetch_channel(saved['thread_id'])
                        except discord.NotFound:
                            pass
                    if thread is None:
                        # 메시지당 스레드는 하나이므로 각 법률의 안내 메시지를 별도 부모로 사용한다.
                        index_title = '📚 ' + row['title']
                        parent = None
                        async for candidate in channel.history(limit=100):
                            if candidate.author.id == self.bot.user.id and candidate.embeds and candidate.embeds[0].title == index_title:
                                parent = candidate
                                break
                        if parent is None:
                            parent = await channel.send(embed=create_embed(index_title, '아래 스레드에서 법률 전문을 확인하세요.'))
                        thread = parent.thread
                        if thread is None:
                            try:
                                thread = await self.bot.fetch_channel(parent.id)
                            except discord.NotFound:
                                thread = await parent.create_thread(name=row['title'], auto_archive_duration=10080)
                        with db:
                            db.execute('''INSERT INTO legal_publications(key,thread_id) VALUES (?,?)
                                ON CONFLICT(key) DO UPDATE SET thread_id=excluded.thread_id''', (row['key'], thread.id))
                    if thread.archived:
                        await thread.edit(archived=False)
                    await self.publish_document(thread, row['key'])
                except discord.HTTPException:
                    LOGGER.exception('법률 스레드 연결 실패: %s', row['key'])


async def setup(bot):
    """슬래시 명령 추가 없이 법률 게시와 영구 탐색 버튼을 연결한다."""
    bot.add_dynamic_items(LawPage)
    await bot.add_cog(LegalLibrary(bot))
