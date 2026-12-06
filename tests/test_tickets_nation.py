"""임시 공개 설정·DB·가짜 Discord로 민원과 국가 표시를 검증한다."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs.nation import Nation
from cogs.tickets import Tickets
from util.nation import apply_revolution_success, ensure_republic, migrate_nation, nation_labels
from util.public_config import load_public_config, update_public_config
from util.tickets import migrate_tickets, ticket_config, ticket_overwrites, ticket_staff


async def empty_history(**kwargs):
    """가짜 채널에 이전 안내 메시지가 없는 경우를 제공한다."""
    for item in ():
        yield item


class TicketNationTests(unittest.IsolatedAsyncioTestCase):
    """비밀 파일·실제 서버·운영 DB에 접근하지 않는 회귀 검사다."""

    def setUp(self):
        """임시 설정과 국가·민원 최소 스키마를 준비한다."""
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)/"config.json"
        self.path.write_text(json.dumps({"NATION_NAME":"Nexus", "REPUBLIC_NUMBER":1,
            "NATION_STATS_CHANNEL_ID":"90", "KEEP":"preserved"}),encoding="utf-8")
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""CREATE TABLE republics(id INTEGER PRIMARY KEY,generation INTEGER UNIQUE,name TEXT,king_id INTEGER,established_at INTEGER,ended_at INTEGER,end_reason TEXT,is_active INTEGER);
            CREATE UNIQUE INDEX active ON republics(is_active) WHERE is_active=1;
            CREATE TABLE revolutions(id INTEGER PRIMARY KEY,republic_id INTEGER,status TEXT,ended_at INTEGER);
            CREATE TABLE history(id INTEGER PRIMARY KEY,republic_id INTEGER,event_type TEXT,title TEXT,description TEXT,related_id INTEGER,created_at INTEGER);
            CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT,description TEXT);""")
        migrate_nation(self.db)
        migrate_tickets(self.db)
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id, self.guild.owner_id = 99, 1
        self.guild.name, self.guild.description = "old", "old"
        self.guild.features = ["COMMUNITY"]
        self.guild.edit = AsyncMock()
        self.guild.default_role = MagicMock(spec=discord.Role)
        self.role = MagicMock(spec=discord.Role)
        self.role.id, self.role.mention = 9, "<@&9>"
        self.role.is_default.return_value = False
        self.guild.get_role.return_value = self.role
        self.member = MagicMock(spec=discord.Member)
        self.member.id, self.member.guild, self.member.roles, self.member.bot = 2, self.guild, [], False
        self.guild.owner = MagicMock(spec=discord.Member)
        self.guild.me = MagicMock(spec=discord.Member)
        self.guild.get_member.return_value = self.member
        self.category = MagicMock(spec=discord.CategoryChannel)
        self.category.id = 77
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id, self.channel.guild, self.channel.mention = 88, self.guild, "<#88>"
        self.channel.category_id = 77
        self.channel.edit = AsyncMock()
        self.channel.send = AsyncMock(return_value=SimpleNamespace(id=500))
        self.channel.delete = AsyncMock()
        self.channel.history = empty_history
        self.voice = MagicMock(spec=discord.VoiceChannel)
        self.voice.name = "old"
        self.voice.overwrites_for.return_value = discord.PermissionOverwrite(connect=False)
        self.voice.edit = AsyncMock()
        self.guild.get_channel.side_effect = {77:self.category,88:self.channel,90:self.voice}.get
        self.guild.fetch_channels = AsyncMock(return_value=[])
        self.guild.create_text_channel = AsyncMock(return_value=self.channel)
        self.bot = SimpleNamespace(target_guild=SimpleNamespace(id=99), public_config={},
            user=SimpleNamespace(id=999),get_guild=MagicMock(return_value=self.guild), add_view=MagicMock())
        self.config = ticket_config({"TICKET_CHANNEL_ID":"55", "TICKET_CATEGORY_ID":"77",
            "TICKET_ADMIN_ROLE_IDS":["9"], "TICKET_TYPES":[{"kind":"민원","name":"시스템 문의","value":"civil-01"}]})
        self.cog = Tickets(self.bot,self.db,self.config)
        self.interaction = SimpleNamespace(id=123,guild_id=99,guild=self.guild,user=self.member,channel_id=55,
            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))

    def tearDown(self):
        """임시 데이터와 View를 정리한다."""
        self.cog.intake_view.stop()
        self.cog.delete_view.stop()
        self.db.close()
        self.temp.cleanup()

    def test_public_config_atomic_and_secret_rejection(self):
        """공개 키 변경은 기존 값을 유지하고 비밀 키는 저장 전에 거부한다."""
        update_public_config({"REPUBLIC_NUMBER":2},self.path)
        self.assertEqual(load_public_config(self.path)["KEEP"],"preserved")
        self.assertEqual(load_public_config(self.path)["REPUBLIC_NUMBER"],"2")
        before=self.path.read_bytes()
        with self.assertRaises(ValueError):
            update_public_config({"ORBIT_BOT_TOKEN":"fake"},self.path)
        self.assertEqual(self.path.read_bytes(),before)

    def test_ticket_types_and_privacy(self):
        """권한 상속을 차단하고 접수자·국왕·봇·지정 역할만 명시 허용한다."""
        overwrites=ticket_overwrites(self.guild,self.member,[self.role])
        self.assertIs(overwrites[self.guild.default_role].view_channel,False)
        self.assertIs(overwrites[self.member].send_messages,True)
        self.assertIs(overwrites[self.role].view_channel,True)
        self.assertFalse(ticket_staff(self.member,[9]))
        self.member.roles=[self.role]
        self.assertTrue(ticket_staff(self.member,[9]))
        self.member.roles=[]
        self.member.id=1
        self.assertTrue(ticket_staff(self.member,[]))
        with self.assertRaises(ValueError):
            ticket_config({"TICKET_TYPES":[{"kind":"민원","name":"x","value":"same"}]*2})

    async def test_creation_replay_and_staff_mentions(self):
        """같은 요청 재실행 시 채널·담당자 알림을 중복 생성하지 않는다."""
        await self.cog.create_ticket(self.interaction,"civil-01")
        await self.cog.create_ticket(self.interaction,"civil-01")
        self.guild.create_text_channel.assert_awaited_once()
        self.assertEqual(self.guild.create_text_channel.call_args.args[0],"민원-000001")
        self.channel.send.assert_awaited_once()
        content=self.channel.send.call_args.kwargs["content"]
        self.assertIn("<@1>",content)
        self.assertIn("<@&9>",content)
        self.assertFalse(self.channel.send.call_args.kwargs["allowed_mentions"].everyone)

    async def test_partial_creation_recovers_topic_marker(self):
        """생성 후 DB 저장 전 중단된 채널을 주제 표식으로 재사용한다."""
        self.channel.topic="nexus-ticket:99:1"
        self.guild.fetch_channels.return_value=[self.channel]
        await self.cog.create_ticket(self.interaction,"civil-01")
        self.guild.create_text_channel.assert_not_awaited()

    async def test_delete_requires_configured_staff_and_waits_ten_seconds(self):
        """일반 사용자의 삭제를 막고 저장된 10초 예약을 재시작 후 집행한다."""
        await self.cog.create_ticket(self.interaction,"civil-01")
        self.interaction.channel_id=88
        self.interaction.message=SimpleNamespace(id=500,edit=AsyncMock())
        with self.assertRaises(ValueError):
            await self.cog.schedule_delete(self.interaction)
        self.member.roles=[self.role]
        with patch("cogs.tickets.time.time",return_value=100):
            await self.cog.schedule_delete(self.interaction)
        self.assertEqual(self.db.execute("SELECT delete_at FROM service_tickets").fetchone()[0],110)
        restored=Tickets(self.bot,self.db,self.config)
        with patch("cogs.tickets.time.time",return_value=109):
            await restored.delete_due()
        self.channel.delete.assert_not_awaited()
        with patch("cogs.tickets.time.time",return_value=110):
            await restored.delete_due()
            await restored.delete_due()
        self.channel.delete.assert_awaited_once()
        self.assertEqual(self.db.execute("SELECT status FROM service_tickets").fetchone()[0],"closed")
        restored.intake_view.stop()
        restored.delete_view.stop()

    async def test_wrong_guild_and_nonintake_message_are_rejected(self):
        """다른 서버·다른 채널의 메뉴로 접수할 수 없다."""
        self.interaction.guild_id=100
        with self.assertRaises(ValueError):
            await self.cog.create_ticket(self.interaction,"civil-01")
        self.interaction.guild_id=99
        self.interaction.channel_id=56
        with self.assertRaises(ValueError):
            await self.cog.create_ticket(self.interaction,"civil-01")
        self.guild.create_text_channel.assert_not_awaited()

    def test_revolution_success_is_idempotent_and_keeps_king(self):
        """확정된 성공만 차수를 증가시키고 왕실 지위와 중복 역사 기록을 보호한다."""
        config=load_public_config(self.path)
        old=ensure_republic(self.db,config,1,100)
        with self.db:
            self.db.execute("INSERT INTO revolutions VALUES(1,?,'recruiting',NULL)",(old["id"],))
        with self.assertRaises(ValueError):
            apply_revolution_success(self.db,1,config,200)
        with self.db:
            self.db.execute("UPDATE revolutions SET status='success',ended_at=200 WHERE id=1")
        self.assertEqual(apply_revolution_success(self.db,1,config,200),2)
        self.assertEqual(apply_revolution_success(self.db,1,config,201),2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM history").fetchone()[0],1)
        active=self.db.execute("SELECT * FROM republics WHERE is_active=1").fetchone()
        self.assertEqual((active["generation"],active["king_id"]),(2,1))

    async def test_config_recovery_and_server_names(self):
        """DB 성공 후 설정 저장 전 중단도 복구하고 서버·설명·통계 채널을 갱신한다."""
        old=ensure_republic(self.db,load_public_config(self.path),1,100)
        with self.db:
            self.db.execute("INSERT INTO revolutions VALUES(1,?,'success',200)",(old["id"],))
        apply_revolution_success(self.db,1,load_public_config(self.path),200)
        cog=Nation(self.bot,self.db,self.path)
        await cog.sync()
        self.assertEqual(load_public_config(self.path)["REPUBLIC_NUMBER"],"2")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM history").fetchone()[0],1)
        self.assertEqual(self.guild.edit.call_args_list[0].kwargs["name"],"Nexus 제2공화국")
        self.assertEqual(self.guild.edit.call_args_list[1].kwargs["description"],"Nexus 제2공화국")
        self.voice.edit.assert_awaited_once_with(name="Nexus제2공화국 통계",reason="공화국 국가 표시 동기화")

    def test_templates(self):
        """표시 템플릿과 잘못된 차수·미확정 변수를 검증한다."""
        self.assertEqual(nation_labels({"NATION_NAME":"Nexus","REPUBLIC_NUMBER":"3"})["title"],"Nexus 제3공화국")
        self.assertEqual(nation_labels({"NATION_NAME":"Nexus","REPUBLIC_NUMBER":"3"})["channel"],"Nexus제3공화국 통계")
        with self.assertRaises(ValueError):
            nation_labels({"NATION_NAME":"Nexus","REPUBLIC_NUMBER":"-1"})
        with self.assertRaises(ValueError):
            nation_labels({"NATION_NAME":"Nexus","NATION_DESCRIPTION_TEMPLATE":"{unknown}"})

    async def test_delete_failure_and_forged_button(self):
        """다른 메시지의 삭제 조작을 거부하고 권한 오류의 재시도 시각을 보존한다."""
        await self.cog.create_ticket(self.interaction,"civil-01")
        self.member.roles=[self.role]
        self.interaction.channel_id=88
        self.interaction.message=SimpleNamespace(id=999,edit=AsyncMock())
        with self.assertRaises(ValueError):
            await self.cog.schedule_delete(self.interaction)
        self.interaction.message.id=500
        with patch("cogs.tickets.time.time",return_value=100):
            await self.cog.schedule_delete(self.interaction)
        self.channel.delete.side_effect=discord.Forbidden(SimpleNamespace(status=403,reason="Forbidden"),"test")
        with patch("cogs.tickets.time.time",return_value=110):
            await self.cog.delete_due()
            await self.cog.delete_due()
        self.channel.delete.assert_awaited_once()
        row=self.db.execute("SELECT status,retry_at FROM service_tickets").fetchone()
        self.assertEqual((row["status"],row["retry_at"]),("closing",140))

    async def test_country_write_failure_recovers_without_second_increment(self):
        """설정 저장 실패 뒤 같은 성공을 중복 반영하지 않고 다음 시도에 복구한다."""
        old=ensure_republic(self.db,load_public_config(self.path),1,100)
        with self.db:
            self.db.execute("INSERT INTO revolutions VALUES(1,?,'success',200)",(old["id"],))
        cog=Nation(self.bot,self.db,self.path)
        with patch.dict(Nation.sync.__globals__, {"update_public_config": MagicMock(side_effect=OSError("test"))}):
            with self.assertRaises(OSError):
                await cog.sync()
        self.guild.edit.assert_not_awaited()
        await cog.sync()
        self.assertEqual(load_public_config(self.path)["REPUBLIC_NUMBER"],"2")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM history").fetchone()[0],1)

    def test_atomic_config_failure_preserves_previous_file(self):
        """원자적 교체 실패가 원래 공개 설정이나 임시 파일을 남기지 않는지 확인한다."""
        before=self.path.read_bytes()
        with patch("util.public_config.os.replace",side_effect=OSError("test")):
            with self.assertRaises(OSError):
                update_public_config({"REPUBLIC_NUMBER":2},self.path)
        self.assertEqual(self.path.read_bytes(),before)
        self.assertEqual(list(Path(self.temp.name).glob('*.tmp')),[])
