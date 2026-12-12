"""운영 데이터와 Discord 접속 없이 우클릭 신고를 검증한다."""

import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,MagicMock

import discord
from cogs.tickets import Tickets,ReportModal
from util.tickets import migrate_tickets,ticket_config


async def empty_history(**kwargs):
    """가짜 접수 채널의 빈 메시지 기록을 제공한다."""
    for item in ():yield item


class ContextReportTests(unittest.IsolatedAsyncioTestCase):
    """기존 민원 가짜 서버를 재사용해 신고 개인정보와 중복 복구를 확인한다."""

    def setUp(self):
        """운영 DB를 임포트하지 않는 공통 임시 환경을 준비한다."""
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row;migrate_tickets(self.db)
        guild=MagicMock(spec=discord.Guild);guild.id=99;guild.owner_id=1
        guild.default_role=MagicMock(spec=discord.Role);guild.owner=MagicMock(spec=discord.Member);guild.me=MagicMock(spec=discord.Member)
        role=MagicMock(spec=discord.Role);role.id=9;role.mention='<@&9>';role.is_default.return_value=False;guild.get_role.return_value=role
        member=MagicMock(spec=discord.Member);member.id=2;member.guild=guild;member.roles=[];member.bot=False;guild.get_member.return_value=member
        category=MagicMock(spec=discord.CategoryChannel);category.id=77
        channel=MagicMock(spec=discord.TextChannel);channel.id=88;channel.guild=guild;channel.mention='<#88>';channel.category_id=77
        channel.send=AsyncMock(return_value=SimpleNamespace(id=500));channel.edit=AsyncMock();channel.history=empty_history
        guild.get_channel.side_effect={77:category,88:channel}.get;guild.fetch_channels=AsyncMock(return_value=[]);guild.create_text_channel=AsyncMock(return_value=channel)
        bot=SimpleNamespace(target_guild=SimpleNamespace(id=99),user=SimpleNamespace(id=999))
        config=ticket_config(dict(TICKET_CATEGORY_ID='77',TICKET_ADMIN_ROLE_IDS=['9']))
        self.cog=Tickets(bot,self.db,config)
        self.fixture=SimpleNamespace(guild=guild,channel=channel,bot=bot,config=config)
        self.interaction=SimpleNamespace(id=123,guild_id=99,guild=guild,user=member,channel_id=55,
            response=SimpleNamespace(defer=AsyncMock(),send_modal=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))

    def tearDown(self):
        """가짜 View와 임시 파일을 정리한다."""
        self.cog.intake_view.stop();self.cog.delete_view.stop();self.db.close()

    async def test_message_context_captures_evidence_without_reported_user_access(self):
        """공식 메시지 메뉴에서 대상을 고정하고 비공개 접수 채널만 만든다."""
        message=MagicMock(spec=discord.Message)
        message.guild=self.fixture.guild;message.channel=self.fixture.channel
        message.author=SimpleNamespace(id=456);message.id=789;message.jump_url='https://discord.com/channels/99/88/789'
        message.content='접수 당시 내용';message.attachments=[]
        self.fixture.channel.permissions_for.return_value=SimpleNamespace(view_channel=True,read_message_history=True)
        await self.cog.report_message(self.interaction,message)
        modal=self.interaction.response.send_modal.call_args.args[0]
        self.assertIsInstance(modal,ReportModal);self.assertEqual(modal.target['target_id'],456)
        await self.cog.submit_report(self.interaction,modal.request,modal.target,'규칙 위반','확인 요청','')
        overwrites=self.fixture.guild.create_text_channel.call_args.kwargs['overwrites']
        self.assertFalse(any(getattr(member,'id',None)==456 for member in overwrites))
        row=self.db.execute('SELECT * FROM service_tickets').fetchone()
        self.assertEqual(json.loads(row['report_json'])['content'],'접수 당시 내용')
        text=str(self.fixture.channel.send.call_args.kwargs['embed'].to_dict())
        self.assertIn('원본 메시지 보기',text);self.assertIn('확인 요청',text)

    async def test_duplicate_submission_does_not_repeat_channel_or_staff_notification(self):
        """동일 입력창 재전송은 같은 접수번호·채널·관리자 알림을 재사용한다."""
        target=dict(source='user',target_id=456,target_name='대상 사용자')
        for number in range(2):await self.cog.submit_report(self.interaction,'report-1',target,'욕설 및 비방','설명','')
        self.assertEqual(self.db.execute('SELECT count(*) FROM service_tickets').fetchone()[0],1)
        self.fixture.guild.create_text_channel.assert_awaited_once();self.fixture.channel.send.assert_awaited_once()
        self.assertEqual(self.cog.report_message_menu.type,discord.AppCommandType.message)
        self.assertEqual(self.cog.report_user_menu.type,discord.AppCommandType.user)

    async def test_partial_failure_preserves_report_for_restart_recovery(self):
        """채널 생성 후 안내 실패 시 새 Cog가 저장된 설명으로 접수를 복구한다."""
        self.fixture.channel.send.side_effect=RuntimeError('가짜 전송 실패')
        target=dict(source='user',target_id=456,target_name='대상')
        with self.assertRaises(RuntimeError):await self.cog.submit_report(self.interaction,'recover',target,'사기','보존할 설명','자료')
        row=self.db.execute('SELECT * FROM service_tickets').fetchone()
        self.assertEqual(row['status'],'creating')
        self.fixture.channel.send.side_effect=None
        restored=Tickets(self.fixture.bot,self.db,self.fixture.config)
        try:await restored.provision(self.fixture.guild,row)
        finally:restored.intake_view.stop();restored.delete_view.stop()
        self.fixture.guild.create_text_channel.assert_awaited_once()
        self.assertIn('보존할 설명',str(self.fixture.channel.send.call_args.kwargs['embed'].to_dict()))

    async def test_invalid_empty_report_and_other_guild_are_rejected(self):
        """빈 설명과 다른 서버의 요청은 기록·채널 생성 전에 차단한다."""
        target=dict(source='user',target_id=456,target_name='대상')
        with self.assertRaises(ValueError):await self.cog.submit_report(self.interaction,'empty',target,'유형','  ','')
        self.interaction.guild_id=100
        with self.assertRaises(ValueError):await self.cog.submit_report(self.interaction,'wrong',target,'유형','설명','')
        self.assertEqual(self.db.execute('SELECT count(*) FROM service_tickets').fetchone()[0],0)

    async def test_migration_preserves_existing_ticket_and_embed_limits(self):
        """기존 접수를 보존하고 긴 신고도 Discord 임베드 제한 안에 표시한다."""
        await self.cog.submit_report(self.interaction,'long',dict(source='message',target_id=456,target_name='대상',
            message_url='https://discord.com/channels/99/88/789',message_id=789,channel_id=88,content='*'*4000,
            attachments=['파일 '*300]*10),'유형','*'*1500,'*'*800)
        self.db.execute('ALTER TABLE service_tickets DROP COLUMN report_json');self.db.commit()
        migrate_tickets(self.db)
        row=self.db.execute('SELECT * FROM service_tickets').fetchone()
        self.assertEqual(row['request_id'],'long')
        embed=self.fixture.channel.send.call_args.kwargs['embed']
        self.assertLessEqual(len(embed),6000)
        self.assertTrue(all(len(field.value)<=1024 for field in embed.fields))
        self.assertEqual(json.loads(row['report_json']),{})
