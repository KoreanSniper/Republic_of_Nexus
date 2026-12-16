"""실제 접속·제재 없이 디코이 예외·집행 순서·재시작 보존을 확인한다."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

import discord

from decoy.bot import DecoyBot, OWNER_EXEMPT_ID, warning_embed
from decoy.store import DecoyStore
from decoy_main import ROOT, runtime_config
from util.public_config import load_public_config


class FakeRole:
    """실제 Discord 역할 수정 없이 역할 계층만 재현한다."""

    def __init__(self, ident, position, admin=False):
        """역할 ID·높이·관리자 권한을 저장한다."""
        self.id, self.position = ident, position
        self.managed = False
        self.permissions = NS(administrator=admin)

    def is_default(self):
        """테스트의 모든 역할은 일반 역할로 처리한다."""
        return False

    def __lt__(self, other):
        """봇보다 낮은 역할을 판별한다."""
        return self.position < other.position

    def __ge__(self, other):
        """동급 이상 역할 집행을 차단한다."""
        return self.position >= other.position


class DecoyTests(unittest.IsolatedAsyncioTestCase):
    """메모리 DB와 가짜 API로 주요 제재 경계를 확인한다."""

    async def asyncSetUp(self):
        """소유자·대상·봇 계층과 비접속 클라이언트를 준비한다."""
        self.store = DecoyStore(':memory:')
        self.config = dict(guild_id=1, channel_ids={10, 11, 12}, exempt_user_ids={OWNER_EXEMPT_ID},
                           admin_role_ids={30}, audit_retry_seconds=2, ban_retry_seconds=15)
        self.bot = DecoyBot(self.config, self.store)
        self.bot._connection.user = NS(id=99)
        self.member = NS(id=7, top_role=FakeRole(30, 2, True),
                         roles=[FakeRole(30, 2, True)], remove_roles=AsyncMock())
        self.me = NS(top_role=FakeRole(40, 10), guild_permissions=NS(ban_members=True, manage_roles=True))
        self.guild = NS(id=1, owner_id=123, ban=AsyncMock(), fetch_member=AsyncMock(side_effect=self.fetch_member),
                        fetch_ban=AsyncMock(side_effect=discord.NotFound(NS(status=404, reason='없음'), '없음')))

    async def fetch_member(self, ident):
        """봇과 대상의 현재 역할 정보를 가짜 API로 반환한다."""
        return self.me if ident == 99 else self.member

    async def asyncTearDown(self):
        """접속 없이 클라이언트와 임시 원장을 정리한다."""
        await self.bot.close()
        self.store.close()

    def message(self, author=7, channel=10):
        """네트워크 요청을 하지 않는 메시지를 생성한다."""
        return NS(id=555, guild=self.guild, channel=NS(id=channel, parent_id=None), author=NS(id=author), webhook_id=None)

    async def test_owner_self_and_other_channels(self):
        """고정 소유자·실제 소유자·자신·미지정 채널에는 아무 집행도 하지 않는다."""
        for author in (OWNER_EXEMPT_ID, 123, 99):
            await self.bot.on_message(self.message(author))
        await self.bot.on_message(self.message(channel=100))
        self.guild.ban.assert_not_awaited()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM decoy_cases').fetchone()[0], 0)

    async def test_admin_removal_then_ban_once(self):
        """관리자 역할 회수 이후 차단하고 같은 이벤트를 중복 집행하지 않는다."""
        order = []
        self.member.remove_roles.side_effect = self.record_remove
        self.guild.ban.side_effect = self.record_ban
        self.order = order
        await self.bot.on_message(self.message())
        await self.bot.on_message(self.message())
        self.assertEqual(order, ['remove', 'ban'])
        self.assertEqual(self.store.get(1)['state'], 'BANNED')

    async def record_remove(self, *args, **kwargs):
        """역할 회수 호출 순서만 기록한다."""
        self.order.append('remove')

    async def record_ban(self, *args, **kwargs):
        """차단 호출 순서만 기록한다."""
        self.order.append('ban')

    async def test_hierarchy_blocks(self):
        """대상이 봇보다 높으면 API 제재를 실행하지 않는다."""
        self.member.top_role = FakeRole(31, 11)
        await self.bot.on_message(self.message())
        self.guild.ban.assert_not_awaited()
        self.member.remove_roles.assert_not_awaited()
        self.assertEqual(self.store.get(1)['state'], 'BLOCKED')

    async def test_restart_ban_reconciliation(self):
        """차단 성공 직후 중단된 사건은 차단 상태 조회만으로 복구한다."""
        row = self.store.record('message:77', 1, 10, 'message', 7, 77)
        self.store.update(row['id'], 'BANNING')
        self.guild.fetch_ban.side_effect = None
        self.guild.fetch_ban.return_value = NS(user=NS(id=7))
        await self.bot.enforce(self.guild, row['id'])
        self.guild.ban.assert_not_awaited()
        self.assertEqual(self.store.get(row['id'])['state'], 'BANNED')

    async def test_exact_delete_actor_and_owner_exemption(self):
        """다른 채널 삭제 로그는 무시하고 소유자가 삭제한 채널도 집행하지 않는다."""
        row = self.store.record('channel-delete:10', 1, 10, 'channel_delete')
        entry = NS(guild=self.guild, action=discord.AuditLogAction.channel_delete, target=NS(id=11), user=NS(id=7))
        await self.bot.on_audit_log_entry_create(entry)
        self.guild.ban.assert_not_awaited()
        self.assertIsNone(self.store.get(row['id'])['actor_id'])
        entry.target = NS(id=10)
        entry.user = NS(id=OWNER_EXEMPT_ID)
        await self.bot.on_audit_log_entry_create(entry)
        self.assertEqual(self.store.get(row['id'])['state'], 'EXEMPT')
        self.guild.ban.assert_not_awaited()

    async def test_existing_warning_reused(self):
        """저장된 경고 메시지는 새로 보내지 않고 수정한다."""
        with self.store.db:
            self.store.db.execute('INSERT INTO decoy_panels VALUES (10, 55)')
        message = NS(id=55, author=NS(id=99), edit=AsyncMock())
        channel = NS(id=10, guild=self.guild, send=AsyncMock(), fetch_message=AsyncMock(return_value=message))
        await self.bot.ensure_warning(channel)
        channel.send.assert_not_awaited()
        message.edit.assert_awaited_once()

    async def test_inquiry_message_still_enforced(self):
        """광고 문의 채널도 직접 채팅하면 일반 디코이와 같은 집행을 한다."""
        self.config['inquiry_channel_id']=10
        await self.bot.on_message(self.message())
        self.guild.ban.assert_awaited_once()
        self.assertEqual(self.store.get(1)['state'],'BANNED')

    async def test_trusted_nexus_bot_exempt(self):
        """광고 안내를 게시하는 명시된 Nexus 봇은 차단하지 않는다."""
        self.config['exempt_bot_ids']={7}
        await self.bot.on_message(self.message())
        self.guild.ban.assert_not_awaited()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM decoy_cases').fetchone()[0],0)


class ConfigTests(unittest.TestCase):
    """공개 설정과 원장 보존을 비밀 파일 없이 확인한다."""

    def test_three_channels_and_paths(self):
        """광고 문의 포함 세 채널·소유자와 Nexus 예외·분리 DB를 확인한다."""
        settings = json.loads((ROOT/'config/decoy.json').read_text(encoding='utf-8'))
        config = runtime_config(load_public_config(), settings)
        self.assertEqual(config['channel_ids'], {1582754712468590686, 1582755265210482689, 1582756985521045544})
        self.assertIn(OWNER_EXEMPT_ID, config['exempt_user_ids'])
        self.assertNotEqual(config['database'], config['nexus_database'])
        self.assertLess(len(warning_embed().description), 4096)
        self.assertIn(1577653567416967218,config['exempt_bot_ids'])

    def test_pending_survives_restart(self):
        """미완료 사건은 DB 재연결 후에도 같은 사건으로 유지한다."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'decoy.db'
            store = DecoyStore(path)
            row = store.record('message:1', 1, 10, 'message', 7, 1)
            store.close()
            store = DecoyStore(path)
            try:
                self.assertEqual(store.record('message:1', 1, 10, 'message', 7, 1)['id'], row['id'])
                self.assertEqual(len(store.pending()), 1)
            finally:
                store.close()
