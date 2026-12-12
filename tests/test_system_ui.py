"""유지보수 게이트와 운영 UI를 가짜 Discord·임시 프로젝트로 검사한다."""

import asyncio
import importlib
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,Mock,patch

import discord
from util.system_runtime import allow_interaction,install_interaction_guard,set_maintenance,read_state,migrate_system
import test_system_runtime


class SystemUITests(unittest.IsolatedAsyncioTestCase):
    """실제 봇 접속·채널 게시·재산 변경 없이 공개/관리 화면을 구분한다."""

    async def asyncSetUp(self):
        """임시 운영 DB와 실제 멤버 인터페이스 대역을 준비한다."""
        self.fixture=test_system_runtime.DatabaseTests();self.fixture.setUp()
        self.db=self.fixture.db;self.root=self.fixture.root;migrate_system(self.db)
        self.guild=SimpleNamespace(id=11,owner_id=1)
        self.member=Mock(spec=discord.Member);self.member.id=2;self.member.bot=False;self.member.roles=[]
        self.member.guild=self.guild;self.member.guild_permissions=SimpleNamespace(administrator=False)
        self.interaction=SimpleNamespace(guild_id=11,guild=self.guild,user=self.member,data={'name':'일하기'},
            type=discord.InteractionType.application_command,response=SimpleNamespace(send_message=AsyncMock(),is_done=lambda:False,autocomplete=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))
        self.bot=SimpleNamespace(target_guild=SimpleNamespace(id=11),public_config={},latency=0.05,user=SimpleNamespace(id=55))
        with patch.dict(sys.modules,{'util.db_setup':SimpleNamespace(db=self.db)}):
            sys.modules.pop('cogs.system',None);self.module=importlib.import_module('cogs.system')
        self.cog=self.module.System(self.bot,self.db,self.root)

    async def asyncTearDown(self):
        """테스트 연결과 모듈을 정리한다."""
        sys.modules.pop('cogs.system',None);self.fixture.tearDown()

    async def test_maintenance_blocks_users_not_owner(self):
        """점검 상태를 다시 읽어 일반 사용자를 차단하고 소유자는 허용한다."""
        self.assertTrue(await allow_interaction(self.bot,self.interaction,self.root))
        set_maintenance(True,'점검 중',1,self.root)
        self.assertFalse(await allow_interaction(self.bot,self.interaction,self.root))
        self.interaction.response.send_message.assert_awaited_once()
        self.member.id=1
        self.assertTrue(await allow_interaction(self.bot,self.interaction,self.root))
        self.member.id=2;self.interaction.data={'name':'시스템상태'}
        self.assertTrue(await allow_interaction(self.bot,self.interaction,self.root))

    async def test_existing_buttons_and_modal_gate(self):
        """기존 영구·동적 버튼과 열어 둔 모달도 같은 운영 제한을 거친다."""
        tasks=[];events=[]
        store=SimpleNamespace(dispatch_view=lambda *args:events.append('button'),dispatch_modal=lambda *args:events.append('modal'),add_task=tasks.append)
        self.bot._connection=SimpleNamespace(_view_store=store)
        install_interaction_guard(self.bot,self.root);install_interaction_guard(self.bot,self.root)
        set_maintenance(True,'점검',1,self.root)
        store.dispatch_view(2,'old-button',self.interaction);store.dispatch_modal('old-modal',self.interaction,[],{})
        await asyncio.gather(*tasks);self.assertEqual(events,[])
        set_maintenance(False,'재개',1,self.root);tasks.clear()
        store.dispatch_view(2,'old-button',self.interaction);store.dispatch_modal('old-modal',self.interaction,[],{})
        await asyncio.gather(*tasks);self.assertEqual(events,['button','modal'])

    async def test_status_owner_buttons_and_info(self):
        """일반 상태에는 관리 버튼이 없고 소유자만 운영 버튼을 받는다."""
        await self.cog.show_status(self.interaction)
        kwargs=self.interaction.response.send_message.call_args.kwargs
        self.assertNotIn('view',kwargs);self.assertLess(len(kwargs['embed']),6000)
        self.member.id=1
        await self.cog.show_status(self.interaction)
        kwargs=self.interaction.response.send_message.call_args.kwargs
        self.assertEqual(len(kwargs['view'].children),3)
        self.member.id=2
        with self.assertRaises(ValueError):await kwargs['view'].interaction_check(self.interaction)
        await self.cog.show_info(self.interaction)
        self.assertIn('봇 정보',self.interaction.response.send_message.call_args.kwargs['embed'].title)

    async def test_notice_queue_keeps_later_changes(self):
        """점검 시작 공지를 처리해도 뒤에 추가된 재개 공지를 유지한다."""
        from util.system_runtime import acknowledge_notice
        first=set_maintenance(True,'시작',1,self.root)['notices'][0]['id']
        set_maintenance(False,'재개',1,self.root)
        acknowledge_notice(first,self.root)
        remaining=read_state(self.root)['notices']
        self.assertEqual(len(remaining),1);self.assertFalse(remaining[0]['enabled'])

    async def test_notice_retry_recovers_existing_message(self):
        """이미 게시된 공지는 재전송하지 않고 실패한 공지만 대기열에 남긴다."""
        state=set_maintenance(True,'시작',1,self.root);ident=state['notices'][0]['id']
        embed=discord.Embed();embed.set_footer(text='Nexus | 운영 공지 '+ident)
        message=SimpleNamespace(author=SimpleNamespace(id=55),embeds=[embed])

        async def history(**kwargs):
            """이전 게시 성공 후 상태 저장 전에 끊긴 메시지를 반환한다."""
            yield message

        channel=SimpleNamespace(history=history,send=AsyncMock())
        self.guild.get_channel=lambda ident:channel
        self.bot.get_guild=lambda ident:self.guild
        self.bot.public_config={'NATIONAL_NEWS_CHANNEL_ID':'99'}
        await self.cog.notices();channel.send.assert_not_awaited()
        self.assertEqual(read_state(self.root)['notices'],[])
        set_maintenance(False,'재개',1,self.root);channel.send.side_effect=RuntimeError('가짜 API 실패')
        with self.assertRaises(RuntimeError):await self.cog.notices()
        self.assertEqual(len(read_state(self.root)['notices']),1)
        channel.send.side_effect=None
        await self.cog.notices();self.assertEqual(read_state(self.root)['notices'],[])

    async def test_restore_selection_requires_confirmation(self):
        """선택만으로는 점검하지 않고 최종 확인해야 복원 예약을 저장한다."""
        from util.system_backup import make_backup,list_backups
        make_backup(self.root,key='chosen-point')
        self.member.id=1
        self.interaction.response.edit_message=AsyncMock();self.interaction.response.defer=AsyncMock()
        self.interaction.edit_original_response=AsyncMock()
        self.interaction.data={'values':['chosen-point']}
        view=self.module.RestoreView(self.cog,1,list_backups(self.root))
        await view.choose(self.interaction)
        self.assertFalse(read_state(self.root)['maintenance'])
        self.assertTrue(await view.interaction_check(self.interaction))
        await view.confirm.callback(self.interaction)
        state=read_state(self.root)
        self.assertTrue(state['maintenance']);self.assertEqual(state['pending_restore'],'chosen-point')


if __name__=='__main__':
    unittest.main()
