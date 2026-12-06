"""실제 Discord와 환경 파일 없이 입퇴장 카드·대기열을 검증한다."""

import io
import json
import sqlite3
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from PIL import Image, ImageDraw

from cogs.member_notices import MemberNotices
from util.member_notice_image import SIZE, card_labels, fit_text, render_member_card
from util.member_notices import migrate_member_notices, notice_channels, queue_member_notice


class MemberNoticeTests(unittest.IsolatedAsyncioTestCase):
    """독립 메모리 DB와 가짜 입퇴장 이벤트로 보존·중복·복구를 검사한다."""

    def setUp(self):
        """최소 시민 스키마와 외부 통신 없는 채널을 준비한다."""
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""CREATE TABLE departments(id INTEGER PRIMARY KEY,name TEXT);
            CREATE TABLE citizens(user_id INTEGER PRIMARY KEY,citizen_id INTEGER,department INTEGER,balance INTEGER);
            INSERT INTO departments VALUES(1,'Nexus');
            INSERT INTO citizens VALUES(123,42,1,500);""")
        migrate_member_notices(self.db)
        self.guild = SimpleNamespace(id=99, me=SimpleNamespace(guild_permissions=SimpleNamespace(view_audit_log=False)),
                                     filesize_limit=8*1024*1024)
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.send = AsyncMock(return_value=SimpleNamespace(id=456))
        self.guild.get_channel = MagicMock(return_value=self.channel)
        self.member = SimpleNamespace(id=123, guild=self.guild, display_name="홍길동", bot=False,
            joined_at=datetime(2026, 12, 5, tzinfo=timezone.utc), display_avatar=MagicMock())
        self.member.display_avatar.with_size.return_value.with_static_format.return_value.url = "https://cdn.discordapp.com/test.png"
        self.bot = SimpleNamespace(target_guild=SimpleNamespace(id=99), get_guild=MagicMock(return_value=self.guild))
        self.cog = MemberNotices(self.bot, self.db, {"welcome": 11, "departure": 12})
        self.cog.avatar_bytes = AsyncMock(return_value=None)

    def tearDown(self):
        """운영 DB와 무관한 테스트 연결을 닫는다."""
        self.db.close()

    def row(self):
        """첫 알림 상태를 읽는다."""
        return self.db.execute("SELECT * FROM member_notices ORDER BY id LIMIT 1").fetchone()

    def test_config(self):
        """두 채널은 같은 채널도 허용하고 빈 설정·잘못된 ID를 처리한다."""
        self.assertEqual(notice_channels({}), {})
        self.assertEqual(notice_channels({"WELCOME_CHANNEL_ID": "11", "LEAVE_CHANNEL_ID": "11"}),
                         {"welcome": 11, "departure": 11})
        with self.assertRaises(ValueError):
            notice_channels({"WELCOME_CHANNEL_ID": "invalid"})

    def test_snapshots_deduplicate_and_preserve_assets(self):
        """같은 가입 회차는 중복 저장하지 않고 시민번호·재산을 보존한다."""
        for _ in range(2):
            queue_member_notice(self.db, self.member, "welcome", 100)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM member_notices").fetchone()[0], 1)
        payload = json.loads(self.row()["payload"])
        self.assertEqual(payload["citizen_id"], "NR-000042")
        self.assertEqual(payload["department"], "Nexus")
        self.assertNotIn("balance", payload)
        self.assertEqual(self.db.execute("SELECT balance FROM citizens").fetchone()[0], 500)
        self.member.joined_at = datetime(2026, 12, 6, tzinfo=timezone.utc)
        queue_member_notice(self.db, self.member, "welcome", 200)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM member_notices").fetchone()[0], 2)

    async def test_new_citizen_and_other_guild(self):
        """미등록 시민을 자동 등록하지 않고 다른 서버 이벤트를 무시한다."""
        self.member.id = 789
        await self.cog.on_member_join(self.member)
        self.assertEqual(json.loads(self.row()["payload"])["citizen_id"], "미등록")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM citizens").fetchone()[0], 1)
        self.member.guild = SimpleNamespace(id=100)
        await self.cog.on_member_remove(self.member)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM member_notices").fetchone()[0], 1)

    async def test_send_and_restart_do_not_repeat_success(self):
        """완성 PNG를 첨부하고 재시작 후 성공 건을 다시 보내지 않는다."""
        queue_member_notice(self.db, self.member, "welcome", 100)
        await self.cog.flush()
        self.assertEqual(self.row()["message_id"], 456)
        attachment = self.channel.send.call_args.kwargs["file"]
        self.assertTrue(attachment.filename.endswith(".png"))
        self.assertTrue(attachment.fp.closed)
        restored = MemberNotices(self.bot, self.db, self.cog.channel_ids)
        await restored.flush()
        self.assertEqual(self.channel.send.await_count, 1)

    async def test_send_failure_and_recovery(self):
        """권한 오류를 재시도 상태로 남기고 복구 후 한 번 성공 처리한다."""
        queue_member_notice(self.db, self.member, "welcome", 100)
        self.channel.send.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "test")
        with patch("cogs.member_notices.render_member_card", return_value=b"fake-image"):
            await self.cog.flush()
            self.assertIsNone(self.row()["message_id"])
            self.assertEqual(self.row()["attempts"], 1)
            self.channel.send.side_effect = None
            await self.cog.flush()
            self.assertEqual(self.channel.send.await_count, 1)
            with self.db:
                self.db.execute("UPDATE member_notices SET next_attempt=0")
            await self.cog.flush()
        self.assertEqual(self.row()["message_id"], 456)

    async def test_disabled_backlog_does_not_block_enabled_kind(self):
        """비활성화한 환영 대기열이 퇴장 전송을 가로막지 않는다."""
        for user in range(200, 206):
            self.member.id = user
            queue_member_notice(self.db, self.member, "welcome", 100)
        queue_member_notice(self.db, self.member, "departure", 100)
        self.cog.channel_ids = {"departure": 12}
        with patch("cogs.member_notices.render_member_card", return_value=b"fake-image"):
            await self.cog.flush()
        self.channel.send.assert_awaited_once()

    async def test_wrong_channel_and_upload_limit(self):
        """음성채널·과대 파일을 전송하지 않고 실패 사유를 보존한다."""
        queue_member_notice(self.db, self.member, "welcome", 100)
        self.guild.get_channel.return_value = SimpleNamespace()
        await self.cog.flush()
        self.channel.send.assert_not_awaited()
        self.guild.get_channel.return_value = self.channel
        self.guild.filesize_limit = 1
        with self.db:
            self.db.execute("UPDATE member_notices SET next_attempt=0")
        with patch("cogs.member_notices.render_member_card", return_value=b"oversized"):
            await self.cog.flush()
        self.channel.send.assert_not_awaited()
        self.assertIn("업로드", self.row()["error"])

    async def test_departure_is_not_assumed_voluntary(self):
        """퇴장 원인을 모르는 경우 국외 이주나 강퇴로 단정하지 않는다."""
        queue_member_notice(self.db, self.member, "departure", 100)
        payload = json.loads(self.row()["payload"])
        result = await self.cog.departure_details(self.guild, self.row(), payload)
        self.assertEqual(result["departure_type"], "unknown")
        self.assertEqual(card_labels("departure", result)[0], "출국 기록")

    async def test_confirmed_ban_is_distinguished(self):
        """해당 퇴장 시각의 감사 로그로 확인한 차단만 차단 퇴장으로 표시한다."""
        queue_member_notice(self.db, self.member, "departure", 100)
        self.guild.me.guild_permissions.view_audit_log = True
        async def audit_logs(**kwargs):
            """동일 대상의 확인된 차단 기록을 제공한다."""
            yield SimpleNamespace(target=SimpleNamespace(id=123), created_at=datetime.fromtimestamp(100, timezone.utc))
        self.guild.audit_logs = audit_logs
        result = await self.cog.departure_details(self.guild, self.row(), json.loads(self.row()["payload"]))
        self.assertEqual(result["departure_type"], "ban")

    def test_card_render_and_long_name(self):
        """청록·적갈 카드의 PNG 크기·프로필 반영·긴 이름 수용을 확인한다."""
        queue_member_notice(self.db, self.member, "welcome", 100)
        payload = json.loads(self.row()["payload"])
        payload["name"] = "아주긴이름"*40
        avatar = io.BytesIO()
        Image.new("RGB", (128, 128), "red").save(avatar, format="PNG")
        colors = []
        for kind in ("welcome", "departure"):
            with Image.open(io.BytesIO(render_member_card(kind, payload, avatar.getvalue()))) as card:
                self.assertEqual(card.size, SIZE)
                self.assertEqual(card.format, "PNG")
                self.assertEqual(card.getpixel((200, 600)), (255, 0, 0))
                colors.append(card.getpixel((60, 80)))
        self.assertNotEqual(*colors)
        draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
        text, font = fit_text(draw, payload["name"], 389)
        self.assertLessEqual(draw.textlength(text, font=font), 389)

    async def test_untrusted_avatar_url_is_not_fetched(self):
        """Discord CDN 이외 주소는 내려받지 않는다."""
        cog = MemberNotices(self.bot, self.db, {})
        self.assertIsNone(await cog.avatar_bytes("http://127.0.0.1/private"))

    async def test_worker_lifecycle(self):
        """재접속에 중복 작업을 시작하지 않고 해제 시 종료한다."""
        worker = MagicMock()
        worker.is_running.side_effect = [False, True]
        with patch.object(self.cog, "delivery_worker", worker):
            await self.cog.on_ready()
            await self.cog.on_ready()
            self.cog.cog_unload()
        worker.start.assert_called_once()
        worker.cancel.assert_called_once()
