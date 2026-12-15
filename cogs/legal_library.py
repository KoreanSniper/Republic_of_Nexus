"""헌법 아래 요약 규칙과 법률별 영구 페이지 스레드를 게시한다."""

import asyncio
import logging

import discord
from discord.ext import commands

from util.db_setup import db
from util.embed import create_embed
from util.legal_documents import split_text
from util.persistent_messages import find_existing_message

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
        tutorial=interaction.client.get_cog('Tutorial')
        if tutorial and self.key=='user_rules':tutorial.service.mark(interaction.user.id,'rules_seen')


def law_view(key, page, total):
    """최대 네 개의 탐색 버튼으로 법률 전체를 열람하게 한다."""
    view = discord.ui.View(timeout=None)
    if total==1:
        return view
    for target, label in [(0, '처음'), ((page - 1) % total, '이전'), ((page + 1) % total, '다음'), (total - 1, '마지막')]:
        # 같은 목표 페이지의 custom_id 중복을 피한다.
        if any(child.custom_id == f'nexus:law:{key}:{target}' for child in view.children):
            continue
        view.add_item(LawPage(key, target, label))
    return view


class LegalLibrary(commands.Cog):
    """요약 규칙을 연결하고 예전 법률 스레드를 통합 페이지 방식으로 안내한다."""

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
            message = await find_existing_message(channel, self.bot.user.id,
                custom_prefixes=(f'nexus:law:{key}:',), titles=(embed.title,))
        view = law_view(key, 0, total)
        if message:
            if message.author.id != self.bot.user.id:
                raise ValueError('저장된 법률 메시지가 현재 봇의 메시지가 아닙니다.')
            await message.edit(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        else:
            message = await channel.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        with db:
            db.execute('''INSERT INTO legal_publications(key,channel_id,message_id) VALUES (?,?,?)
                ON CONFLICT(key) DO UPDATE SET channel_id=excluded.channel_id,message_id=excluded.message_id''',
                       (key, channel.id, message.id))
        return message

    async def publish(self, channel, constitution_message):
        """요약 규칙을 유지하고 과거 스레드 안내를 통합 페이지 조회로 전환한다."""
        async with self.lock:
            await self.publish_document(channel, 'user_rules')
            command_channels=self.bot.get_cog('CommandChannels')
            if command_channels:
                await command_channels.publish_notice(channel)
            if not isinstance(channel, discord.TextChannel):
                return
            for saved in db.execute('SELECT * FROM legal_publications WHERE thread_id IS NOT NULL').fetchall():
                try:
                    marker=f'legal_thread_retired:{saved["thread_id"]}'
                    if db.execute('SELECT 1 FROM settings WHERE key=?',(marker,)).fetchone():
                        continue
                    thread=self.bot.get_channel(saved['thread_id']) or await self.bot.fetch_channel(saved['thread_id'])
                    if not isinstance(thread,discord.Thread) or thread.parent_id!=channel.id:
                        continue
                    view=discord.ui.View(timeout=None)
                    view.add_item(discord.ui.Button(label='헌법·법률 전체 보기',url=constitution_message.jump_url))
                    await channel.get_partial_message(thread.id).edit(embed=create_embed('📚 법률 조회 안내',
                        '세부 법률은 헌법 메시지의 **이전·다음** 버튼으로 이어서 읽을 수 있습니다.'),view=view)
                    if not thread.archived or not thread.locked:
                        await thread.edit(archived=True,locked=True,reason='법률을 헌법 페이지 탐색으로 통합')
                    with db:
                        db.execute('INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)',(marker,'1'))
                except discord.NotFound:
                    continue
                except discord.HTTPException:
                    LOGGER.exception('기존 법률 스레드 안내 전환 대기: %s',saved['key'])


async def setup(bot):
    """슬래시 명령 추가 없이 법률 게시와 영구 탐색 버튼을 연결한다."""
    bot.add_dynamic_items(LawPage)
    await bot.add_cog(LegalLibrary(bot))
