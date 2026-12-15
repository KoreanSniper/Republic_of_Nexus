"""입국 시민의 실제 활동을 안내하고 재시작 가능한 개인 튜토리얼을 제공한다."""

import asyncio
import json
import logging
import time

import discord
from discord.ext import commands

from util.db_setup import db
from util.config_values import nex_value
from util.embed import create_embed
from util.moderation import transaction
from util.persistent_messages import find_existing_message
from util.tutorial import TutorialService, TITLES, deny, migrate_tutorial

LOGGER = logging.getLogger(__name__)
WELCOME_FOOTER = '이 채널에는 "시작"을 제외한 메시지는 자동으로 삭제됩니다.'


def welcome_embed(config):
    """요청한 제목·설명·안내 필드로 현재 공화국 환영 화면을 만든다."""
    embed = create_embed(f"{config.get('NATION_NAME', 'Nexus')} 제{config.get('REPUBLIC_NUMBER', '1')} 공화국에 오신것을 환영합니다!",
                         'Nexus에서의 생활을 시작하기 전 기본적인 이용 방법에 대해 안내해드리겠습니다.')
    embed.add_field(name='튜토리얼을 통해 기본적인 노동 방법, 기능 설명들을 전수받을수 있습니다',
                    value='채팅창에 "시작"을 입력해 튜토리얼을 시작해주세요!', inline=False)
    embed.set_footer(text=WELCOME_FOOTER)
    return embed


class TutorialButton(discord.ui.DynamicItem[discord.ui.Button],
                     template=r'nexus:tutorial:(?P<user>\d+):(?P<session>[a-f0-9]{32}):(?P<page>\d+):(?P<action>previous|next|exit)'):
    """사용자·회차·표시 페이지를 검증하는 영구 탐색 버튼이다."""

    def __init__(self, user, session, page, action, disabled=False):
        """이전·다음·종료 버튼에 사용자별 판본을 넣는다."""
        self.user, self.session, self.page, self.action = user, session, page, action
        super().__init__(discord.ui.Button(label={'previous': '이전', 'next': '다음', 'exit': '종료'}[action],
            custom_id=f'nexus:tutorial:{user}:{session}:{page}:{action}', disabled=disabled,
            style=discord.ButtonStyle.danger if action == 'exit' else
                  discord.ButtonStyle.primary if action == 'next' else discord.ButtonStyle.secondary))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        """재시작 후에도 DB 진행과 대조할 버튼 정보를 복구한다."""
        return cls(int(match['user']), match['session'], int(match['page']), match['action'])

    async def callback(self, interaction):
        """본인 화면만 조작하고 실제 단계 완료를 확인하여 진행한다."""
        cog = interaction.client.get_cog('Tutorial')
        if not cog or interaction.user.id != self.user:
            await interaction.response.send_message('본인의 튜토리얼 화면을 이용해주세요.', ephemeral=True)
            return
        await interaction.response.defer()
        try:
            async with cog.lock:
                row = cog.service.get(self.user)
                if not row or row['message_id'] != interaction.message.id:
                    raise ValueError('채널에 시작을 입력해 현재 튜토리얼을 이어가주세요.')
                row = cog.service.navigate(self.user, self.action, self.session, self.page)
                if self.action == 'exit':
                    if not row['completed_count']:
                        raise ValueError('최초 튜토리얼을 완료한 뒤 종료할 수 있습니다.')
                    try:
                        await interaction.message.delete()
                    except discord.NotFound:
                        pass
                    cog.service.dismiss(self.user, self.session, interaction.message.id)
                    return
                await interaction.edit_original_response(embed=cog.page_embed(row), view=cog.view(row),
                                                         allowed_mentions=discord.AllowedMentions.none())
        except ValueError as error:
            await interaction.followup.send(str(error), ephemeral=True)
        except Exception:
            LOGGER.exception('튜토리얼 진행 실패')
            await interaction.followup.send('진행을 저장하지 못했습니다. 잠시 후 다시 눌러주세요.', ephemeral=True)


