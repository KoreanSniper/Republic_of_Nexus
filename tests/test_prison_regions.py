"""수감 전 지역 역할 보관과 석방 복구를 임시 DB와 가짜 Discord로 검사한다."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock,patch

import discord
import test_basics as fixture
from cogs.prison import Prison
from cogs.transport import Transport


def tearDownModule():
    """검증에만 사용한 템플릿 연결과 임시 폴더를 정리한다."""
    fixture.tearDownModule()


class PrisonRegionTests(unittest.IsolatedAsyncioTestCase):
    """서버에 접속하지 않고 역할 복구 기록과 재시도를 확인한다."""

    async def asyncSetUp(self):
        """기존 감옥 검증 원장에 서로 다른 지역 역할 두 개를 연결한다."""
        self.base=fixture.PrisonCitizenTests()
        await self.base.asyncSetUp()
        self.db,self.cog,self.member,self.guild=self.base.db,self.base.cog,self.base.member,self.base.guild
        for ident in (88,99):
            role=MagicMock(spec=discord.Role)
            role.id,role.managed=ident,False
            role.is_default.return_value=False
            role.__ge__.return_value=False
            self.base.roles[ident]=role
        with self.db:
            self.db.execute('UPDATE departments SET role_id=88 WHERE id=1')
            self.db.execute('UPDATE departments SET role_id=99 WHERE id=2')
        self.member.roles.append(self.base.roles[88])

    async def asyncTearDown(self):
        """각 검사의 메모리 원장과 패치를 정리한다."""
        await self.base.asyncTearDown()

    async def test_entry_expiry_and_repeated_release(self):
        """지역·시민 역할만 제거하고 만기에는 원래 역할만 중복 없이 복구한다."""
        await self.cog.apply_user(self.guild,101)
        self.assertEqual(json.loads(self.base.state()['region_role_ids']),[88])
        self.assertEqual({r.id for r in self.member.roles},{55,77})
        self.base.expire()
        await self.cog.apply_user(self.guild,101)
        self.assertEqual({r.id for r in self.member.roles},{66,77,88})
        self.assertIsNone(self.base.state()['region_role_ids'])
        self.member.add_roles.reset_mock()
        await self.cog.apply_user(self.guild,101)
        self.member.add_roles.assert_not_awaited()

    async def test_restart_extra_sentence_and_readded_region(self):
        """재시작·추가 형기·수감 중 역할 재부여가 원래 지역 기록을 덮어쓰지 않는다."""
        await self.cog.apply_user(self.guild,101)
        self.member.roles.append(self.base.roles[99])
        restored=Prison(self.base.bot)
        await restored.cog_load()
        self.base.sentence(self.base.stamp+7200)
        with self.db:
            self.db.execute('UPDATE prison_sentences SET active=0 WHERE action_id=?',(self.base.action_id,))
        await restored.apply_user(self.guild,101)
        self.assertEqual(json.loads(self.base.state()['region_role_ids']),[88])
        self.assertNotIn(self.base.roles[99],self.member.roles)
        self.assertNotIn(self.base.roles[88],self.member.roles)
        self.base.expire()
        await restored.apply_user(self.guild,101)
        self.assertIn(self.base.roles[88],self.member.roles)

    async def test_remove_and_restore_failures_keep_snapshot(self):
        """Discord 오류가 나도 먼저 저장한 지역 역할을 잃지 않고 재시도한다."""
        error=discord.Forbidden(SimpleNamespace(status=403,reason='Forbidden'),'test')
        self.member.remove_roles.side_effect=error
        with self.assertRaises(discord.Forbidden):
            await self.cog.apply_user(self.guild,101)
        self.assertEqual(json.loads(self.base.state()['region_role_ids']),[88])
        self.member.remove_roles.side_effect=self.base.remove_roles
        await self.cog.apply_user(self.guild,101)
        self.base.expire()
        self.member.add_roles.side_effect=error
        with self.assertRaises(discord.Forbidden):
            await self.cog.apply_user(self.guild,101)
        self.assertEqual(json.loads(self.base.state()['region_role_ids']),[88])
        self.member.add_roles.side_effect=self.base.add_roles
        await self.cog.apply_user(self.guild,101)
        self.assertIn(self.base.roles[88],self.member.roles)

    async def test_no_region_and_changed_configuration(self):
        """원래 지역 역할이 없으면 새로 부여하지 않으며 설정 변경 뒤에도 저장 ID로 복구한다."""
        self.member.roles.remove(self.base.roles[88])
        await self.cog.apply_user(self.guild,101)
        self.assertEqual(json.loads(self.base.state()['region_role_ids']),[])
        self.base.expire()
        await self.cog.apply_user(self.guild,101)
        self.assertNotIn(self.base.roles[88],self.member.roles)
        self.member.roles.append(self.base.roles[88])
        self.base.sentence(self.base.stamp+3600)
        await self.cog.apply_user(self.guild,101)
        with self.db:
            self.db.execute('UPDATE departments SET role_id=NULL WHERE id=1')
        self.base.expire()
        await self.cog.apply_user(self.guild,101)
        self.assertIn(self.base.roles[88],self.member.roles)

    async def test_deleted_role_retains_restore_record(self):
        """삭제된 역할을 임의로 대체하거나 복구 완료로 기록하지 않는다."""
        await self.cog.apply_user(self.guild,101)
        self.base.expire()
        del self.base.roles[88]
        with self.assertRaises(ValueError):
            await self.cog.apply_user(self.guild,101)
        self.assertEqual(json.loads(self.base.state()['region_role_ids']),[88])

    async def test_travel_cannot_restore_region_during_prison(self):
        """진행 중 이동과 도착 정산 모두 수감 중 지역 역할을 부여하지 않는다."""
        cog=object.__new__(Transport)
        trip=dict(user_id=101,arrival_at=self.base.stamp-1)
        with patch('cogs.transport.db',self.db):
            for method in (cog.sync_trip,cog.arrive):
                with self.assertRaisesRegex(ValueError,'수감 중'):
                    await method(self.guild,trip)
        self.guild.fetch_member.assert_not_awaited()

    async def test_colliding_configuration_does_not_remove_roles(self):
        """감옥 역할을 지역 역할로 잘못 설정하면 역할 변경 전에 중단한다."""
        with self.db:
            self.db.execute('UPDATE departments SET role_id=55 WHERE id=1')
        with self.assertRaises(ValueError):
            await self.cog.apply_user(self.guild,101)
        self.member.remove_roles.assert_not_awaited()
