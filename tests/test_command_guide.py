"""명령 설명과 관리자 채널 공통 검사를 운영 봇 없이 확인한다."""

from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,Mock

import discord
from discord import app_commands
from util.command_guide import apply_command_guide,require_admin,command_entry


class GuideTests(unittest.IsolatedAsyncioTestCase):
    """일반 명령을 막지 않고 관리 명령만 전용 채널로 제한한다."""

    async def test_channel_guard(self):
        """옛 전용 채널 설정이 남아 있어도 관리자 권한만 요구한다."""
        config={'ADMIN_COMMAND_CHANNEL_ID':'123','TICKET_ADMIN_ROLE_IDS':[]}
        member=Mock(spec=discord.Member);member.id=1;member.bot=False
        member.guild=SimpleNamespace(owner_id=1);member.guild_permissions=SimpleNamespace(administrator=True);member.roles=[]
        interaction=SimpleNamespace(guild_id=11,user=member,channel_id=99)
        require_admin(interaction,config,11)
        interaction.channel_id=123;require_admin(interaction,config,11)
        member.id=2;member.guild_permissions.administrator=False
        with self.assertRaises(ValueError):require_admin(interaction,config,11)

    async def test_metadata_usage_and_parameters(self):
        """관리자 여부와 실제 필수·선택 인자를 설명 및 사용법에 반영한다."""
        async def callback(interaction:discord.Interaction,이벤트번호:int,reason:str=''):
            """모의 이벤트 수정 명령이다."""
        group=app_commands.Group(name='이벤트',description='이벤트')
        command=app_commands.Command(name='수정',description='행사 내용을 수정합니다.',callback=callback)
        group.add_command(command)
        tree=SimpleNamespace(get_commands=lambda **kwargs:[group])
        apply_command_guide(tree,None);apply_command_guide(tree,None)
        self.assertEqual(command.description.count('[관리자 전용]'),1)
        self.assertTrue(all(parameter.description!='…' for parameter in command.parameters))
        entry=command_entry(command)
        self.assertIn('<이벤트번호>',entry['usage']);self.assertIn('[reason]',entry['usage'])


if __name__=='__main__':
    unittest.main()
