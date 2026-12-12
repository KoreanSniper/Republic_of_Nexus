"""예약 처형 취소 후 역할 복구와 재시작 재시도를 가짜 Discord로 검사한다."""

import asyncio
import importlib
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,patch
from util.db_utils import add_column
import test_sanction_cancel


class Role:
    """봇보다 낮은 일반 역할을 표현한다."""

    def __init__(self,ident):
        """역할 번호와 관리 여부를 저장한다."""
        self.id=ident;self.managed=False

    def is_default(self):
        """기본 역할이 아님을 반환한다."""
        return False

    def __ge__(self,other):
        """테스트 역할은 봇의 최상위 역할보다 낮다."""
        return False


class ExecutionCancelTests(unittest.IsolatedAsyncioTestCase):
    """실제 BAN 없이 예약만 취소하고 복구 대기 상태를 보존한다."""

    async def asyncSetUp(self):
        """기존 예약과 격리된 멤버 역할을 메모리 DB에 준비한다."""
        self.fixture=test_sanction_cancel.CancelTests();self.fixture.setUp();self.db=self.fixture.db
        with self.db:
            for name,definition in [('original_roles','TEXT'),('next_run','INTEGER DEFAULT 0'),('error','TEXT'),('completed_at','INTEGER')]:
                add_column(self.db.cursor(),'scheduled_executions',name,definition)
        self.ident=self.fixture.action('ban',900)
        self.db.execute("UPDATE moderation_actions SET status='pending',sanction_status='pending' WHERE id=?",(self.ident,))
        self.db.execute("INSERT INTO scheduled_executions(action_id,user_id,status,original_roles) VALUES (?,2,'scheduled','[7]')",(self.ident,));self.db.commit()
        self.interaction=self.fixture.interaction
        self.interaction.response=SimpleNamespace(defer=AsyncMock(),is_done=lambda:False)
        self.interaction.followup=SimpleNamespace(send=AsyncMock())
        self.original=Role(7);self.prison=Role(8)
        self.member=SimpleNamespace(roles=[self.prison],add_roles=AsyncMock(),remove_roles=AsyncMock())
        self.interaction.guild.me=SimpleNamespace(top_role=100,guild_permissions=SimpleNamespace(manage_roles=True))
        self.interaction.guild.fetch_member=AsyncMock(return_value=self.member)
        self.interaction.guild.get_role=lambda ident:{7:self.original,8:self.prison}.get(ident)
        cogs={'Punishments':SimpleNamespace(lock=asyncio.Lock()),'Prison':SimpleNamespace(configured_role=lambda guild:self.prison)}
        bot=SimpleNamespace(get_cog=lambda name:cogs.get(name),target_guild=SimpleNamespace(id=11),user=SimpleNamespace(id=999))
        with patch.dict(sys.modules,{'util.db_setup':SimpleNamespace(db=self.db)}):
            sys.modules.pop('cogs.executions',None);self.module=importlib.import_module('cogs.executions')
        self.cog=self.module.Executions(bot)

    async def asyncTearDown(self):
        """모듈과 테스트 연결을 정리한다."""
        sys.modules.pop('cogs.executions',None);self.fixture.tearDown()

    async def test_cancel_restores_original_roles(self):
        """예약을 취소하고 원래 역할을 추가하며 격리 역할을 제거한다."""
        await self.cog.cancel_selected(self.interaction,self.ident)
        self.member.add_roles.assert_awaited_once_with(self.original,reason=f'Nexus 예약 제재 #{self.ident} 취소 역할 복구')
        self.member.remove_roles.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT status FROM scheduled_executions').fetchone()[0],'cancelled')
        self.assertEqual(self.db.execute('SELECT is_revoked FROM moderation_actions').fetchone()[0],1)

    async def test_role_failure_preserves_retry_even_with_stale_worker(self):
        """복구 실패 후 오래된 집행 작업이 와도 복구 대기를 지우지 않는다."""
        row=dict(self.db.execute('SELECT * FROM scheduled_executions').fetchone())
        self.member.add_roles.side_effect=RuntimeError('가짜 역할 API 오류')
        await self.cog.cancel_selected(self.interaction,self.ident)
        await self.cog.execute(self.interaction.guild,row)
        self.assertEqual(self.db.execute('SELECT status FROM scheduled_executions').fetchone()[0],'restoring')
        self.member.add_roles.side_effect=None
        await self.cog.restore_cancelled(self.interaction.guild,self.ident)
        self.assertEqual(self.db.execute('SELECT status FROM scheduled_executions').fetchone()[0],'cancelled')


if __name__=='__main__':
    unittest.main()
