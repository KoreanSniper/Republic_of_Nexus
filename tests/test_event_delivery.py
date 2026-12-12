"""가짜 Discord로 역할 보상 복구와 이벤트 화면 상태를 확인한다."""

import asyncio
import importlib
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,Mock,patch

from util.events import EventService,migrate_events


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    """운영 DB와 네트워크에 접근하지 않고 실제 정산 코루틴을 호출한다."""

    async def asyncSetUp(self):
        """운영 DB 모듈을 대체하고 최소 이벤트와 역할 대역을 준비한다."""
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        self.db.execute('CREATE TABLE admin_logs(id INTEGER PRIMARY KEY,admin_id,target_id,action,details,created_at)')
        migrate_events(self.db)
        with patch.dict(sys.modules,{'util.db_setup':SimpleNamespace(db=self.db)}):
            sys.modules.pop('cogs.events',None)
            self.module=importlib.import_module('cogs.events')
        self.role=SimpleNamespace(id=77,name='기념 역할')
        self.member=SimpleNamespace(roles=[],add_roles=AsyncMock())
        self.guild=SimpleNamespace(fetch_member=AsyncMock(return_value=self.member))
        self.economy=SimpleNamespace(lock=asyncio.Lock())
        self.bot=SimpleNamespace(get_cog=Mock(return_value=self.economy),get_guild=Mock(return_value=self.guild),target_guild=SimpleNamespace(id=11))
        self.cog=self.module.Events(self.bot)
        self.service=self.cog.service
        self.ident=self.service.create(99,11,22,'a',dict(title='행사',description='내용',reward_type='역할',reward_name='77',deadline=1000),100)['id']
        self.service.join_or_confirm(self.ident,1,11,101);self.service.pending(11,1000)
        self.service.prepare_rewards(self.ident,dict(kind='role',role_id=77))

    async def asyncTearDown(self):
        """테스트에서 주입한 모듈과 DB를 정리한다."""
        sys.modules.pop('cogs.events',None);self.db.close()

    async def test_role_api_success_before_db_failure(self):
        """역할 지급 직후 중단되더라도 이미 가진 역할을 다시 지급하지 않는다."""
        with patch.object(self.module,'RolePurchaseService') as role_service:
            role_service.return_value.sale_role.return_value=self.role
            with patch.object(self.service,'pay',side_effect=RuntimeError('지급 후 중단')):
                with self.assertLogs('cogs.events',level='ERROR'):await self.cog.settle(self.ident,1001)
            self.member.add_roles.assert_awaited_once()
            self.member.roles=[self.role]
            await self.cog.settle(self.ident,1100)
            self.member.add_roles.assert_awaited_once()
            self.assertEqual(self.service.get(self.ident)['reward_status'],'COMPLETE')
            self.assertEqual(self.service.get(self.ident)['reward_paid'],1)

    async def test_render_states(self):
        """정산 중·완료·확인 필요 상태가 공개 화면에 표시된다."""
        row=self.service.get(self.ident)
        for status,label in [('PENDING','보상 지급 중'),('COMPLETE','보상 지급 완료'),('ERROR','보상 확인 필요')]:
            embed=self.module.event_embed(dict(row,reward_status=status))
            self.assertIn(label,next(field.value for field in embed.fields if field.name=='상태'))
            self.assertLess(len(embed),6000)
        self.assertTrue(self.module.event_view(row).children[0].item.disabled)


if __name__=='__main__':
    unittest.main()