class Tutorial(commands.Cog):
    """튜토리얼 전용 채널·안내·개인 진행·다른 기능 제한을 연결한다."""

    def __init__(self, bot):
        """운영 DB 연결을 재사용하고 공용 안내 교체를 직렬화한다."""
        self.bot, self.service, self.lock = bot, TutorialService(db), asyncio.Lock()

    @property
    def channel_id(self):
        """분할 공개 설정에서 튜토리얼 채널 ID를 읽는다."""
        return int(self.bot.public_config.get('TUTORIAL_CHANNEL_ID') or 0)

    async def cog_load(self):
        """데이터 보존형 스키마와 영구 개인 탐색 버튼을 연결한다."""
        migrate_tutorial(db)
        self.bot.add_dynamic_items(TutorialButton)

    def cog_unload(self):
        """진행은 보존하고 현재 프로세스의 버튼 등록만 해제한다."""
        self.bot.remove_dynamic_items(TutorialButton)

    @commands.Cog.listener()
    async def on_ready(self):
        """재시작 시 기존 환영 안내를 찾아 수정하며 개인 진행은 그대로 유지한다."""
        if not self.channel_id:
            return
        try:
            async with self.lock:
                channel = self.bot.get_channel(self.channel_id) or await self.bot.fetch_channel(self.channel_id)
                await self.welcome(channel)
                await self.refresh_completed(channel)
        except Exception:
            LOGGER.exception('튜토리얼 안내 연결 실패')

    async def refresh_completed(self, channel):
        """기존 완료 메시지도 재생성하지 않고 종료 버튼만 활성화해 연결한다."""
        rows = db.execute('''SELECT * FROM tutorial_progress WHERE active=0 AND completed_count>0
            AND channel_id=? AND message_id IS NOT NULL''', (channel.id,)).fetchall()
        for saved in rows:
            row = dict(saved)
            try:
                message = await channel.fetch_message(row['message_id'])
                if message.author.id == self.bot.user.id:
                    await message.edit(view=self.view(row))
            except discord.NotFound:
                self.service.dismiss(row['user_id'], row['session_id'], row['message_id'])
            except discord.HTTPException:
                LOGGER.exception('기존 튜토리얼 완료 화면 연결 실패: %s', row['user_id'])

    async def welcome(self, channel, replace=False):
        """평상시 기존 안내를 재사용하고 시작 요청 때만 기존 안내를 지워 맨 아래 게시한다."""
        setting = db.execute("SELECT value FROM settings WHERE key='tutorial_welcome_message'").fetchone()
        message = None
        if setting:
            try:
                message = await channel.fetch_message(int(setting[0]))
            except (discord.NotFound, ValueError, TypeError):
                pass
        if message is None:
            message = await find_existing_message(channel, self.bot.user.id, footers=(WELCOME_FOOTER,))
        if message and message.author.id != self.bot.user.id:
            raise ValueError('환영 안내가 현재 봇의 메시지가 아닙니다.')
        if message and replace:
            try:
                await message.delete()
            except discord.NotFound:
                pass
            message = None
        embed = welcome_embed(self.bot.public_config)
        if message:
            await message.edit(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        else:
            message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        with transaction(db) as cursor:
            cursor.execute("INSERT INTO settings(key,value) VALUES ('tutorial_welcome_message',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(message.id),))

    def link(self, key):
        """미설정 채널에 잘못된 링크를 만들지 않고 목적지를 안내한다."""
        value = str(self.bot.public_config.get(key) or '')
        return f'<#{value}>' if value.isdigit() else '관리자에게 채널 설정을 확인해주세요'

    def plaza(self, origin):
        """등록 지역 카테고리에 속한 광장을 우선하고 명시한 광장 설정을 사용한다."""
        explicit = str(self.bot.public_config.get(f'TUTORIAL_PLAZA_CHANNEL_{origin}_ID') or '')
        if explicit.isdigit():
            return int(explicit)
        guild = self.bot.get_guild(self.bot.target_guild.id)
        region = db.execute('SELECT category_id FROM departments WHERE id=?', (origin,)).fetchone()
        if guild and region:
            category = guild.get_channel(region['category_id']) if region['category_id'] else None
            if category is None:
                terminal_id = str(self.bot.public_config.get(f'TERMINAL_CHANNEL_{origin}_ID') or '')
                terminal = guild.get_channel(int(terminal_id)) if terminal_id.isdigit() else None
                category = getattr(terminal, 'category', None)
            if category:
                for channel in category.text_channels:
                    if '광장' in channel.name:
                        return channel.id
        return None

    def page_embed(self, row):
        """실제 채널과 목적지를 넣어 현재 읽는 단계 및 완료 여부를 표시한다."""
        origin, destination, page = row['origin'], row['destination'], row['page']
        if not row['active']:
            description = ('튜토리얼을 완료했습니다! 최초 완료 보상을 받았다면 계좌 내역에서 확인할 수 있습니다.\n'
                           '이제 Nexus의 모든 기능을 자유롭게 이용해보세요.' if row['stage'] == 10 else '튜토리얼을 종료했습니다. 채팅창에 시작을 입력하면 다시 체험할 수 있습니다.')
            embed = create_embed('🎉 Nexus 생활을 시작해보세요!', description, discord.Color.green())
        else:
            quest = db.execute('''SELECT q.definition FROM citizen_quests r JOIN regional_quests q ON q.id=r.quest_id
                WHERE r.id=? AND r.user_id=?''', (row['quest_run'], row['user_id'])).fetchone() if row['quest_run'] else None
            definition = json.loads(quest[0]) if quest else {}
            plaza = self.plaza(origin)
            descriptions = [
                f"{self.link('RULES_CHANNEL_ID')}에서 헌법과 유저용 규칙을 읽어주세요.\n**이전·다음 등 규칙 페이지 버튼을 눌러 확인한 뒤** 이 화면의 다음을 눌러주세요.",
                f"{self.link('COMMAND_ONLY_CHANNEL_ID')}에서 **/출석체크** 또는 **/출첵**을 실행해주세요.\n이미 오늘 출석했다면 다음으로 넘어갈 수 있습니다.",
                f"{self.link('COMMAND_ONLY_CHANNEL_ID')}에서 **/일하기**를 실행하세요.\n버튼을 50번 눌러 첫 소득을 벌어보세요! 첫 클릭 후 10분 안에 완료해야 합니다.\n이미 일하기를 마쳐 6시간 대기 중이라면 다음으로 넘어갈 수 있습니다.",
                f"{self.link(f'STATE_SHOP_CHANNEL_{origin}_ID')}에서 **고정상품·지역한정상품** 등의 분류를 선택해 구경하세요.\n이번 단계에서는 구매하지 않고 어떤 상품이 있는지 알아봅니다.",
                f"{self.link(f'QUEST_CHANNEL_{origin}_ID')}의 게시글에서 **지역 퀘스트**를 눌러 의뢰를 선택하고 수락하세요.\n튜토리얼에서는 비행기로 방문하거나 편지를 전달하는 의뢰 중 하나를 선택합니다.",
                f"선택한 의뢰: **{discord.utils.escape_markdown(definition.get('name', '의뢰'))}**\n{self.link(f'TERMINAL_CHANNEL_{destination}_ID')}에서 **비행기**를 선택하고 이동·확인을 누르세요.\n해당 이동에 필요한 요금은 전용 교통비로 지원됩니다. 도착한 뒤 다음을 눌러주세요.",
                f"{self.link(f'QUEST_CHANNEL_{destination}_ID')}에서 **내 퀘스트**를 열고 선택한 의뢰의 **편지 전달** 또는 **완료·보상 받기**를 눌러주세요.\n선택한 의뢰를 실제로 완료해야 다음으로 진행됩니다.",
                f"{self.link(f'TERMINAL_CHANNEL_{origin}_ID')}에서 **비행기**를 선택해 처음 지역으로 돌아오세요.\n돌아오는 요금도 전용 교통비로 지원됩니다. 도착한 뒤 다음을 눌러주세요.",
                (f'<#{plaza}>' if plaza else '처음 지역의 광장') + '으로 가서 주민들에게 인사해주세요!\n광장에 직접 메시지를 보낸 뒤 다음을 눌러주세요.',
                '**📈 주식** — 주식을 사고팔고 차트와 보유 현황을 확인합니다. 실제 화폐와 교환할 수 없습니다.\n\n'
                '**📮 우편** — 우편함에서 안내와 다른 시민의 메시지를 확인합니다.\n\n'
                '**🗳️ 선거** — 선거 일정에 맞춰 후보자와 공약을 살펴보고 참여합니다.\n\n'
                '**📝 민원·신고** — 문의나 신고를 전용 창구로 접수합니다.\n\n'
                '**🎉 이벤트** — 관리자가 여는 이벤트를 확인하고 참가합니다.\n\n'
                '**✊ 혁명** — 서버 내 가상의 정치 콘텐츠에 참여할 수 있습니다.\n\n이 단계는 설명만 읽고 다음을 눌러주세요.',
                f"**모든 기본 안내를 마쳤습니다!**\n다음을 누르면 최초 1회 **{nex_value('tutorial.completion_reward',100):,} Nex** 완료 보상을 받습니다.\n다시 체험할 때는 완료 보상이 중복 지급되지 않습니다."
            ]
            embed = create_embed(f'📚 {page + 1}. {TITLES[page]}', descriptions[page], discord.Color.blurple())
        embed.set_author(name='Nexus 생활 튜토리얼')
        embed.set_footer(text=f'{page + 1}/{len(TITLES)} · 진행 {row["stage"] + 1}/{len(TITLES)} · 본인 전용 버튼')
        if row['active'] and page == 9:
            self.service.mark(row['user_id'], 'extras_seen')
        return embed

    def view(self, row):
        """첫 완료 전 종료 버튼을 숨기고 각 사용자에게 영구 탐색을 연결한다."""
        view = discord.ui.View(timeout=None)
        for action in ('previous', 'next'):
            view.add_item(TutorialButton(row['user_id'], row['session_id'], row['page'], action,
                disabled=not row['active'] or (action == 'previous' and row['page'] == 0)))
        if row['completed_count']:
            view.add_item(TutorialButton(row['user_id'], row['session_id'], row['page'], 'exit'))
        return view

    async def show(self, message):
        """시작 요청을 기존 개인 진행 메시지에 연결하고 환영 안내를 아래로 옮긴다."""
        async with self.lock:
            row = self.service.start(message.author.id)
            panel = None
            if row['channel_id'] == message.channel.id and row['message_id']:
                try:
                    panel = await message.channel.fetch_message(row['message_id'])
                except discord.NotFound:
                    pass
            if panel is None:
                panel = await find_existing_message(message.channel, self.bot.user.id,
                    custom_prefixes=(f'nexus:tutorial:{message.author.id}:{row["session_id"]}:',))
            if panel:
                if panel.author.id != self.bot.user.id:
                    raise ValueError('튜토리얼 메시지 연결을 관리자에게 확인해주세요.')
                await panel.edit(embed=self.page_embed(row), view=self.view(row), allowed_mentions=discord.AllowedMentions.none())
            else:
                panel = await message.channel.send(content=f'<@{message.author.id}>', embed=self.page_embed(row),
                    view=self.view(row), allowed_mentions=discord.AllowedMentions.none())
            self.service.bind(row['user_id'], message.channel.id, panel.id)
            await self.welcome(message.channel, replace=True)

    @commands.Cog.listener()
    async def on_message(self, message):
        """지정 채널에서 시작만 받아 진행을 열고 나머지 사용자 메시지는 삭제한다."""
        if not message.guild or message.guild.id != self.bot.target_guild.id or message.channel.id != self.channel_id:
            return
        if message.author.id == self.bot.user.id:
            return
        if message.author.bot or message.webhook_id or message.content.strip() != '시작' or message.attachments:
            await self.remove(message)
            return
        try:
            await self.show(message)
        except ValueError as error:
            await message.channel.send(str(error), delete_after=15, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            LOGGER.exception('튜토리얼 시작 실패')

    async def remove(self, message):
        """삭제 경합은 무시하고 실제 권한 실패는 운영 로그에 남긴다."""
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            LOGGER.exception('튜토리얼 채널 메시지 삭제 실패')

    @commands.Cog.listener()
    async def on_message_edit(self, before, after):
        """시작 메시지를 다른 내용이나 첨부로 수정하는 우회를 막는다."""
        if after.guild and after.guild.id == self.bot.target_guild.id and after.channel.id == self.channel_id:
            if after.author.id != self.bot.user.id and (after.content.strip() != '시작' or after.attachments):
                await self.remove(after)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        """캐시 밖 메시지 수정도 같은 전용 채널 규칙으로 검사한다."""
        if payload.guild_id != self.bot.target_guild.id or payload.channel_id != self.channel_id or payload.cached_message:
            return
        try:
            channel = self.bot.get_channel(self.channel_id) or await self.bot.fetch_channel(self.channel_id)
            message = await channel.fetch_message(payload.message_id)
            await self.on_message_edit(message, message)
        except discord.NotFound:
            pass
        except discord.HTTPException:
            LOGGER.exception('튜토리얼 수정 메시지 확인 실패')

    def record_greeting(self, message):
        """도배가 아닌 광장 메시지가 실제 복귀 지역에서 작성되었는지 확인한다."""
        row = self.service.get(message.author.id)
        if not row or not row['active'] or row['stage'] != 8 or not message.content.strip():
            return
        account = db.execute('SELECT department FROM citizens WHERE user_id=?', (message.author.id,)).fetchone()
        if account and account[0] == row['origin'] and self.plaza(row['origin']) == message.channel.id:
            self.service.mark(message.author.id, 'greeted')

    async def allow(self, interaction):
        """현재 학습 동작만 허용하고 다른 명령·구매·이벤트·과거 모달을 차단한다."""
        row = self.service.get(interaction.user.id)
        if not row or not row['active']:
            return True
        data = interaction.data or {}
        ident = data.get('custom_id', '')
        stage, origin = row['stage'], row['origin']
        allowed = ident.startswith(f'nexus:tutorial:{interaction.user.id}:{row["session_id"]}:') and interaction.channel_id == self.channel_id
        kind = getattr(interaction.type, 'value', interaction.type)
        if kind == 2:
            from util.audit_logs import command_name
            path = command_name(interaction)
            allowed = interaction.channel_id == int(self.bot.public_config.get('COMMAND_ONLY_CHANNEL_ID') or 0) and (
                (stage == 1 and path in ('출석체크', '출첵')) or (stage == 2 and path == '일하기'))
        elif ident.startswith(('nexus:rules:', 'nexus:law:user_rules:')):
            allowed = stage == 0 and interaction.channel_id == int(self.bot.public_config.get('RULES_CHANNEL_ID') or 0)
        elif ident.startswith('nexus:work:'):
            allowed = stage == 2 and interaction.channel_id == int(self.bot.public_config.get('COMMAND_ONLY_CHANNEL_ID') or 0)
        elif ident == f'nexus:state-shop:{origin}:category':
            allowed = stage == 3 and interaction.channel_id == int(self.bot.public_config.get(f'STATE_SHOP_CHANNEL_{origin}_ID') or 0)
        elif ident.startswith('nexus:content:'):
            parts = ident.split(':')
            if len(parts) == 4 and parts[2].isdigit():
                region, action = int(parts[2]), parts[3]
                allowed = (stage == 4 and region == origin and action == 'quests') or (stage == 6 and action == 'active')
            elif len(parts) == 6 and parts[2] == 'personal':
                allowed = str(interaction.user.id) == parts[3] and ((stage == 4 and parts[4] == 'quests') or
                    (stage == 6 and parts[4] == 'active')) and parts[5] in ('detail', 'previous', 'next', 'refresh', 'accept', 'complete')
        elif stage in (5, 7):
            target = row['destination'] if stage == 5 else origin
            departure = origin if stage == 5 else row['destination']
            flight = self.service.flight(db.cursor(), departure, target)
            if ident == f'nexus:terminal:{target}:vehicle':
                allowed = bool(flight and data.get('values') == [str(flight['transport_id'])])
            elif ident.startswith('travel:') and ident.endswith((':prepare', ':confirm')):
                allowed = True
        if not allowed:
            await deny(interaction)
        return allowed


async def setup(bot):
    """명령어를 추가하지 않고 시작 메시지와 기존 기능을 튜토리얼에 연결한다."""
    await bot.add_cog(Tutorial(bot))
