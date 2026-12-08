"""임시 설정과 가짜 Discord로 알림·반응·원본 보존을 검증한다."""

import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cogs.config_review import ConfigReview
from util.config_review import review_target, review_embed, adapt_server


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    """운영 DB·서버·환경 파일에 접근하지 않는 설정 반응 검사다."""

    def setUp(self):
        """틀린 채널 하나와 설정 확인 채널 및 임시 규칙을 준비한다."""
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / 'config.json'
        self.config = dict(NEXUS_GUILD_ID='99', CONFIG_REVIEW_CHANNEL_ID='500', AUTO_CONFIG_RULES_PATH='discovery.json', TEST_CHANNEL_ID='11')
        self.rule = dict(key='TEST_CHANNEL_ID', kind='text', keywords=['규칙'], create_name='규칙')
        self.path.write_text(json.dumps(self.config), encoding='utf-8')
        (self.path.parent / 'discovery.json').write_text(json.dumps(dict(rules=[self.rule])), encoding='utf-8')
        self.target = NS(id=11, name='다른이름', type=NS(name='text'), category=None, edit=AsyncMock(), overwrites={})
        self.message = NS(id=700, reactions=[], add_reaction=AsyncMock(), edit=AsyncMock())
        self.notice = NS(id=500, name='설정확인', type=NS(name='text'), category=None,
                         send=AsyncMock(return_value=self.message), fetch_message=AsyncMock(return_value=self.message))
        self.notice.get_partial_message = lambda ident: self.message
        self.guild = NS(id=99, categories=[], channels=[self.target, self.notice], roles=[],
                        create_text_channel=AsyncMock(return_value=NS(id=12)))
        self.guild.get_channel = lambda ident: {11: self.target, 500: self.notice}.get(ident)
        self.guild.get_role = lambda ident: None
        self.bot = NS(target_guild=NS(id=99), get_guild=lambda ident: self.guild if ident == 99 else None,
                      public_config=self.config.copy())
        self.cog = ConfigReview(self.bot, self.path)

    def tearDown(self):
        """임시 설정과 상태 기록만 삭제한다."""
        self.folder.cleanup()

    async def pending(self):
        """한 건의 불일치를 게시하고 대기 기록을 반환한다."""
        await self.cog.publish()
        return next(iter(self.cog.records.values()))

    async def react(self, emoji='✅', bot=False, guild_id=99):
        """가짜 원시 반응 이벤트를 실제 Cog 진입점에 전달한다."""
        await self.cog.on_raw_reaction_add(NS(guild_id=guild_id, channel_id=500, message_id=700,
            emoji=emoji, user_id=42, member=NS(id=42, bot=bot)))

    async def test_notice_reactions_and_restart_deduplication(self):
        """알림 두 반응을 붙이고 반복 게시·재시작 시 메시지를 재사용한다."""
        await self.pending()
        await self.cog.publish()
        self.cog = ConfigReview(self.bot, self.path)
        await self.cog.publish()
        self.assertEqual(self.notice.send.await_count, 1)
        self.assertEqual({call.args[0] for call in self.message.add_reaction.await_args_list}, {'✅', '❎'})

    async def test_check_adopts_keyword_without_server_edit(self):
        """일반 사용자 한 명의 체크가 규칙만 수정한다."""
        record = await self.pending()
        await self.react()
        rule = json.loads((self.path.parent / 'discovery.json').read_text(encoding='utf-8'))['rules'][0]
        self.assertEqual(rule['keywords'], ['다른이름'])
        self.assertEqual(rule['match'], 'contains')
        self.assertEqual(record['status'], 'done')
        self.target.edit.assert_not_awaited()

    async def test_cross_renames_once_under_concurrent_reactions(self):
        """동시에 여러 반응이 들어와도 서버 수정은 한 번만 수행한다."""
        record = await self.pending()
        await asyncio.gather(self.react('❎'), self.react('❎'), self.react('✅'))
        self.target.edit.assert_awaited_once()
        self.assertEqual(self.target.edit.await_args.kwargs['name'], '규칙')
        self.assertEqual(record['status'], 'done')

    async def test_bots_other_guild_and_unrelated_emoji_ignored(self):
        """봇·다른 서버·지정하지 않은 이모지는 결정을 내리지 않는다."""
        record = await self.pending()
        await self.react(bot=True)
        await self.react(guild_id=100)
        await self.react('❌')
        self.assertEqual(record['status'], 'pending')

    async def test_changed_target_does_not_apply_old_review(self):
        """게시 뒤 변경된 대상은 과거 반응으로 덮어쓰지 않는다."""
        record = await self.pending()
        self.target.name = '다시변경'
        await self.react('❎')
        self.assertEqual(record['status'], 'failed')
        self.target.edit.assert_not_awaited()

    async def test_wrong_type_creates_replacement_preserving_original(self):
        """음성→텍스트 변경은 원본 삭제 없이 새 ID로 연결한다."""
        self.target.type.name = 'voice'
        record = await self.pending()
        await self.react('❎')
        self.guild.create_text_channel.assert_awaited_once()
        self.target.edit.assert_not_awaited()
        self.assertEqual(json.loads(self.path.read_text())['TEST_CHANNEL_ID'], '12')
        self.assertEqual(record['status'], 'done')

    async def test_api_error_stops_repeat_and_reports_failure(self):
        """수정 실패는 결과에 남기고 버튼 연타로 API를 반복하지 않는다."""
        record = await self.pending()
        self.target.edit.side_effect = RuntimeError('권한 없음')
        await self.react('❎')
        await self.react('❎')
        self.target.edit.assert_awaited_once()
        self.assertEqual(record['status'], 'failed')
        self.assertIn('권한 없음', record['result'])

    async def test_restart_resolves_offline_human_reaction(self):
        """오프라인 동안 추가된 사용자 반응을 재시작 때 처리한다."""
        await self.pending()
        async def users(limit=None):
            """봇 기본 반응 다음 실제 사용자 한 명을 반환한다."""
            yield NS(id=1, bot=True)
            yield NS(id=42, bot=False)
        self.message.reactions = [NS(emoji='✅', users=users)]
        restored = ConfigReview(self.bot, self.path)
        await restored.publish()
        self.assertEqual(next(iter(restored.records.values()))['status'], 'done')

    async def test_embed_fields_within_discord_limits(self):
        """실제 생성 Embed의 필드와 전체 길이가 Discord 제한 안에 있다."""
        rule, item, _ = review_target(self.guild, self.config, [self.rule], 'TEST_CHANNEL_ID', 11)
        embed = review_embed('TEST_CHANNEL_ID', item, rule)
        self.assertLessEqual(len(embed), 6000)
        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))
        self.assertIn('❎', embed.description)

    async def test_check_adopts_actual_type(self):
        """체크는 이름뿐 아니라 실제 채널 종류도 탐색 규칙에 반영한다."""
        self.target.type.name = 'voice'
        await self.pending()
        await self.react()
        rule = json.loads((self.path.parent / 'discovery.json').read_text(encoding='utf-8'))['rules'][0]
        self.assertEqual(rule['kind'], 'voice')
        self.guild.create_text_channel.assert_not_awaited()

    async def test_role_name_changed_by_cross(self):
        """역할 이름 수정은 권한·소속 사용자를 변경하지 않는다."""
        self.target.managed = False
        self.target.is_default = lambda: False
        self.guild.roles = [self.target]
        self.guild.channels = [self.notice]
        self.guild.get_role = lambda ident: self.target if ident == 11 else None
        self.rule['kind'] = 'role'
        (self.path.parent / 'discovery.json').write_text(json.dumps(dict(rules=[self.rule])), encoding='utf-8')
        await self.pending()
        await self.react('❎')
        self.assertEqual(set(self.target.edit.await_args.kwargs), {'name', 'reason'})

    async def test_category_mismatch_moves_and_syncs(self):
        """지역이 다르면 유일한 예상 카테고리로 옮기며 권한을 동기화한다."""
        parent = NS(id=22, name='Nexus', channels=[])
        self.guild.categories = [parent]
        item = dict(id=11, name='다른이름', kind='text', category_id=None)
        await adapt_server(self.guild, item, dict(self.rule, categories=['Nexus']))
        self.assertEqual(self.target.edit.await_args.kwargs['category'], parent)
        self.assertTrue(self.target.edit.await_args.kwargs['sync_permissions'])

    async def test_interrupted_operation_is_not_replayed(self):
        """실행 도중 재시작하면 성공 여부가 불확실한 API를 반복하지 않는다."""
        record = await self.pending()
        record['status'] = 'processing'
        self.cog.save()
        self.cog = ConfigReview(self.bot, self.path)
        await self.cog.publish()
        await self.react('❎')
        self.assertEqual(next(iter(self.cog.records.values()))['status'], 'interrupted')
        self.target.edit.assert_not_awaited()

    async def test_parent_keyword_is_contained_in_category_name(self):
        """카테고리 이름이 키워드를 포함하면 서버 동기화에 사용한다."""
        parent=NS(id=22,name='🏛️ㅣ중앙행정청 본관',channels=[])
        self.guild.categories=[parent]
        item=dict(id=11,name='투표',kind='text',category_id=None)
        await adapt_server(self.guild,item,dict(self.rule,create_categories=['중앙행정청']))
        self.assertEqual(self.target.edit.await_args.kwargs['category'],parent)

    async def test_stage_debate_is_compatible_without_recreation(self):
        """토론회 스테이지를 음성채널로 새로 만들지 않는다."""
        item=dict(id=11,name='토론회',kind='stage_voice',category_id=None)
        result=await adapt_server(self.guild,item,dict(self.rule,kind='voice',allowed_kinds=['voice','stage_voice']))
        self.assertEqual(result,11)
        self.guild.create_text_channel.assert_not_awaited()

    async def test_election_discovery_rules_match_reported_names(self):
        """실제 로그의 채널 이름을 허용하고 홍보 채널 자동 생성은 끈다."""
        from util.config_discovery import rule_score,plan_discovery
        document=json.loads((Path(__file__).resolve().parents[1]/'config/discovery.json').read_text(encoding='utf-8'))
        rules={rule['key']:rule for rule in document['rules']}
        for key,name,kind in [('ELECTION_BALLOT_CHANNEL_ID','🗳️ㅣ투표','text'),('ELECTION_ADVERTISING_CATEGORY_ID','광고','category'),('ELECTION_DEBATE_VOICE_CHANNEL_ID','🎙️ㅣ토론회','stage_voice')]:
            item=dict(id=11,name=name,kind=kind)
            self.assertGreater(rule_score(item,rules[key]),0)
            changes,issues=plan_discovery(dict(channels={11:item},roles={}),{key:'11'},[rules[key]])
            self.assertFalse(issues)
        self.assertNotIn('create_name',rules['ELECTION_CAMPAIGN_CHANNEL_ID'])


if __name__ == '__main__':
    unittest.main()
