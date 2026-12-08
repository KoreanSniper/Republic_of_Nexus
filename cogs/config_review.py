"""설정 확인 채널의 불일치 알림과 재시작 가능한 반응 처리를 담당한다."""

import asyncio
import json
import logging
from pathlib import Path

import discord
from discord.ext import commands

from util.public_config import CONFIG_PATH, update_public_config
from util.config_discovery import load_discovery_settings, snapshot_guild, startup_file_lock, plan_discovery
from util.config_review import write_json, review_target, review_embed, adapt_rule, adapt_server

LOGGER = logging.getLogger(__name__)


class ConfigReview(commands.Cog):
    """지정 서버에서만 사용자 반응을 받아 첫 선택을 영구 기록한다."""

    def __init__(self, bot, path=CONFIG_PATH):
        """공개 설정과 독립적인 처리 상태 파일 및 이벤트 잠금을 준비한다."""
        self.bot = bot
        self.path = Path(path)
        self.state_path = self.path.parent / 'data/config-review.json'
        self.lock = asyncio.Lock()
        self.records = json.loads(self.state_path.read_text(encoding='utf-8')) if self.state_path.exists() else {}
        for record in self.records.values():
            if record['status'] == 'processing':
                record.update(status='interrupted', result='적용 도중 봇이 종료됐습니다. 서버와 설정을 확인하세요. 중복 생성을 막기 위해 자동 재실행하지 않습니다.')

    def save(self):
        """대기 메시지와 실행 상태를 비밀 값 없이 원자적으로 저장한다."""
        write_json(self.state_path, self.records)

    @commands.Cog.listener()
    async def on_ready(self):
        """현재 불일치만 게시하고 기존 대기 메시지와 오프라인 반응을 복구한다."""
        async with self.lock:
            try:
                await self.publish()
            except Exception:
                LOGGER.exception('설정 확인 알림 게시 실패')

    async def publish(self):
        """이름·종류 불일치 한 건당 메시지 하나를 유지하고 두 반응을 붙인다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        async with startup_file_lock(self.path):
            config, rules = load_discovery_settings(snapshot_guild(guild), self.path)
        channel_id = int(config.get('CONFIG_REVIEW_CHANNEL_ID') or 0)
        channel = guild.get_channel(channel_id)
        if channel is None or not hasattr(channel, 'send'):
            return
        for record in self.records.values():
            if record['status'] == 'interrupted':
                await self.update_message(guild, record)
        _, issues = plan_discovery(snapshot_guild(guild), config, rules)
        active = set()
        for issue in issues:
            if issue['status'] not in ('name_mismatch', 'wrong_type'):
                continue
            try:
                rule, item, signature = review_target(guild, config, rules, issue['key'], issue['value'])
            except ValueError:
                continue
            active.add(signature)
            record = self.records.get(signature)
            if record and record['status'] != 'pending':
                continue
            message = None
            if record and record['channel_id'] == channel_id:
                try:
                    message = await channel.fetch_message(record['message_id'])
                except discord.NotFound:
                    pass
            if message is None:
                message = await channel.send(embed=review_embed(issue['key'], item, rule), allowed_mentions=discord.AllowedMentions.none())
                record = dict(key=issue['key'], ident=item['id'], signature=signature, rule=rule, item=item,
                              channel_id=channel_id, message_id=message.id, status='pending')
                self.records[signature] = record
                self.save()
            # 봇이 붙인 기본 반응과 실제 사용자의 선택을 구별한다.
            for emoji in ('✅', '❎'):
                await message.add_reaction(emoji)
            for reaction in message.reactions:
                if str(reaction.emoji) in ('✅', '❎'):
                    async for user in reaction.users(limit=None):
                        if not user.bot:
                            await self.resolve(guild, record, str(reaction.emoji), user.id)
                            break
                if record['status'] != 'pending':
                    break
        for signature, record in self.records.items():
            if record['status'] == 'pending' and signature not in active:
                record.update(status='stale', result='대상 또는 규칙이 바뀌어 이전 알림을 종료했습니다.')
                await self.update_message(guild, record)
        self.save()

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        """메시지 캐시에 없어도 지정 알림의 실제 사용자 첫 반응만 처리한다."""
        if payload.guild_id != self.bot.target_guild.id or str(payload.emoji) not in ('✅', '❎'):
            return
        async with self.lock:
            guild = self.bot.get_guild(payload.guild_id)
            if guild is None:
                return
            record = next((record for record in self.records.values() if record['message_id'] == payload.message_id
                           and record['channel_id'] == payload.channel_id and record['status'] == 'pending'), None)
            if record is None:
                return
            try:
                member = payload.member or guild.get_member(payload.user_id) or await guild.fetch_member(payload.user_id)
                if not member.bot:
                    await self.resolve(guild, record, str(payload.emoji), member.id)
            except Exception:
                LOGGER.exception('설정 확인 반응 처리 실패')

    async def resolve(self, guild, record, emoji, user_id):
        """최신 연결을 재검사하고 실행 중 표시를 먼저 저장해 중복 적용을 막는다."""
        if record['status'] != 'pending':
            return
        try:
            async with startup_file_lock(self.path):
                config, rules = load_discovery_settings(snapshot_guild(guild), self.path)
                if str(config.get('CONFIG_REVIEW_CHANNEL_ID')) != str(record['channel_id']):
                    raise ValueError('설정 확인 채널이 변경되어 이전 알림을 종료했습니다.')
                rule, item, signature = review_target(guild, config, rules, record['key'], record['ident'])
                if signature != record['signature']:
                    raise ValueError('서버 대상이나 규칙이 변경되어 이전 알림을 종료했습니다.')
                record.update(status='processing', actor_id=user_id, choice=emoji)
                self.save()
                if emoji == '✅':
                    rule_path = Path(config.get('AUTO_CONFIG_RULES_PATH') or 'config/discovery.json')
                    if not rule_path.is_absolute():
                        rule_path = self.path.parent / rule_path
                    document = json.loads(rule_path.read_text(encoding='utf-8-sig'))
                    write_json(rule_path, adapt_rule(document, record['key'], item))
                    result = '✅ 봇의 탐색 키워드·종류를 현재 서버에 맞췄습니다.'
                else:
                    ident = await adapt_server(guild, item, rule)
                    if ident != item['id']:
                        old = config[record['key']]
                        value = [str(ident) if str(value) == str(item['id']) else value for value in old] if isinstance(old, list) else str(ident)
                        config = update_public_config({record['key']: value}, self.path)
                    result = '❎ 서버를 봇 규칙에 맞췄습니다.'
                    if ident != item['id']:
                        result += f' 기존 대상은 보존하고 새 채널 `{ident}`에 연결했습니다. 기능 패널 반영에는 재시작이 필요합니다.'
                self.bot.public_config = config
                if hasattr(self.bot, 'apply_public_settings'):
                    self.bot.apply_public_settings()
                record.update(status='done', result=result)
        except Exception as error:
            record.update(status='failed', result=f'적용 중단: {str(error)[:500]}\n권한·대상을 확인하세요. 중복 실행 방지를 위해 자동 재시도하지 않습니다.')
            LOGGER.warning('설정 동기화 중단: %s · %s · %s', record['key'], type(error).__name__, str(error)[:500])
        self.save()
        await self.update_message(guild, record)

    async def update_message(self, guild, record):
        """처리 결과를 기존 알림에 표시하며 API 실패가 재실행을 유발하지 않게 한다."""
        try:
            channel = guild.get_channel(record['channel_id'])
            if channel:
                message = channel.get_partial_message(record['message_id'])
                await message.edit(embed=review_embed(record['key'], record['item'], record['rule'], record.get('result')),
                                   allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            LOGGER.exception('설정 확인 결과 메시지 수정 실패')


async def setup(bot):
    """명령어 추가 없이 설정 확인 반응 처리 Cog를 연결한다."""
    await bot.add_cog(ConfigReview(bot))
