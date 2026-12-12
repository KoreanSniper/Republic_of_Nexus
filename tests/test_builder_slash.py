"""관리자용 슬래시 제작과 기존 저장소 호환성을 검사한다."""

import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,Mock

import discord

from cogs.message_builder import MessageBuilder
from util.content_schema import STATEMENTS


class BuilderSlashTests(unittest.IsolatedAsyncioTestCase):
    """실제 채널이나 원본 메시지 없이 초안과 관리자 제한을 확인한다."""

    async def asyncSetUp(self):
        """메시지 제작에 필요한 실제 스키마와 관리자 대역을 준비한다."""
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        for sql in STATEMENTS:self.db.execute(sql)
        self.bot=SimpleNamespace(target_guild=discord.Object(id=11),public_config={'ADMIN_COMMAND_CHANNEL_ID':'123','TICKET_ADMIN_ROLE_IDS':[]})
        self.cog=MessageBuilder(self.bot,self.db)
        self.member=Mock(spec=discord.Member);self.member.id=1;self.member.bot=False
        self.member.guild=SimpleNamespace(owner_id=1);self.member.guild_permissions=SimpleNamespace(administrator=True)
        self.member.roles=[]
        self.channel=SimpleNamespace(guild=SimpleNamespace(id=11),id=456,permissions_for=lambda member:SimpleNamespace(view_channel=True,send_messages=True))
        self.interaction=SimpleNamespace(guild_id=11,channel_id=123,user=self.member,id=999,response=SimpleNamespace(send_modal=AsyncMock()))

    async def asyncTearDown(self):
        """테스트 전용 DB를 닫는다."""
        self.db.close()

    async def test_slash_names_and_virtual_source(self):
        """우클릭 메뉴를 없애고 실제 원본 없이도 새 Embed 초안을 만든다."""
        self.assertFalse(hasattr(self.cog,'menus'))
        self.assertEqual({command.name for command in self.cog.messages.commands},{'임베드','버튼','선택메뉴'})
        await self.cog.embed_menu.callback(self.cog,self.interaction,self.channel,None)
        self.interaction.response.send_modal.assert_awaited_once()
        row=self.db.execute('SELECT channel_id,source_message_id FROM user_messages').fetchone()
        self.assertEqual((row['channel_id'],row['source_message_id']),(456,-999))

    async def test_editor_allows_other_channels(self):
        """관리자이면 전용 채널 설정과 관계없이 제작을 시작할 수 있다."""
        self.interaction.channel_id=456
        self.cog.require_editor(self.interaction)
        self.interaction.channel_id=123;self.cog.require_editor(self.interaction)

    async def test_non_admin_is_rejected(self):
        """일반 시민은 관리 채널에서도 제작 권한을 얻지 않는다."""
        self.member.id=2;self.member.guild_permissions.administrator=False
        with self.assertRaises(ValueError):self.cog.require_editor(self.interaction)


if __name__=='__main__':
    unittest.main()
