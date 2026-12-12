"""실제 DB·환경 파일·Discord 접속 없이 기초 경제와 형기 처리를 검증한다."""

import asyncio
import copy
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from datetime import datetime, timezone

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
SANDBOX = tempfile.TemporaryDirectory(prefix="nexus-basic-")
ORIGINAL_CWD = os.getcwd()
os.chdir(SANDBOX.name)
from util.db_setup import db as template_db
from util.economy import move_money, open_account, close_account_period, process_next_day, next_midnight, transfer
from util.fines import levy_fine, migrate_fines, reduce_fines
from util.moderation import transaction
from util.sentence_time import parse_sentence_time
import discord

migrate_fines(template_db)
SCHEMA = "\n".join(template_db.iterdump())


def tearDownModule():
    """임시 연결과 작업 폴더를 정리한다."""
    template_db.close()
    os.chdir(ORIGINAL_CWD)
    SANDBOX.cleanup()


class Basics(unittest.TestCase):
    """테스트마다 독립된 메모리 DB로 원자성·재시도·환불을 확인한다."""

    def test_automated_edits_do_not_fetch_messages(self):
        """ORBIT 같은 봇의 수정 이벤트는 감사·채팅 검사 모두 GET 없이 제외한다."""
        from cogs.audit_logs import AuditLogs
        from cogs.moderation import Moderation
        async def check():
            """가짜 봇 작성자 정보를 가진 이벤트를 두 Cog에 전달한다."""
            bot = SimpleNamespace(target_guild=SimpleNamespace(id=99),message_log_channel_id=None,
                command_log_channel_id=None,punishment_channel_id=None,get_channel=Mock(),fetch_channel=AsyncMock())
            payload = SimpleNamespace(guild_id=99,channel_id=88,message_id=777,cached_message=None,
                                      data={"content":"","author":{"id":"123","bot":True}})
            await AuditLogs(bot).on_raw_message_edit(payload)
            await Moderation(bot).on_raw_message_edit(payload)
            payload.data = {"content":""}
            await AuditLogs(bot).on_raw_message_edit(payload)
            await Moderation(bot).on_raw_message_edit(payload)
            bot.get_channel.assert_not_called()
            bot.fetch_channel.assert_not_awaited()
        asyncio.run(check())

    def test_edit_fetch_is_shared_but_human_edits_stay_fresh(self):
        """동일 수정은 한 번 조회하고 다음 사람 수정에는 새 메시지를 조회한다."""
        from util.message_edits import edited_message,ignore_automated_edit
        async def check():
            """공유 조회와 봇 확인 후 재조회 방지를 확인한다."""
            message = SimpleNamespace(id=777,author=SimpleNamespace(bot=False),webhook_id=None)
            channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message))
            bot = SimpleNamespace(get_channel=lambda ident:channel)
            payload = SimpleNamespace(channel_id=88,message_id=777,cached_message=None,data={"content":"하나"})
            first,second = await asyncio.gather(edited_message(bot,payload),edited_message(bot,payload))
            self.assertIs(first,second)
            self.assertEqual(channel.fetch_message.await_count,1)
            payload.data = {"content":"둘"}
            await edited_message(bot,payload)
            self.assertEqual(channel.fetch_message.await_count,2)
            message.author.bot = True
            payload.data = {"content":"셋"}
            await edited_message(bot,payload)
            self.assertTrue(ignore_automated_edit(bot,payload))
            await edited_message(bot,payload)
            self.assertEqual(channel.fetch_message.await_count,3)
        asyncio.run(check())

    def setUp(self):
        """빈 테스트 DB와 가짜 서버·집행자·시민을 만든다."""
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.stamp = int(time.time())
        self.guild = SimpleNamespace(id=99, owner_id=1, me=SimpleNamespace())
        self.actor = Mock(spec=discord.Member)
        self.actor.id, self.actor.guild, self.actor.roles = 1, self.guild, []
        self.target = Mock(spec=discord.Member)
        self.target.id, self.target.guild, self.target.roles, self.target.bot = 101, self.guild, [], False
        self.interaction = SimpleNamespace(id=1001, user=self.actor, guild=self.guild, guild_id=99, channel_id=88)
        open_account(self.db, 101, 1, "open101", self.stamp)
        open_account(self.db, 102, 1, "open102", self.stamp)

    def tearDown(self):
        """테스트 전용 메모리 DB를 닫는다."""
        self.db.close()

    def fund(self, amount, account="user:101"):
        """명시적인 발행 거래로 테스트 자금을 준비한다."""
        with transaction(self.db) as cursor:
            move_money(cursor, "mint", account, amount, "issuance", "test-fund", self.stamp)

    def balance(self, user=101):
        """현재 테스트 시민의 잔액을 읽는다."""
        return self.db.execute("SELECT balance FROM citizens WHERE user_id=?", (user,)).fetchone()[0]

    def test_time(self):
        """시간 초과 단위·30일 개월·무기징역·잘못된 입력을 확인한다."""
        self.assertEqual(parse_sentence_time("72S").normalized(), "1M 12S")
        self.assertEqual(parse_sentence_time("30D").normalized(), "1Mo")
        self.assertEqual(parse_sentence_time("1Mo 2D").total_seconds(), 32 * 86400)
        self.assertEqual(parse_sentence_time("-1").total_seconds(), -1)
        for value in ("", "0S", "-1 2D", "12X", "1.2H"):
            with self.assertRaises(ValueError):
                parse_sentence_time(value)

    def test_transfer_and_duplicate(self):
        """조세 폐지 이후 송금과 중복 요청의 잔액 보존을 확인한다."""
        self.fund(1500)
        first = transfer(self.db, 101, 102, 1000, "transfer-test", self.stamp)
        second = transfer(self.db, 101, 102, 1000, "transfer-test", self.stamp)
        self.assertEqual(first, second)
        self.assertEqual((self.balance(), self.balance(102)), (500, 1000))
        self.assertEqual(self.db.execute("SELECT balance FROM treasury").fetchone()[0], 0)

    def test_fine_partial_and_duplicate(self):
        """부분 징수·미납·요청 재전송 시 중복 차감 방지를 확인한다."""
        self.fund(40)
        result, created = levy_fine(self.db, self.interaction, self.target, 100, "테스트", self.stamp, 99)
        self.assertTrue(created)
        self.assertEqual((result["paid"], result["due"], self.balance()), (40, 60, 0))
        repeated, created = levy_fine(self.db, self.interaction, self.target, 100, "테스트", self.stamp, 99)
        self.assertFalse(created)
        self.assertEqual(result, repeated)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM financial_fines").fetchone()[0], 1)

    def test_audit_command_embeds(self):
        """명령 단계 로그의 phase 오류를 재현하고 시작 표시 생략과 완료 표시를 확인한다."""
        from cogs.audit_logs import AuditLogs
        async def build():
            """실제 채널을 사용하지 않고 모든 명령 단계 임베드를 만든다."""
            cog = AuditLogs(SimpleNamespace())
            payload = {"user_id": 101, "channel_id": 88, "interaction_id": 1001, "command": "계좌 잔액", "at": self.stamp}
            self.assertIsNone(cog.build_embed("command", {**payload, "phase": "started"}))
            for phase in ("completed", "failed", "partial", "confirmation"):
                embed = cog.build_embed("command", {**payload, "phase": phase})
                self.assertEqual(embed.title, "⌨️ 명령어 사용 로그")
                self.assertTrue(embed.to_dict()["fields"])
        asyncio.run(build())

    def test_audit_queue_skips_start_and_continues(self):
        """시작 로그는 빈 메시지 없이 처리하고 잘못된 한 건이 완료 로그를 막지 않는지 확인한다."""
        from cogs.audit_logs import AuditLogs
        from util.audit_logs import enqueue_audit
        async def flush():
            """가짜 로그 채널로 미전송 대기열을 처리한다."""
            channel = Mock(spec=discord.TextChannel)
            channel.guild = SimpleNamespace(id=99)
            channel.send = AsyncMock(return_value=SimpleNamespace(id=555))
            bot = SimpleNamespace(message_log_channel_id=88, command_log_channel_id=88, target_guild=SimpleNamespace(id=99),
                                  get_channel=lambda ident: channel)
            cog = AuditLogs(bot)
            payload = {"user_id": 101, "channel_id": 88, "interaction_id": 1001, "command": "계좌 잔액", "at": self.stamp}
            with transaction(self.db) as cursor:
                enqueue_audit(cursor, "a-start", "command", {**payload, "phase": "started"})
                enqueue_audit(cursor, "b-bad", "command", {})
                enqueue_audit(cursor, "c-result", "command", {**payload, "phase": "completed"})
            with patch("cogs.audit_logs.db", self.db), self.assertLogs("cogs.audit_logs", level="WARNING"):
                await cog.flush()
            channel.send.assert_awaited_once()
            self.assertIsNotNone(channel.send.call_args.kwargs["embed"])
            rows = {row["event_key"]: row for row in self.db.execute("SELECT * FROM audit_log_outbox")}
            self.assertIsNotNone(rows["a-start"]["delivered_at"])
            self.assertIsNone(rows["a-start"]["message_id"])
            self.assertEqual(rows["b-bad"]["attempts"], 1)
            self.assertIsNotNone(rows["c-result"]["delivered_at"])
        asyncio.run(flush())

    def test_treasury_payment_conserves_currency(self):
        """국고 지급은 화폐를 발행하지 않으며 중복 요청도 한 번만 출금하는지 확인한다."""
        from util.treasury import pay_from_treasury
        self.fund(1000, "treasury")
        first = pay_from_treasury(self.db, 1, 101, 100, "복지 지급", "payment:1", self.stamp)
        second = pay_from_treasury(self.db, 1, 101, 100, "복지 지급", "payment:1", self.stamp)
        self.assertEqual(first, second)
        self.assertEqual(self.balance(), 100)
        self.assertEqual(self.db.execute("SELECT balance FROM treasury").fetchone()[0], 900)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type='treasury_payment'").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM admin_logs WHERE action='국고 지급'").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT total_income FROM citizens WHERE user_id=101").fetchone()[0], 0)

    def test_treasury_payment_rollback(self):
        """국고 부족·미등록 계좌·빈 사유는 부분 지급이나 신규 발행 없이 거부하는지 확인한다."""
        from util.treasury import pay_from_treasury
        self.fund(50, "treasury")
        for target, amount, reason in ((101, 100, "부족"), (999, 10, "미등록"), (101, 10, " ")):
            with self.assertRaises(ValueError):
                pay_from_treasury(self.db, 1, target, amount, reason, f"payment:{target}:{amount}", self.stamp)
        self.assertEqual(self.balance(), 0)
        self.assertEqual(self.db.execute("SELECT balance FROM treasury").fetchone()[0], 50)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type='treasury_payment'").fetchone()[0], 0)

    def test_treasury_mint_burn_and_payment(self):
        """국고 조정만 총 화폐량을 바꾸고 지급은 시민으로 이동만 하는지 확인한다."""
        from util.economy import treasury_issuance
        from util.treasury import pay_from_treasury
        treasury_issuance(self.db, 1, 1000, "mint", "test", "mint1", self.stamp)
        pay_from_treasury(self.db, 1, 101, 100, "test", "pay1", self.stamp)
        treasury_issuance(self.db, 1, 50, "burn", "test", "burn1", self.stamp)
        total = self.db.execute("SELECT SUM(balance) FROM citizens").fetchone()[0] + self.db.execute("SELECT balance FROM treasury").fetchone()[0]
        self.assertEqual(total, 950)
        self.assertEqual(self.balance(), 100)

    def test_treasury_payment_owner_check(self):
        """공식 국고 지급 명령이 서버 소유자 검사를 통과하기 전에 지출하지 않는지 확인한다."""
        from cogs.official_commands import OfficialCommands
        async def denied():
            """거부되는 권한 검사로 명령어 진입을 확인한다."""
            economy = SimpleNamespace(require_admin=Mock(side_effect=discord.app_commands.CheckFailure("소유자 전용")))
            cog = OfficialCommands(SimpleNamespace(get_cog=lambda name: economy))
            with self.assertRaises(discord.app_commands.CheckFailure):
                await cog.pay_treasury.callback(cog, self.interaction, self.target, 100, "test")
            economy.require_admin.assert_called_once_with(self.interaction, owner_only=True)
            self.assertEqual(self.balance(), 0)
        asyncio.run(denied())

    def test_treasury_series_and_chart(self):
        """한국 날짜별 국고 잔액 복원과 PNG 렌더링을 확인한다."""
        from util.economy import midnight
        from util.treasury import pay_from_treasury, treasury_chart, treasury_series
        yesterday = midnight(self.stamp) - 86400 + 3600
        with transaction(self.db) as cursor:
            move_money(cursor, "mint", "treasury", 1000, "issuance", "yesterday", yesterday)
        pay_from_treasury(self.db, 1, 101, 200, "test", "payment", self.stamp)
        points = treasury_series(self.db.cursor(), self.stamp)
        self.assertEqual(len(points), 30)
        self.assertEqual([point["balance"] for point in points[-2:]], [1000, 800])
        output = treasury_chart(points)
        try:
            self.assertEqual(output.read(8), b"\x89PNG\r\n\x1a\n")
            self.assertGreater(output.getbuffer().nbytes, 1000)
        finally:
            output.close()

    def test_fine_zero_balance(self):
        """잔액이 없으면 전액 미납으로 남고 현금 거래를 만들지 않는지 확인한다."""
        result, _ = levy_fine(self.db, self.interaction, self.target, 100, "테스트", self.stamp, 99)
        self.assertEqual((result["paid"], result["due"], self.balance()), (0, 100, 0))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 0)

    def test_fine_oldest_first(self):
        """여러 벌금에서 오래된 벌금부터 감형되는지 확인한다."""
        levy_fine(self.db, self.interaction, self.target, 50, "첫 벌금", self.stamp, 99)
        self.interaction.id = 1002
        levy_fine(self.db, self.interaction, self.target, 100, "다음 벌금", self.stamp + 1, 99)
        self.interaction.id = 1003
        reduce_fines(self.db, self.interaction, self.target, 70, self.stamp + 2, 99)
        self.assertEqual([row[0] for row in self.db.execute("SELECT reduced FROM financial_fines ORDER BY created_at")], [50, 20])

    def test_fine_reduction_refund(self):
        """미납 우선 감형과 전체 해제의 환불·중복 반환 방지를 확인한다."""
        self.fund(40)
        levy_fine(self.db, self.interaction, self.target, 100, "테스트", self.stamp, 99)
        self.interaction.id = 1002
        result, _ = reduce_fines(self.db, self.interaction, self.target, 30, self.stamp, 99)
        self.assertEqual(result["refunded"], 0)
        row = self.db.execute("SELECT * FROM financial_fines").fetchone()
        self.assertEqual(row["assessed"] - row["reduced"] - row["paid"] + row["refunded"], 30)
        self.interaction.id = 1003
        result, _ = reduce_fines(self.db, self.interaction, self.target, None, self.stamp, 99)
        self.assertEqual(result["refunded"], 40)
        reduce_fines(self.db, self.interaction, self.target, None, self.stamp, 99)
        self.assertEqual(self.balance(), 40)

    def test_refund_rollback(self):
        """국고 부족이면 감형 원장과 환불 모두 롤백되는지 확인한다."""
        self.fund(100)
        levy_fine(self.db, self.interaction, self.target, 100, "테스트", self.stamp, 99)
        with transaction(self.db) as cursor:
            move_money(cursor, "treasury", "user:102", 100, "admin_adjustment", "spend", self.stamp)
        self.interaction.id = 1002
        with self.assertRaises(ValueError):
            reduce_fines(self.db, self.interaction, self.target, None, self.stamp, 99)
        self.assertEqual(self.db.execute("SELECT reduced FROM financial_fines").fetchone()[0], 0)
        self.assertEqual(self.balance(), 0)

    def test_allowance_catchup(self):
        """세 번의 누락 자정 처리와 중복 지급 방지를 확인한다."""
        end = next_midnight(self.stamp) + 2 * 86400
        while process_next_day(self.db, end):
            pass
        self.assertEqual(self.balance(), 300)
        self.assertFalse(process_next_day(self.db, end))
        self.assertEqual(self.balance(), 300)

    def test_official_loading(self):
        """환경 파일과 HTTP를 사용하지 않고 실행부·Cog·공식 명령어 등록을 확인한다."""
        dotenv = SimpleNamespace(load_dotenv=lambda *args, **kwargs: False, find_dotenv=lambda: "unused",
                                 get_key=lambda path, key: "99" if key == "NEXUS_GUILD_ID" else "fake-token")
        original_dotenv = sys.modules.get("dotenv")
        sys.modules["dotenv"] = dotenv
        try:
            with patch("util.public_config.load_public_config", return_value={"RULES_CHANNEL_ID": "88", "NEXUS_GUILD_ID": "99"}):
                import main
        finally:
            if original_dotenv is None:
                sys.modules.pop("dotenv", None)
            else:
                sys.modules["dotenv"] = original_dotenv

        async def load():
            """가짜 설정으로 Cog를 연결하고 외부 동기화 없이 Discord 명령어 데이터를 생성한다."""
            bot = main.NexusBot(99)
            async with bot:
                self.assertTrue(bot.intents.members)
                for name in ("basic", "moderation", "punishments", "local_news", "audit_logs", "economy", "attendance", "fines", "prison", "executions", "civic_services", "transport", "citizens", "regions", "archived_goods", "parties", "election_candidates", "election_runtime", "election_voting", "state_shops", "population_stats", "member_notices", "tickets", "nation"):
                    await bot.load_extension(f"cogs.{name}")
                bot.tree.clear_commands(guild=None)
                bot.tree.clear_commands(guild=bot.target_guild)
                await bot.load_extension("cogs.official_commands")
                commands = bot.tree.get_commands(guild=bot.target_guild)
                names = []
                for command in commands:
                    command.to_dict(bot.tree)
                    if isinstance(command, discord.app_commands.Group):
                        names.extend(child.qualified_name for child in command.walk_commands())
                    else:
                        names.append(command.name)
                self.assertEqual(set(names), {"계좌 잔액", "계좌 송금", "계좌 내역", "계좌 정보", "계좌 순위",
                                 "제재 경고", "제재 벌금", "제재 감옥", "제재 감형", "제재 처형", "선거 일정", "선거 정보", "선거 투표", "선거 출마", "선거 사퇴", "선거 후보자", "선거 공약", "정당 창당", "정당 해산", "정당 가입", "정당 탈퇴", "정당 대시보드", "정당 순위", "정당 추방", "정당 초대", "정당 수정", "정당 기부", "도움말", "청소", "시민 정보", "시민 주민등록증", "시민 대시보드", "지역 정보", "지역 목록", "지역 인구", "지역 지도", "지역 순위", "우편함 확인", "상품 보관함", "출석체크", "출첵", "출석복구"})
                self.assertNotIn('기업', {command.name for command in commands})
                self.assertNotIn('상점', {command.name for command in commands})
                self.assertIsNotNone(bot.get_cog('StateShops'))
                self.assertIsNone(bot.get_cog('Shops'))
        with patch("discord.http.HTTPClient.request", new=AsyncMock(side_effect=AssertionError("테스트 중 Discord HTTP 요청은 금지합니다."))):
            asyncio.run(load())

    def test_prison_expiry(self):
        """형기 만료 시 소유한 타임아웃과 감옥 역할만 해제하는지 확인한다."""
        from cogs.prison import Prison

        async def expire():
            """가짜 Discord 객체에서 만기 정산을 실행한다."""
            role = SimpleNamespace(id=55)
            member = self.target
            member.roles = [role]
            member.timed_out_until = datetime.fromtimestamp(self.stamp + 100, timezone.utc)
            member.timeout = AsyncMock()
            member.remove_roles = AsyncMock()
            self.guild.fetch_member = AsyncMock(return_value=member)
            self.guild.get_role = lambda role_id: role
            punishments = SimpleNamespace(lock=asyncio.Lock())
            bot = SimpleNamespace(get_cog=lambda name: punishments, user=SimpleNamespace(id=2))
            prison = Prison(bot)
            with patch("cogs.prison.db", self.db):
                await prison.cog_load()
                with transaction(self.db) as cursor:
                    cursor.execute("INSERT INTO moderation_actions(message_id,guild_id,channel_id,user_id,rule_ids,punishment_type,reason,created_at,sanction_status,status) VALUES (1,99,88,101,'[]','timeout','test',?,'success','success')", (self.stamp,))
                    cursor.execute("INSERT INTO prison_sentences VALUES (1,101,?,?,1)", (self.stamp - 100, self.stamp - 1))
                    cursor.execute("INSERT INTO prison_states(user_id,role_id,role_owned,owned_until) VALUES (101,55,1,?)", (self.stamp + 100,))
                await prison.apply_user(self.guild, 101)
                member.timeout.assert_awaited_once()
                self.assertIsNone(member.timeout.call_args.args[0])
                member.remove_roles.assert_awaited_once()
        asyncio.run(expire())

    def test_prison_indefinite_without_timeout(self):
        """무기 형기도 타임아웃을 재부여하지 않고 기존 소유 타임아웃만 해제한다."""
        from cogs.prison import Prison

        async def renew():
            """만료가 가까운 타임아웃을 가짜 Discord 객체에서 갱신한다."""
            role = SimpleNamespace(id=55)
            member = self.target
            member.roles = [role]
            member.top_role = 1
            member.guild_permissions = SimpleNamespace(administrator=False)
            member.timed_out_until = datetime.fromtimestamp(self.stamp + 60, timezone.utc)
            member.timeout = AsyncMock()
            self.guild.me.top_role = 100
            self.guild.me.guild_permissions = SimpleNamespace(moderate_members=True)
            self.guild.fetch_member = AsyncMock(return_value=member)
            self.guild.get_role = lambda role_id: role
            bot = SimpleNamespace(get_cog=lambda name: SimpleNamespace(lock=asyncio.Lock()), user=SimpleNamespace(id=2))
            prison = Prison(bot)
            with patch("cogs.prison.db", self.db):
                await prison.cog_load()
                with transaction(self.db) as cursor:
                    cursor.execute("INSERT INTO moderation_actions(message_id,guild_id,channel_id,user_id,rule_ids,punishment_type,reason,created_at,sanction_status,status) VALUES (1,99,88,101,'[]','timeout','test',?,'success','success')", (self.stamp,))
                    cursor.execute("INSERT INTO prison_sentences VALUES (1,101,?,NULL,1)", (self.stamp,))
                    cursor.execute("INSERT INTO prison_states(user_id,role_id,role_owned,owned_until) VALUES (101,55,1,?)", (self.stamp + 60,))
                await prison.apply_user(self.guild, 101)
                member.timeout.assert_awaited_once()
                until = member.timeout.call_args.args[0]
                self.assertIsNone(until)
                member.timed_out_until = None
                member.timeout.reset_mock()
                await prison.apply_user(self.guild, 101)
                member.timeout.assert_not_awaited()
        asyncio.run(renew())

    def configure_test_transport(self, price=30):
        """테스트 전용 고정 노선을 등록한다."""
        from util.transport import configure_transport, transport_quote
        configure_transport(self.db, {"vehicles": ["걷기", "택시", "기차", "비행기"], "services": [
            {"id": 1, "departure": 1, "destination": 2, "transport": "기차", "price": price, "duration": "72S"}
        ]})
        return transport_quote(self.db.cursor(), 1)

    def rate_settings(self):
        """사용자가 제공한 공개 거리 요금표를 검증용으로 읽는다."""
        return json.loads((PROJECT / "config/transport_rates.json").read_text(encoding="utf-8"))

    def test_distance_fares_and_ceil(self):
        """370km에서 네 수단의 정수 요금과 초 단위 올림을 확인한다."""
        from util.transport_rates import distance_quote, prepare_rates
        rates = prepare_rates(self.rate_settings())
        expected = {"걷기": (0, 444), "택시": (20, 84), "기차": (18, 67), "비행기": (55, 23)}
        for name, values in expected.items():
            quote = distance_quote(rates, 1, 2, name)
            self.assertEqual((quote["price"], quote["duration_seconds"]), values)

    def test_distance_terrain_total_time_only(self):
        """큰 지형 계수를 기본 시간 포함 전체 시간에만 적용하고 요금은 유지한다."""
        from util.transport_rates import distance_quote, prepare_rates
        rates = prepare_rates(self.rate_settings())
        expected = {"걷기": (0, 958), "택시": (28, 174), "기차": (22, 87), "비행기": (63, 27)}
        for name, values in expected.items():
            forward = distance_quote(rates, 1, 5, name)
            reverse = distance_quote(rates, 5, 1, name)
            self.assertEqual((forward["price"], forward["duration_seconds"]), values)
            self.assertEqual(forward, reverse)
        self.assertEqual(distance_quote(rates, 5, 6, "택시")["duration_seconds"], 112)

    def test_distance_generates_360_stable_services(self):
        """양방향 360개 노선·ID 안정성·진행 중 이동의 기존 견적 보존을 확인한다."""
        from util.transport import configure_transport, start_trip, transport_quote
        from util.transport_rates import distance_services
        settings = self.rate_settings()
        vehicles = ["걷기", "택시", "기차", "비행기"]
        payload = {"distance_pricing": True, "vehicles": vehicles, "services": []}
        configure_transport(self.db, payload, settings)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transport_services WHERE is_active=1").fetchone()[0], 360)
        row = self.db.execute("SELECT s.id FROM transport_services s JOIN transport_types t ON t.id=s.transport_id WHERE s.departure=1 AND s.destination=2 AND t.name='택시'").fetchone()
        ident = row["id"]
        quote = transport_quote(self.db.cursor(), ident)
        self.fund(100)
        trip, _ = start_trip(self.db, 101, quote, "rate-trip", self.stamp)
        modified = copy.deepcopy(settings)
        modified["transportation"]["택시"]["base_price"] = 100
        modified["transportation"]["택시"]["base_time"] = 200
        before_ids = {item["id"] for item in distance_services(settings, vehicles)}
        self.assertEqual(before_ids, {item["id"] for item in distance_services(modified, list(reversed(vehicles)))})
        configure_transport(self.db, payload, modified)
        self.assertNotEqual(transport_quote(self.db.cursor(), ident)["price"], 20)
        stored = self.db.execute("SELECT price,arrival_at FROM travel WHERE user_id=101").fetchone()
        self.assertEqual((stored["price"], stored["arrival_at"]), (20, trip["arrival_at"]))

    def test_invalid_distance_settings_preserve_routes(self):
        """누락된 지형·잘못된 거리·정책 오류가 기존 노선을 훼손하지 않는지 확인한다."""
        from util.transport import configure_transport
        vehicles = ["걷기", "택시", "기차", "비행기"]
        payload = {"distance_pricing": True, "vehicles": vehicles, "services": []}
        settings = self.rate_settings()
        configure_transport(self.db, payload, settings)
        cases = []
        item = copy.deepcopy(settings)
        item["terrain"].pop("5")
        cases.append(item)
        item = copy.deepcopy(settings)
        item["distances_km"][0][1] = -1
        cases.append(item)
        item = copy.deepcopy(settings)
        item["calculation"]["time_unit"] = "unknown"
        cases.append(item)
        for item in cases:
            with self.assertRaises(ValueError):
                configure_transport(self.db, payload, item)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transport_services WHERE is_active=1").fetchone()[0], 360)

    def test_transport_atomic_duplicate_arrival(self):
        """차감·재시도·도착·이동 중복 방지와 거주지 확정을 확인한다."""
        from util.transport import start_trip, finish_trip
        quote = self.configure_test_transport()
        self.fund(100)
        trip, created = start_trip(self.db, 101, quote, "trip1", self.stamp)
        self.assertTrue(created)
        same, created = start_trip(self.db, 101, quote, "trip1", self.stamp)
        self.assertFalse(created)
        self.assertEqual(same, trip)
        self.assertEqual(self.balance(), 70)
        with self.assertRaises(ValueError):
            start_trip(self.db, 101, quote, "trip2", self.stamp)
        with self.assertRaises(ValueError):
            finish_trip(self.db, 101, self.stamp)
        self.assertTrue(finish_trip(self.db, 101, trip["arrival_at"]))
        self.assertFalse(finish_trip(self.db, 101, trip["arrival_at"]))
        self.assertEqual(self.db.execute("SELECT department FROM citizens WHERE user_id=101").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM travel").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT status FROM travel_history").fetchone()[0], "completed")

    def test_travel_confirmation_two_steps(self):
        """첫 이동과 첫 버튼 연타는 결제하지 않고 빨간 확인만 한 번 결제하는지 확인한다."""
        from cogs.transport import TravelConfirmation
        quote = self.configure_test_transport()
        self.fund(100)

        async def check():
            """가짜 버튼 상호작용으로 두 단계와 실제 임시 DB 차감을 확인한다."""
            economy = SimpleNamespace(lock=asyncio.Lock(), catch_up=AsyncMock())
            cog = SimpleNamespace(lock=asyncio.Lock(), bot=SimpleNamespace(get_cog=lambda name: economy), check_roles=Mock(return_value=quote["departure"]), travel_role=Mock(return_value=SimpleNamespace(id=555)), sync_trip=AsyncMock(), track_progress=AsyncMock())
            self.guild.fetch_member = AsyncMock(return_value=self.target)
            def click():
                """새 클릭마다 독립된 비공개 응답 객체를 만든다."""
                return SimpleNamespace(guild=self.guild, response=SimpleNamespace(defer=AsyncMock()),
                                       followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())
            with patch("cogs.transport.db", self.db):
                view = TravelConfirmation(cog, 101, quote, "two-step")
                original = view.children[0]
                self.assertEqual(original.label, "이동")
                await original.callback(click())
                self.assertEqual(self.balance(), 100)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM travel").fetchone()[0], 0)
                final = view.children[0]
                self.assertEqual((final.label, final.style), ("확인", discord.ButtonStyle.danger))
                self.assertNotEqual(original.custom_id, final.custom_id)
                await original.callback(click())
                self.assertEqual(self.balance(), 100)
                await final.callback(click())
                await final.callback(click())
                self.assertEqual(self.balance(), 70)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM travel").fetchone()[0], 1)
                self.assertTrue(all(item.disabled for item in view.children))
                cog.track_progress.assert_awaited_once()
        asyncio.run(check())

    def test_travel_confirmation_dismiss_has_no_action(self):
        """두 단계 모두 취소 버튼 없이 닫기나 만료 시 결제하지 않는지 확인한다."""
        from cogs.transport import TravelConfirmation
        quote = self.configure_test_transport()
        self.fund(100)

        async def check():
            """닫기 이벤트를 등록하지 않고 응답 없는 화면 만료도 아무 작업을 하지 않는다."""
            economy = SimpleNamespace(lock=asyncio.Lock(), catch_up=AsyncMock())
            cog = SimpleNamespace(lock=asyncio.Lock(), bot=SimpleNamespace(get_cog=lambda name: economy), check_roles=Mock(return_value=quote["departure"]), travel_role=Mock(return_value=SimpleNamespace(id=555)), sync_trip=AsyncMock(), track_progress=AsyncMock())
            def click():
                """버튼 처리에 필요한 가짜 응답을 반환한다."""
                return SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())
            with patch("cogs.transport.db", self.db):
                for stage in (False, True):
                    view = TravelConfirmation(cog, 101, quote, f"dismiss-{stage}")
                    if stage:
                        await view.children[0].callback(click())
                    self.assertEqual([item.label for item in view.children], ["확인" if stage else "이동"])
                    self.assertFalse(hasattr(view, "cancel"))
                    await view.on_timeout()
                    economy.catch_up.assert_not_awaited()
                    cog.check_roles.assert_not_called()
                    self.assertEqual(self.balance(), 100)
                    self.assertEqual(self.db.execute("SELECT COUNT(*) FROM travel").fetchone()[0], 0)
        asyncio.run(check())

    def test_travel_warning_failure_blocks_payment(self):
        """경고 화면 전송 실패와 단계를 건너뛴 최종 확인은 결제하지 않는지 확인한다."""
        from cogs.transport import TravelConfirmation
        quote = self.configure_test_transport()
        self.fund(100)

        async def check():
            """안내 전송 실패 뒤에도 최초 단계로 돌아가는지 확인한다."""
            economy = SimpleNamespace(lock=asyncio.Lock(), catch_up=AsyncMock())
            cog = SimpleNamespace(lock=asyncio.Lock(), bot=SimpleNamespace(get_cog=lambda name: economy), check_roles=Mock(return_value=quote["departure"]), travel_role=Mock(return_value=SimpleNamespace(id=555)), sync_trip=AsyncMock(), track_progress=AsyncMock())
            interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
                                          edit_original_response=AsyncMock(side_effect=RuntimeError("전송 실패")))
            with patch("cogs.transport.db", self.db):
                view = TravelConfirmation(cog, 101, quote, "failed-warning")
                with self.assertRaises(RuntimeError):
                    await view.children[0].callback(interaction)
                self.assertFalse(view.warning_shown)
                self.assertEqual(view.children[0].label, "이동")
                await view.confirm(interaction)
                economy.catch_up.assert_not_awaited()
                self.assertEqual(self.balance(), 100)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM travel").fetchone()[0], 0)
        asyncio.run(check())

    def test_terminal_role_departure_and_public_menu(self):
        """공개 수단 메뉴와 개인 역할 출발지 및 채널 도착지를 확인한다."""
        from cogs.transport import Transport, TerminalView
        from util.transport import member_departure
        quote = self.configure_test_transport()
        with transaction(self.db) as cursor:
            cursor.execute("UPDATE departments SET role_id=66 WHERE id=1")
            cursor.execute("UPDATE departments SET role_id=77 WHERE id=2")
            cursor.execute("UPDATE departments SET role_id=78 WHERE id=3")
            cursor.execute("INSERT INTO transport_services(id,departure,destination,transport_id,price,duration_seconds) VALUES (2,3,2,?,90,200)", (quote["transport_id"],))
        self.assertRaises(ValueError, member_departure, self.db.cursor(), self.target)
        self.target.roles = [SimpleNamespace(id=66), SimpleNamespace(id=77)]
        self.assertRaises(ValueError, member_departure, self.db.cursor(), self.target)
        self.target.roles = [SimpleNamespace(id=66)]
        self.assertEqual(member_departure(self.db.cursor(), self.target), 1)

        async def check():
            """사용자가 달라도 공개 패널을 수정하지 않고 각자 다른 견적을 받는다."""
            bot = SimpleNamespace(target_guild=SimpleNamespace(id=99), terminal_channel_ids={2:88},
                                  get_cog=lambda name: SimpleNamespace(lock=asyncio.Lock()))
            cog = Transport(bot)
            cog.check_roles = Mock(return_value=1)
            self.guild.fetch_member = AsyncMock(return_value=self.target)
            interaction = SimpleNamespace(id=1002, guild_id=99, guild=self.guild, channel_id=88, user=self.target,
                response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()))
            with patch("cogs.transport.db", self.db):
                view = TerminalView(cog, 2)
                self.assertTrue(view.is_persistent())
                self.assertEqual([o.label for o in view.vehicle.options], ["기차"])
                self.assertIn("철도 이동", view.vehicle.options[0].description)
                self.assertNotIn("개인 화면", view.vehicle.options[0].description)
                self.assertNotIn("destination", view.vehicle.custom_id)
                self.assertEqual(view.vehicle.custom_id, TerminalView(cog, 2).vehicle.custom_id)
                await cog.prepare_terminal_trip(interaction, 2, quote["transport_id"])
                sent = interaction.followup.send.call_args.kwargs
                self.assertTrue(sent["ephemeral"])
                self.assertEqual((sent["view"].quote["departure"], sent["view"].quote["destination"]), (1,2))
                interaction.response.edit_message.assert_not_awaited()
                self.target.roles = [SimpleNamespace(id=78)]
                await cog.prepare_terminal_trip(interaction, 2, quote["transport_id"])
                sent = interaction.followup.send.call_args.kwargs
                self.assertEqual((sent["view"].quote["departure"], sent["view"].quote["price"]), (3,90))
                self.target.roles = [SimpleNamespace(id=77)]
                with self.assertRaisesRegex(ValueError, "이미 해당 지역"):
                    await cog.prepare_terminal_trip(interaction, 2, quote["transport_id"])
                interaction.channel_id = 89
                with self.assertRaisesRegex(ValueError, "터미널 채널"):
                    await cog.prepare_terminal_trip(interaction, 2, quote["transport_id"])
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM travel").fetchone()[0], 0)
                self.assertEqual(self.balance(), 0)
        asyncio.run(check())

    def test_transport_changed_role_rejects_quote(self):
        """확인 도중 지역 역할이 달라지거나 중복되면 기존 견적을 거부한다."""
        from cogs.transport import Transport
        quote = self.configure_test_transport()
        with transaction(self.db) as cursor:
            cursor.execute("UPDATE departments SET role_id=66 WHERE id=1")
            cursor.execute("UPDATE departments SET role_id=77 WHERE id=2")
        cog = Transport(SimpleNamespace(get_cog=lambda name: SimpleNamespace(lock=None)))
        with patch("cogs.transport.db", self.db):
            for ids in ([77], [66,77], []):
                self.target.roles = [SimpleNamespace(id=ident) for ident in ids]
                with self.assertRaises(ValueError):
                    cog.check_roles(self.target, quote)

    def test_transport_role_origin_atomic_sync(self):
        """역할 출발지를 적용하되 잔액 부족은 거주지를 바꾸지 않는지 확인한다."""
        from util.transport import start_trip
        quote = self.configure_test_transport()
        with transaction(self.db) as cursor:
            cursor.execute("UPDATE citizens SET department=3 WHERE user_id=101")
        with self.assertRaises(ValueError):
            start_trip(self.db, 101, quote, "role-origin", self.stamp, departure=1)
        self.assertEqual(self.db.execute("SELECT department FROM citizens WHERE user_id=101").fetchone()[0], 3)
        self.fund(100)
        start_trip(self.db, 101, quote, "role-origin", self.stamp, departure=1)
        self.assertEqual(self.db.execute("SELECT department FROM citizens WHERE user_id=101").fetchone()[0], 1)
        self.assertEqual(self.balance(), 70)

    def test_transport_insufficient_and_stale_quote(self):
        """잔액 부족과 견적 변경 시 결제·이동 원장이 생성되지 않는지 확인한다."""
        from util.transport import start_trip
        quote = self.configure_test_transport()
        with self.assertRaises(ValueError):
            start_trip(self.db, 101, quote, "trip1", self.stamp)
        self.fund(100)
        with transaction(self.db) as cursor:
            cursor.execute("UPDATE transport_services SET price=40 WHERE id=1")
        with self.assertRaises(ValueError):
            start_trip(self.db, 101, quote, "trip1", self.stamp)
        self.assertEqual(self.balance(), 100)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM travel_history").fetchone()[0], 0)

    def test_transport_invalid_config_rollback(self):
        """잘못된 노선 설정으로 정상 운행 노선을 비활성화하지 않는지 확인한다."""
        from util.transport import configure_transport, transport_quote
        self.configure_test_transport()
        with self.assertRaises(ValueError):
            configure_transport(self.db, {"vehicles": ["걷기"], "services": [
                {"id": 2, "departure": 999, "destination": 1, "transport": "걷기", "price": 0, "duration": "1S"}
            ]})
        self.assertEqual(transport_quote(self.db.cursor(), 1)["price"], 30)

    def test_more_than_ten_departments(self):
        """지역 확장 이후 11번째 지역과 시민 계좌를 등록할 수 있는지 확인한다."""
        with transaction(self.db) as cursor:
            cursor.execute("INSERT INTO departments(id,name) VALUES (11,'테스트 지역')")
        account = open_account(self.db, 103, 11, "open103", self.stamp)
        self.assertTrue(account["new"])
        self.assertEqual(len(self.db.execute("PRAGMA foreign_key_check").fetchall()), 0)

    def test_config_adds_region(self):
        """공개 설정의 새 지역을 추가하면서 기존 지역 이름을 덮어쓰지 않는지 확인한다."""
        from util.transport import configure_transport
        configure_transport(self.db, {"regions": [{"id": 11, "name": "추가 지역"}], "vehicles": ["걷기"], "services": []})
        self.assertEqual(self.db.execute("SELECT name FROM departments WHERE id=11").fetchone()[0], "추가 지역")
        with self.assertRaises(ValueError):
            configure_transport(self.db, {"regions": [{"id": 1, "name": "덮어쓰기"}], "vehicles": ["걷기"], "services": []})
        self.assertEqual(self.db.execute("SELECT name FROM departments WHERE id=1").fetchone()[0], "Nexus")

    def test_old_department_migration(self):
        """기존 10개 지역 제한 스키마의 시민·잔액·외래 키가 확장 후 보존되는지 확인한다."""
        from util.civic_runtime import expand_departments
        old = sqlite3.connect(":memory:")
        old.row_factory = sqlite3.Row
        try:
            old.executescript(SCHEMA.replace("CHECK(id>0)", "CHECK(id BETWEEN 1 AND 10)"))
            old.execute("PRAGMA foreign_keys=ON")
            open_account(old, 103, 1, "legacy", self.stamp)
            with transaction(old) as cursor:
                move_money(cursor, "mint", "user:103", 123, "issuance", "fund", self.stamp)
            expand_departments(old)
            self.assertEqual(old.execute("SELECT balance FROM citizens WHERE user_id=103").fetchone()[0], 123)
            with transaction(old) as cursor:
                cursor.execute("INSERT INTO departments(id,name) VALUES (11,'확장 지역')")
            self.assertEqual(len(old.execute("PRAGMA foreign_key_check").fetchall()), 0)
        finally:
            old.close()

    def test_travel_progress_bar_and_completion(self):
        """진행 바의 시작·중간·종료와 실제 도착 대기 상태를 확인한다."""
        from cogs.transport import travel_progress_embed
        quote = self.configure_test_transport()
        result = {"arrival_at": self.stamp+72, "price":30}
        for offset, percent, bar in ((0,0,"🏃‍➡️"+"="*28), (36,50,"="*14+"🏃‍➡️"+"="*14), (72,100,"="*28+"🏃‍➡️")):
            embed = travel_progress_embed(quote, result, self.stamp+offset)
            self.assertIn(bar, embed.description)
            self.assertIn(f"**{percent}%**", embed.description)
            self.assertEqual(next(field.value for field in embed.fields if field.name == "남은 시간"), f"<t:{result['arrival_at']}:R>")
        self.assertEqual(travel_progress_embed(quote,result,self.stamp+72).title, "🚉 도착 처리 중")
        self.assertEqual(travel_progress_embed(quote,result,self.stamp+72,True).title, "✅ 도착 완료")

    def test_travel_progress_private_refresh(self):
        """비공개 응답 갱신·실제 도착 확인·만료와 전송 실패의 이동 보존을 확인한다."""
        from util.transport import start_trip, finish_trip
        async def check():
            """임시 화면과 DB를 연결하여 공개 전송 없이 진행률을 갱신한다."""
            quote = self.configure_test_transport(price=0)
            cog, _ = self.moving_role_fixture()
            result, _ = start_trip(self.db,101,quote,"progress",self.stamp)
            interaction = SimpleNamespace(edit_original_response=AsyncMock(), is_expired=Mock(return_value=False))
            with patch("cogs.transport.db", self.db):
                await cog.track_progress(interaction,quote,result)
                self.assertIsNone(interaction.edit_original_response.call_args.kwargs["view"])
                self.assertIsNotNone(interaction.edit_original_response.call_args.kwargs["embed"])
                await cog.refresh_progress()
                self.assertEqual(len(cog.progress_messages),1)
                finish_trip(self.db,101,result["arrival_at"])
                await cog.refresh_progress()
                self.assertEqual(interaction.edit_original_response.call_args.kwargs["embed"].title,"✅ 도착 완료")
                self.assertFalse(cog.progress_messages)
                second, _ = start_trip(self.db,102,quote,"progress2",self.stamp)
                await cog.track_progress(interaction,quote,second)
                interaction.is_expired.return_value = True
                await cog.refresh_progress()
                self.assertFalse(cog.progress_messages)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM travel").fetchone()[0],1)
                interaction.is_expired.return_value = False
                await cog.track_progress(interaction,quote,second)
                interaction.edit_original_response.side_effect = discord.NotFound(SimpleNamespace(status=404,reason="gone"),"closed")
                await cog.refresh_progress()
                self.assertFalse(cog.progress_messages)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM travel").fetchone()[0],1)
        asyncio.run(check())

    def moving_role_fixture(self):
        """지역·이동중 역할과 변경 내용을 반영하는 가짜 Discord 서버를 만든다."""
        from cogs.transport import Transport
        roles = {}
        for ident in (66, 77, 555):
            role = MagicMock(spec=discord.Role)
            role.id, role.managed = ident, False
            role.is_default.return_value = False
            role.__ge__.return_value = False
            role.permissions = SimpleNamespace(administrator=False, manage_roles=False, moderate_members=False)
            roles[ident] = role
        with transaction(self.db) as cursor:
            cursor.execute("UPDATE departments SET role_id=66 WHERE id=1")
            cursor.execute("UPDATE departments SET role_id=77 WHERE id=2")
        self.guild.me.guild_permissions = SimpleNamespace(manage_roles=True)
        self.guild.me.top_role = 1000
        self.guild.get_role = roles.get
        self.guild.fetch_member = AsyncMock(return_value=self.target)
        self.target.roles = [roles[66], SimpleNamespace(id=999)]
        async def add(*items, **kwargs):
            """추가된 역할을 멤버의 최신 상태에 반영한다."""
            self.target.roles += [item for item in items if item not in self.target.roles]
        async def remove(*items, **kwargs):
            """제거된 역할을 멤버의 최신 상태에 반영한다."""
            self.target.roles = [item for item in self.target.roles if item not in items]
        self.target.add_roles = AsyncMock(side_effect=add)
        self.target.remove_roles = AsyncMock(side_effect=remove)
        bot = SimpleNamespace(travel_role_id=555, get_cog=lambda name: SimpleNamespace(lock=asyncio.Lock()))
        return Transport(bot), roles

    def test_travel_role_departure_restart_arrival(self):
        """지역 역할 제거·이동중 역할 부여·재시작 복구·도착 해제를 확인한다."""
        from cogs.transport import Transport
        from util.transport import start_trip
        async def check():
            """임시 DB와 실제 처리기로 역할 전환을 단계별 실행한다."""
            quote = self.configure_test_transport(price=0)
            cog, roles = self.moving_role_fixture()
            with patch("cogs.transport.db", self.db):
                self.assertEqual(cog.check_roles(self.target, quote), 1)
                start_trip(self.db, 101, quote, "moving-role", self.stamp, departure=1, travel_role_id=555)
                row = dict(self.db.execute("SELECT * FROM travel").fetchone())
                await cog.sync_trip(self.guild, row)
                self.assertEqual({role.id for role in self.target.roles}, {555,999})
                self.assertEqual(self.db.execute("SELECT travel_role_id FROM travel").fetchone()[0], 555)
                restored = Transport(cog.bot)
                restored.bot.travel_role_id = 556
                await restored.sync_trip(self.guild, row)
                self.target.add_roles.assert_awaited_once()
                self.target.remove_roles.assert_awaited_once()
                with patch("cogs.transport.time.time", return_value=row["arrival_at"]):
                    await restored.sync_trip(self.guild, row)
                self.assertEqual({role.id for role in self.target.roles}, {77,999})
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM travel").fetchone()[0], 0)
        asyncio.run(check())

    def test_travel_role_failure_retry_and_config(self):
        """출발 API 실패 후 이동 보존·재시도와 잘못된 역할 설정 거부를 확인한다."""
        from util.transport import start_trip
        from cogs.civic_services import CivicServices
        async def check():
            """제거 실패 중에도 중복 출금 없이 같은 이동을 복구한다."""
            quote = self.configure_test_transport(price=30)
            self.fund(100)
            cog, roles = self.moving_role_fixture()
            with patch("cogs.transport.db", self.db):
                for ident in (None, 66, 9999):
                    cog.bot.travel_role_id = ident
                    with self.assertRaises(ValueError):
                        cog.check_roles(self.target, quote)
                cog.bot.travel_role_id = 555
                roles[555].managed = True
                with self.assertRaises(ValueError):
                    cog.check_roles(self.target, quote)
                roles[555].managed = False
                start_trip(self.db, 101, quote, "moving-retry", self.stamp, departure=1, travel_role_id=555)
                row = dict(self.db.execute("SELECT * FROM travel").fetchone())
                original_remove = self.target.remove_roles.side_effect
                self.target.remove_roles.side_effect = RuntimeError("가짜 API 오류")
                with self.assertRaises(RuntimeError):
                    await cog.sync_trip(self.guild, row)
                self.assertEqual(self.balance(), 70)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM travel").fetchone()[0], 1)
                self.target.remove_roles.side_effect = original_remove
                await cog.sync_trip(self.guild, row)
                self.assertEqual({role.id for role in self.target.roles}, {555,999})
                self.assertEqual(self.balance(), 70)
                with patch("cogs.civic_services.db", self.db):
                    with self.assertRaisesRegex(ValueError, "이동 중"):
                        await CivicServices.grant(SimpleNamespace(), self.target)
        asyncio.run(check())

    def test_transport_arrival_roles(self):
        """도착지 역할만 추가하고 기존 지역 역할만 제거한 뒤 DB를 완료하는지 확인한다."""
        from cogs.transport import Transport
        from util.transport import start_trip

        async def arrive():
            """가짜 역할 API로 도착 처리를 검증한다."""
            roles = []
            for ident in (66, 77):
                role = MagicMock(spec=discord.Role)
                role.id, role.managed = ident, False
                role.__ge__.return_value = False
                roles.append(role)
            with transaction(self.db) as cursor:
                cursor.execute("UPDATE departments SET role_id=66 WHERE id=1")
                cursor.execute("UPDATE departments SET role_id=77 WHERE id=2")
            quote = self.configure_test_transport(price=0)
            trip, _ = start_trip(self.db, 101, quote, "trip-arrival", self.stamp - 100)
            member = self.target
            extra = SimpleNamespace(id=999)
            member.roles, member.add_roles, member.remove_roles = [roles[0], extra], AsyncMock(), AsyncMock()
            self.guild.me.guild_permissions = SimpleNamespace(manage_roles=True)
            self.guild.me.top_role = 100
            self.guild.get_role = lambda ident: next((role for role in roles if role.id == ident), None)
            self.guild.fetch_member = AsyncMock(return_value=member)
            bot = SimpleNamespace(get_cog=lambda name: SimpleNamespace(lock=asyncio.Lock()))
            cog = Transport(bot)
            row = dict(self.db.execute("SELECT * FROM travel").fetchone())
            with patch("cogs.transport.db", self.db):
                await cog.arrive(self.guild, row)
            self.assertEqual(member.add_roles.call_args.args, (roles[1],))
            self.assertEqual(member.remove_roles.call_args.args, (roles[0],))
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM travel").fetchone()[0], 0)
        asyncio.run(arrive())

    def test_execution_blocks_transport(self):
        """예약 제재 중에는 이동 결제 없이 거부하는지 확인한다."""
        from util.transport import start_trip
        quote = self.configure_test_transport()
        self.fund(100)
        with transaction(self.db) as cursor:
            cursor.execute("INSERT INTO moderation_actions(message_id,guild_id,channel_id,user_id,rule_ids,punishment_type,reason,created_at) VALUES (1,99,88,101,'[]','ban','test',?)", (self.stamp,))
            cursor.execute("INSERT INTO scheduled_executions(action_id,user_id,due_at,original_roles) VALUES (1,101,?,'[]')", (self.stamp + 100,))
        with self.assertRaises(ValueError):
            start_trip(self.db, 101, quote, "blocked", self.stamp)
        self.assertEqual(self.balance(), 100)

    def test_execution_role_isolation(self):
        """제거 가능한 역할만 제거하고 관리·상위 역할과 감옥 역할을 유지한다."""
        from cogs.executions import Executions

        async def isolate():
            """역할 편집 결과를 실제 Discord 호출 없이 확인한다."""
            roles = []
            for ident, managed, above in ((1, False, False), (2, True, False), (3, False, True), (55, False, False)):
                role = MagicMock(spec=discord.Role)
                role.id, role.managed = ident, managed
                role.is_default.return_value = False
                role.__ge__.return_value = above
                roles.append(role)
            member = self.target
            member.roles, member.edit = roles[:3], AsyncMock()
            self.guild.fetch_member = AsyncMock(return_value=member)
            self.guild.me.top_role = 100
            punishment = SimpleNamespace(lock=asyncio.Lock())
            prison = SimpleNamespace(configured_role=lambda guild: roles[3])
            bot = SimpleNamespace(get_cog=lambda name: prison if name == "Prison" else punishment)
            cog = Executions(bot)
            with transaction(self.db) as cursor:
                cursor.execute("INSERT INTO moderation_actions(message_id,guild_id,channel_id,user_id,rule_ids,punishment_type,reason,created_at) VALUES (1,99,88,101,'[]','ban','test',?)", (self.stamp,))
                cursor.execute("INSERT INTO scheduled_executions(action_id,user_id,due_at,original_roles) VALUES (1,101,?,'[1,2,3]')", (self.stamp + 100,))
            with patch("cogs.executions.db", self.db):
                await cog.isolate(self.guild, 1)
            self.assertEqual([role.id for role in member.edit.call_args.kwargs["roles"]], [2, 3, 55])
            self.assertEqual(self.db.execute("SELECT status FROM scheduled_executions").fetchone()[0], "scheduled")
        asyncio.run(isolate())

    def test_execution_clock(self):
        """한국 시간 22시 전후의 다음 집행 시각을 확인한다."""
        from util.civic_runtime import KST, next_execution_time
        before = int(datetime(2026, 12, 4, 21, 59, tzinfo=KST).timestamp())
        at = int(datetime(2026, 12, 4, 22, tzinfo=KST).timestamp())
        self.assertEqual(next_execution_time(before), at)
        self.assertEqual(next_execution_time(at), at + 86400)

    def test_execution_atomic_reservation(self):
        """예약 저장 실패 시 제재도 롤백되고 성공 시 두 기록이 함께 남는지 확인한다."""
        from util.punishment import claim_manual
        with self.assertRaises(sqlite3.IntegrityError):
            claim_manual(self.db, 1001, self.interaction, self.target, "ban", "test", 0, 0, 4,
                         reservation={"user_id": 101, "due_at": None, "original_roles": "[]"})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM moderation_actions").fetchone()[0], 0)
        ident, created = claim_manual(self.db, 1001, self.interaction, self.target, "ban", "test", 0, 0, 4,
                                     reservation={"user_id": 101, "due_at": self.stamp + 100, "original_roles": "[]"})
        self.assertTrue(created)
        self.assertEqual(self.db.execute("SELECT action_id FROM scheduled_executions").fetchone()[0], ident)

    def test_execution_ban_recovery(self):
        """예약과 이미 완료된 실제 BAN을 재확인해 뉴스·처벌을 중복 생성하지 않는다."""
        from cogs.executions import Executions

        async def execute():
            """실제 Discord 대신 가짜 차단 상태를 사용한다."""
            guild = self.guild
            guild.me.guild_permissions = SimpleNamespace(ban_members=True)
            missing = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "missing")
            guild.fetch_ban = AsyncMock(side_effect=[missing, SimpleNamespace()])
            guild.ban = AsyncMock()
            bot = SimpleNamespace(get_cog=lambda name: SimpleNamespace(lock=asyncio.Lock()), user=SimpleNamespace(id=2))
            cog = Executions(bot)
            with transaction(self.db) as cursor:
                cursor.execute("INSERT INTO moderation_actions(message_id,guild_id,channel_id,user_id,rule_ids,punishment_type,reason,created_at,department_id) VALUES (1,99,88,101,'[]','ban','test',?,1)", (self.stamp,))
                cursor.execute("INSERT INTO scheduled_executions(action_id,user_id,due_at,original_roles,status) VALUES (1,101,?,'[]','scheduled')", (self.stamp - 1,))
            row = dict(self.db.execute("SELECT * FROM scheduled_executions").fetchone())
            with patch("cogs.executions.db", self.db):
                await cog.execute(guild, row)
                await cog.execute(guild, row)
            guild.ban.assert_awaited_once()
            self.assertEqual(self.db.execute("SELECT status FROM scheduled_executions").fetchone()[0], "executed")
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM punishments").fetchone()[0], 1)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM regional_punishment_news").fetchone()[0], 1)
        asyncio.run(execute())

    def test_persistent_panel_recovery(self):
        """메시지 ID 저장 전 재시작 상황에서도 기존 패널을 찾아 중복 생성을 피한다."""
        from util.civic_runtime import ensure_panel

        async def recover():
            """가짜 채널과 메시지로 생성·갱신·복구를 실행한다."""
            view = discord.ui.View(timeout=None)
            view.add_item(discord.ui.Button(label="확인", custom_id="test:persistent"))
            message = SimpleNamespace(id=777, author=SimpleNamespace(id=2), edit=AsyncMock(),
                                      components=[SimpleNamespace(to_dict=lambda: {"components": [{"custom_id": "test:persistent"}]})])
            async def empty_history(limit):
                """첫 생성 시 메시지가 없는 채널을 표현한다."""
                if False:
                    yield message
            async def existing_history(limit):
                """저장 ID가 사라져도 채널에 기존 패널이 남은 상태를 표현한다."""
                yield message
            channel = SimpleNamespace(history=empty_history, send=AsyncMock(return_value=message), fetch_message=AsyncMock(return_value=message))
            bot = SimpleNamespace(user=SimpleNamespace(id=2))
            embed = discord.Embed(title="테스트")
            await ensure_panel(bot, self.db, channel, "test.panel", embed, view)
            await ensure_panel(bot, self.db, channel, "test.panel", embed, view)
            shown = []
            message.embeds = [discord.Embed().set_footer(text="페이지 | 2/3")]
            def builder(page):
                """갱신 시 메시지의 현재 페이지를 전달받는다."""
                shown.append(page)
                return embed, view
            await ensure_panel(bot, self.db, channel, "test.panel", embed, view, page_builder=builder)
            self.assertEqual(shown, [1])
            with transaction(self.db) as cursor:
                cursor.execute("DELETE FROM settings WHERE key='test.panel'")
            channel.history = existing_history
            await ensure_panel(bot, self.db, channel, "test.panel", embed, view)
            channel.send.assert_awaited_once()
            with transaction(self.db) as cursor:
                cursor.execute("DELETE FROM settings WHERE key='test.panel'")
            view.children[0].custom_id = "test:replacement"
            await ensure_panel(bot, self.db, channel, "test.panel", embed, view,
                               legacy_custom_ids=("test:persistent",))
            channel.send.assert_awaited_once()
            self.assertTrue(view.is_persistent())
        asyncio.run(recover())

    def test_citizenship_default_and_repeat(self):
        """지역 없는 신규 시민을 Nexus에 등록하고 재신청 시 번호·계좌를 보존한다."""
        from cogs.civic_services import CivicServices

        async def grant():
            """역할 부여 API를 가짜로 처리하고 계좌 연결을 확인한다."""
            roles = []
            for ident in (55, 66):
                role = MagicMock(spec=discord.Role)
                role.id, role.managed = ident, False
                role.is_default.return_value = False
                role.__ge__.return_value = False
                roles.append(role)
            self.guild.get_role = lambda ident: next((role for role in roles if role.id == ident), None)
            self.guild.me.guild_permissions = SimpleNamespace(manage_roles=True)
            self.guild.me.top_role = 100
            member = self.target
            member.id, member.roles, member.add_roles = 103, [], AsyncMock()
            with transaction(self.db) as cursor:
                cursor.execute("UPDATE departments SET role_id=66 WHERE id=1")
                cursor.execute("INSERT INTO citizenship_grants(user_id,requested_at) VALUES (103,?)", (self.stamp,))
            bot = SimpleNamespace(get_cog=lambda name: SimpleNamespace(lock=asyncio.Lock()), citizen_role_id=55)
            cog = CivicServices(bot)
            with patch("cogs.civic_services.db", self.db):
                first = await cog.grant(member)
                member.roles = roles
                second = await cog.grant(member)
            self.assertEqual(first["citizen_id"], second["citizen_id"])
            self.assertEqual(self.db.execute("SELECT department FROM citizens WHERE user_id=103").fetchone()[0], 1)
            member.add_roles.assert_awaited_once()
        asyncio.run(grant())

    def test_law_pages_independent(self):
        """법률 종류별 본문과 버튼 ID가 섞이지 않는지 확인한다."""
        from cogs.civic_services import CivicServices, LawPages

        async def inspect():
            """각 종류의 페이지 및 영구 버튼을 구성한다."""
            bot = SimpleNamespace(get_cog=lambda name: SimpleNamespace(lock=asyncio.Lock()))
            cog = CivicServices(bot)
            with transaction(self.db) as cursor:
                cursor.execute("INSERT INTO laws(law_number,title,content,law_type,created_at,effective_at) VALUES ('A','광장법',?,'plaza',1,1)", ("가" * 4000,))
                cursor.execute("INSERT INTO laws(law_number,title,content,law_type,created_at,effective_at) VALUES ('B','교통법','별도 본문','traffic',1,1)")
            with patch("cogs.civic_services.db", self.db):
                self.assertEqual(len(cog.law_pages("plaza")), 2)
                self.assertEqual(cog.law_pages("traffic"), [("교통법", "별도 본문")])
                a, b = LawPages(cog, "plaza"), LawPages(cog, "traffic")
                self.assertTrue(a.is_persistent() and b.is_persistent())
                self.assertTrue({item.custom_id for item in a.children}.isdisjoint({item.custom_id for item in b.children}))
        asyncio.run(inspect())


class SpamTests(unittest.IsolatedAsyncioTestCase):
    """독립 메모리 DB에서 도배 아홉 기준과 청소 권한·중복을 검사한다."""

    def setUp(self):
        """기존 전체 스키마를 복사하고 가짜 사용자와 채널을 준비한다."""
        from util.spam import migrate_spam
        self.db=sqlite3.connect(":memory:")
        self.db.row_factory=sqlite3.Row
        self.db.executescript(SCHEMA)
        migrate_spam(self.db)
        self.guild=SimpleNamespace(id=99,owner_id=1)
        self.member=MagicMock(spec=discord.Member)
        self.member.id,self.member.guild,self.member.bot,self.member.roles=101,self.guild,False,[]
        self.channel=MagicMock(spec=discord.TextChannel)
        self.channel.id,self.channel.guild=88,self.guild
        self.channel.get_partial_message.return_value.delete=AsyncMock()
        self.channel.send=AsyncMock()
        self.bot=SimpleNamespace(target_guild=SimpleNamespace(id=99),public_config={},
            user=SimpleNamespace(id=999),get_channel=Mock(return_value=self.channel),get_cog=Mock(return_value=None))
        self.index=1000

    def tearDown(self):
        """테스트 데이터만 닫는다."""
        self.db.close()

    def message(self,content="",channel=88,attachments=0):
        """메시지별 고유 ID를 가진 가짜 Discord 메시지를 만든다."""
        self.index+=1
        return SimpleNamespace(id=self.index,guild=self.guild,author=self.member,
            channel=SimpleNamespace(id=channel,guild=self.guild),content=content,webhook_id=None,
            attachments=[SimpleNamespace(id=index) for index in range(attachments)],delete=AsyncMock())

    def observe(self,message,stamp):
        """저장된 창으로 실제 감지 함수를 실행한다."""
        from util.spam import observe_message,detect_spam
        rows=observe_message(self.db,message,stamp)
        return detect_spam(rows,message.id,message.content,stamp) if rows is not None else None

    def test_nine_detection_rules_and_boundaries(self):
        """각 기준의 직전 값은 통과하고 기준 도달 시 해당 도배를 감지한다."""
        cases=[('연속 메시지',7,lambda i:self.message(f'서로다른{chr(44032+i)}'*3),lambda i:100+i*0.7),
            ('반복 메시지',4,lambda i:self.message(' A b ' if i%2 else 'ab'),lambda i:100+i*3),
            ('유사 메시지',5,lambda i:self.message(f'이것은 비슷한 메시지의 테스트 내용입니다 {i}'),lambda i:100+i*3),
            ('멘션 도배',8,lambda i:self.message(f'<@{123+i}> 서로다른{i}'),lambda i:100+i*1.2),
            ('채널 순회',3,lambda i:self.message('같은 광고',channel=88+i),lambda i:100+i*9),
            ('첨부파일',4,lambda i:self.message(attachments=2),lambda i:100+i*3)]
        for reason,count,factory,stamp in cases:
            with self.subTest(reason=reason):
                with self.db:
                    self.db.execute('DELETE FROM spam_messages')
                detection=None
                for index in range(count):
                    detection=self.observe(factory(index),stamp(index))
                self.assertIsNotNone(detection)
                self.assertTrue(any(reason in item for item in detection['reasons']))
        for text,reason in [('가'*50,'문자 도배'),('😀'*30,'이모지 도배'),('줄\n'+'\n'*20,'줄바꿈 도배')]:
            with self.subTest(reason=reason):
                with self.db:
                    self.db.execute('DELETE FROM spam_messages')
                self.assertTrue(any(reason in item for item in self.observe(self.message(text),100)['reasons']))
        with self.db:
            self.db.execute('DELETE FROM spam_messages')
        self.assertIsNone(self.observe(self.message('가'*49),100))

    def test_unicode_emoji_clusters_and_custom(self):
        """가족·피부색·국기와 커스텀 이모지를 화면상 묶음으로 센다."""
        from util.spam import emoji_count
        self.assertEqual(emoji_count('👨‍👩‍👧‍👦👍🏽🇰🇷<:test:123456789>'),4)
        self.assertIsNone(self.observe(self.message('😀'*29),100))
        self.assertIsNotNone(self.observe(self.message('<:test:123456789>'*30),101))

    def test_guild_user_isolation_and_message_edits(self):
        """다른 사용자와 섞지 않고 동일 메시지 수정·중복 이벤트는 개수를 늘리지 않는다."""
        from util.spam import observe_message
        first=self.message('정상 내용')
        self.observe(first,100)
        self.assertIsNone(observe_message(self.db,first,101))
        first.content='가'*50
        self.assertIsNotNone(self.observe(first,102))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM spam_messages').fetchone()[0],1)
        with self.db:
            self.db.execute('DELETE FROM spam_messages')
        for index in range(6):
            self.member.id=101+index
            self.assertIsNone(self.observe(self.message('동일 문구'),100))

    def test_consumed_messages_do_not_make_repeated_incidents(self):
        """한 묶음이 여러 조건을 충족해도 한 사건이며 다음 문구 하나로 재처벌하지 않는다."""
        from util.spam import claim_spam
        message=None
        detection=None
        for index in range(4):
            message=self.message('동일 문구')
            detection=self.observe(message,100+index)
        action,plan=claim_spam(self.db,message,detection,103)
        self.assertEqual(plan['kind'],'warn')
        self.assertEqual(len(plan['delete_targets']),4)
        self.assertIsNone(claim_spam(self.db,message,detection,103))
        self.assertIsNone(self.observe(self.message('동일 문구'),104))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM moderation_actions WHERE source='spam'").fetchone()[0],1)

    def test_24_hour_escalation_and_review(self):
        """24시간 단계가 0·60·300·1800·3600초이며 DB 복원·만료 후 초기화된다."""
        from util.spam import claim_spam
        for index,expected in enumerate((0,60,300,1800,3600,3600)):
            message=self.message('가'*50)
            detected=self.observe(message,100+index)
            action,plan=claim_spam(self.db,message,detected,100+index)
            self.assertEqual(plan['seconds'],expected)
            self.assertEqual(plan['review_required'],index>=4)
        message=self.message('가'*50)
        action,plan=claim_spam(self.db,message,self.observe(message,86600),86600)
        self.assertEqual(plan['kind'],'warn')
        self.assertEqual(self.db.execute('SELECT spam_count FROM moderation_actions WHERE id=?',(action,)).fetchone()[0],1)

    async def test_bots_webhooks_and_single_execution(self):
        """봇·웹훅을 제외하고 일반 채널의 중복 이벤트를 한 번만 집행한다."""
        from cogs.moderation import Moderation
        from util.spam import EXEMPT_CHANNEL_ID
        cog=Moderation(self.bot)
        cog.enforce=AsyncMock()
        cog.flush_punishment_logs=AsyncMock()
        with patch('cogs.moderation.db',self.db):
            self.member.bot=True
            await cog.inspect_message(self.message('가'*50))
            self.member.bot=False
            webhook=self.message('가'*50)
            webhook.webhook_id=55
            await cog.inspect_message(webhook)
            cog.enforce.assert_not_awaited()
            message=self.message('가'*50)
            await cog.inspect_message(message)
            await cog.inspect_message(message)
        cog.enforce.assert_awaited_once()

    async def test_special_channel_deletes_without_sanctions_news_or_count(self):
        """지정 채널의 도배만 삭제하고 안내·제재·횟수·뉴스를 만들지 않는다."""
        from cogs.moderation import Moderation
        from util.spam import EXEMPT_CHANNEL_ID
        cog=Moderation(self.bot)
        cog.send_notice=AsyncMock()
        cog.apply_timeout=AsyncMock()
        cog.flush_punishment_logs=AsyncMock()
        message=self.message('가'*50,channel=EXEMPT_CHANNEL_ID)
        with patch('cogs.moderation.db',self.db):
            await cog.inspect_message(message)
            await cog.inspect_message(message)
        message.delete.assert_awaited_once()
        cog.send_notice.assert_not_awaited()
        cog.apply_timeout.assert_not_awaited()
        cog.flush_punishment_logs.assert_not_awaited()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM moderation_actions WHERE source='spam'").fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM moderation_notifications').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM regional_punishment_news').fetchone()[0],0)

    def test_delete_only_window_is_separate_from_normal_channels(self):
        """삭제 전용 채널의 메시지를 일반 채널 제재 감지에 합산하지 않는다."""
        from util.spam import EXEMPT_CHANNEL_ID,observe_message,detect_spam
        for index in range(4):
            message=self.message('반복 문구',channel=EXEMPT_CHANNEL_ID if index<2 else 88)
            rows=observe_message(self.db,message,100+index,EXEMPT_CHANNEL_ID)
            self.assertIsNone(detect_spam(rows,message.id,message.content,100+index))

    async def test_real_enforcement_logs_review_and_related_deletion(self):
        """집행기는 관련 메시지를 GET 없이 삭제하고 5회 검토 표시를 로그에 남긴다."""
        from cogs.moderation import Moderation
        from util.spam import claim_spam
        cog=Moderation(self.bot)
        cog.flush_punishment_logs=AsyncMock()
        cog.apply_timeout=AsyncMock()
        cog.send_notice=AsyncMock()
        for index in range(5):
            message=self.message('가'*50)
            action,plan=claim_spam(self.db,message,self.observe(message,100+index),100+index)
        with patch('cogs.moderation.db',self.db):
            await cog.enforce(message,action,plan)
            row=self.db.execute("SELECT payload FROM moderation_notifications WHERE log_id=(SELECT MAX(id) FROM moderation_logs WHERE event='집행 완료')").fetchone()
            embed=cog.build_punishment_log(1,json.loads(row['payload']))
        message.delete.assert_awaited_once()
        self.assertTrue(any(field.name=='📄 처벌 사유' and '도배 감지' in field.value for field in embed.fields))
        self.assertTrue(any('관리자 검토 필요' in field.value for field in embed.fields))
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM moderation_logs WHERE action_id=? AND event='검토 대상 감지'",(action,)).fetchone())

    async def test_cleanup_permission_bounds_and_replay(self):
        """일반 사용자를 거부하고 관리자 청소 결과·동일 요청 추가 삭제 방지를 확인한다."""
        from cogs.official_commands import OfficialCommands
        self.bot.public_config={'TICKET_ADMIN_ROLE_IDS':['9']}
        cog=OfficialCommands(self.bot)
        role=MagicMock(spec=discord.Role)
        role.id=9
        role.is_default.return_value=False
        self.channel.permissions_for.return_value=SimpleNamespace(manage_messages=True,view_channel=True,read_message_history=True)
        self.channel.purge=AsyncMock(return_value=[object(),object()])
        interaction=SimpleNamespace(id=555,guild_id=99,guild=SimpleNamespace(me=object()),channel_id=88,
            channel=self.channel,user=self.member,response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
        with patch('cogs.official_commands.db',self.db):
            with self.assertRaises(ValueError):
                await cog.cleanup.callback(cog,interaction,2)
            self.member.roles=[role]
            with self.assertRaises(ValueError):
                await cog.cleanup.callback(cog,interaction,101)
            await cog.cleanup.callback(cog,interaction,2)
            await cog.cleanup.callback(cog,interaction,2)
        self.channel.purge.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT deleted FROM message_cleanup_requests').fetchone()[0],2)


class PrisonCitizenTests(unittest.IsolatedAsyncioTestCase):
    """기존 형기 DB와 가짜 Discord 역할로 시민 역할의 임시 보관을 검증한다."""

    async def asyncSetUp(self):
        """시민·감옥·기타 역할과 실제 변경을 반영하는 가짜 멤버를 준비한다."""
        from cogs.prison import Prison
        self.db=sqlite3.connect(":memory:")
        self.db.row_factory=sqlite3.Row
        self.db.executescript(SCHEMA)
        self.stamp=int(time.time())
        self.roles={}
        for identifier in (55,66,77):
            role=MagicMock(spec=discord.Role)
            role.id,role.managed=identifier,False
            role.is_default.return_value=False
            role.__ge__.return_value=False
            self.roles[identifier]=role
        self.guild=SimpleNamespace(id=99,owner_id=1,get_role=self.roles.get,
            me=SimpleNamespace(top_role=100,guild_permissions=SimpleNamespace(moderate_members=True,manage_roles=True)))
        self.member=SimpleNamespace(id=101,guild=self.guild,roles=[self.roles[66],self.roles[77]],
            timed_out_until=None,top_role=1,guild_permissions=SimpleNamespace(administrator=False))
        async def add_roles(*roles,**kwargs):
            """역할 부여가 멤버의 실제 역할 목록에 반영되게 한다."""
            self.member.roles.extend(role for role in roles if role not in self.member.roles)
        async def remove_roles(*roles,**kwargs):
            """역할 제거가 실제 역할 목록에 반영되게 한다."""
            self.member.roles[:]=[role for role in self.member.roles if role not in roles]
        async def timeout(until,**kwargs):
            """타임아웃 적용 상태를 다음 정산에서 읽을 수 있게 한다."""
            self.member.timed_out_until=until
        self.add_roles,self.remove_roles=add_roles,remove_roles
        self.member.add_roles=AsyncMock(side_effect=add_roles)
        self.member.remove_roles=AsyncMock(side_effect=remove_roles)
        self.member.timeout=AsyncMock(side_effect=timeout)
        self.guild.fetch_member=AsyncMock(return_value=self.member)
        self.bot=SimpleNamespace(citizen_role_id=66,user=SimpleNamespace(id=999),
            get_cog=lambda name:SimpleNamespace(lock=asyncio.Lock()))
        self.cog=Prison(self.bot)
        self.db_patch=patch('cogs.prison.db',self.db)
        self.db_patch.start()
        await self.cog.cog_load()
        self.action_id=self.sentence(self.stamp+3600)

    async def asyncTearDown(self):
        """실제 서버나 운영 DB 없이 테스트 연결만 정리한다."""
        self.db_patch.stop()
        self.db.close()

    def sentence(self,ends):
        """동일 사용자의 감옥 형기를 기존 제재 구조로 추가한다."""
        with transaction(self.db) as cursor:
            action=cursor.execute("INSERT INTO moderation_actions(message_id,guild_id,channel_id,user_id,rule_ids,punishment_type,reason,created_at,sanction_status,status) VALUES (?,99,88,101,'[]','timeout','test',?,'success','success')",
                (1000+self.db.execute('SELECT COUNT(*) FROM moderation_actions').fetchone()[0],self.stamp)).lastrowid
            cursor.execute('INSERT INTO prison_sentences VALUES (?,?,?,?,1)',(action,101,self.stamp,ends))
            cursor.execute('INSERT OR IGNORE INTO prison_states(user_id,role_id) VALUES (101,55)')
        return action

    def expire(self):
        """테스트 형기를 모두 만료시킨다."""
        with self.db:
            self.db.execute('UPDATE prison_sentences SET ends_at=?',(self.stamp-1,))

    def state(self):
        """시민 역할 복구 예약을 확인한다."""
        return dict(self.db.execute('SELECT * FROM prison_states WHERE user_id=101').fetchone())

    async def test_citizen_removed_and_restored_on_expiry(self):
        """기존 시민 역할만 제거·복구하며 다른 역할과 중복 부여를 보호한다."""
        await self.cog.apply_user(self.guild,101)
        self.assertNotIn(self.roles[66],self.member.roles)
        self.assertIn(self.roles[77],self.member.roles)
        self.assertEqual(self.state()['citizen_restore'],1)
        self.expire()
        await self.cog.apply_user(self.guild,101)
        self.assertIn(self.roles[66],self.member.roles)
        self.assertNotIn(self.roles[55],self.member.roles)
        self.assertIn(self.roles[77],self.member.roles)
        self.assertEqual(self.state()['citizen_restore'],0)
        self.member.add_roles.reset_mock()
        await self.cog.apply_user(self.guild,101)
        self.member.add_roles.assert_not_awaited()

    async def test_non_citizen_does_not_gain_role_on_release(self):
        """수감 전에 시민이 아니면 석방 때 시민 역할을 새로 주지 않는다."""
        self.member.roles=[self.roles[77]]
        await self.cog.apply_user(self.guild,101)
        self.assertEqual(self.state()['citizen_restore'],0)
        self.expire()
        await self.cog.apply_user(self.guild,101)
        self.assertNotIn(self.roles[66],self.member.roles)

    async def test_restart_and_other_active_sentence_preserve_snapshot(self):
        """재시작·중복 수감이 최초 복구 기록을 덮어쓰거나 조기 복구하지 않는다."""
        from cogs.prison import Prison
        await self.cog.apply_user(self.guild,101)
        snapshot=self.state()['citizen_snapshot_at']
        restored=Prison(self.bot)
        await restored.cog_load()
        self.sentence(self.stamp+7200)
        with self.db:
            self.db.execute('UPDATE prison_sentences SET ends_at=? WHERE action_id=?',(self.stamp-1,self.action_id))
        await restored.apply_user(self.guild,101)
        self.assertNotIn(self.roles[66],self.member.roles)
        self.assertEqual(self.state()['citizen_restore'],1)
        self.assertEqual(self.state()['citizen_snapshot_at'],snapshot)
        self.expire()
        await restored.apply_user(self.guild,101)
        self.assertIn(self.roles[66],self.member.roles)

    async def test_remove_failure_keeps_original_role_record(self):
        """Discord 제거 실패 전에도 원래 역할 보유 사실을 DB에 먼저 남긴다."""
        self.member.remove_roles.side_effect=discord.Forbidden(SimpleNamespace(status=403,reason='Forbidden'),'test')
        with self.assertRaises(discord.Forbidden):
            await self.cog.apply_user(self.guild,101)
        self.assertEqual(self.state()['citizen_restore'],1)
        self.member.remove_roles.side_effect=self.remove_roles
        await self.cog.apply_user(self.guild,101)
        self.assertNotIn(self.roles[66],self.member.roles)

    async def test_restore_failure_retries_without_losing_snapshot(self):
        """석방 중 시민 역할 부여 실패는 복구 정보를 유지하여 다시 시도한다."""
        await self.cog.apply_user(self.guild,101)
        self.expire()
        self.member.add_roles.side_effect=discord.Forbidden(SimpleNamespace(status=403,reason='Forbidden'),'test')
        with self.assertRaises(discord.Forbidden):
            await self.cog.apply_user(self.guild,101)
        self.assertEqual(self.state()['citizen_restore'],1)
        self.member.add_roles.side_effect=self.add_roles
        await self.cog.apply_user(self.guild,101)
        self.assertIn(self.roles[66],self.member.roles)
        self.assertEqual(self.state()['citizen_restore'],0)

    async def test_citizenship_application_is_blocked_while_imprisoned(self):
        """시민권 신청으로 수감 중 시민 역할을 다시 받을 수 없다."""
        from cogs.civic_services import CivicServices
        service=CivicServices(self.bot)
        self.member.add_roles.reset_mock()
        with patch('cogs.civic_services.db',self.db):
            with self.assertRaisesRegex(ValueError,'수감 중'):
                await service.grant(self.member)
        self.member.add_roles.assert_not_awaited()

    async def test_pending_execution_does_not_restore_citizen(self):
        """형기가 끝나도 예약 처형 격리 중에는 시민 역할을 복구하지 않는다."""
        await self.cog.apply_user(self.guild,101)
        self.expire()
        with self.db:
            self.db.execute("INSERT INTO scheduled_executions(action_id,user_id,due_at,original_roles,status) VALUES (?,101,?,'[]','scheduled')",(self.action_id,self.stamp+5000))
        await self.cog.apply_user(self.guild,101)
        self.assertNotIn(self.roles[66],self.member.roles)
        self.assertEqual(self.state()['citizen_restore'],1)


    async def test_role_prison_does_not_apply_timeout(self):
        """타임아웃 권한 없이도 감옥 역할은 적용하며 새 타임아웃은 만들지 않는다."""
        self.guild.me.guild_permissions.moderate_members = False
        await self.cog.apply_user(self.guild, 101)
        self.member.timeout.assert_not_awaited()
        self.assertIn(self.roles[55], self.member.roles)
        self.assertIsNone(self.db.execute('SELECT timeout_applied_until FROM moderation_actions WHERE id=?', (self.action_id,)).fetchone()[0])

    async def test_button_reduction_is_idempotent(self):
        """동일 버튼 요청을 재처리해도 5초가 한 번만 차감된다."""
        from util.prison import shorten_sentence
        first = shorten_sentence(self.db, 2001, 101, 99, self.stamp)
        repeated = shorten_sentence(self.db, 2001, 101, 99, self.stamp)
        self.assertEqual(first, repeated)
        self.assertEqual(first['ends_at'], self.stamp + 3595)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM prison_button_requests').fetchone()[0], 1)

    async def test_button_multiple_sentences_release_five_seconds_earlier(self):
        """여러 형기가 겹쳐도 실제 석방 예정이 5초 앞당겨진다."""
        from util.prison import shorten_sentence
        self.sentence(self.stamp + 7200)
        result = shorten_sentence(self.db, 2001, 101, 99, self.stamp)
        self.assertEqual(result['ends_at'], self.stamp + 7195)
        self.assertEqual([row[0] for row in self.db.execute('SELECT ends_at FROM prison_sentences ORDER BY action_id')], [self.stamp + 3595, self.stamp + 7195])

    async def test_button_final_seconds_release_roles(self):
        """남은 형기가 5초 이하면 종료하고 감옥 제거와 기존 시민 역할 복구를 정산한다."""
        from util.prison import shorten_sentence
        await self.cog.apply_user(self.guild, 101)
        with self.db:
            self.db.execute('UPDATE prison_sentences SET ends_at=?', (self.stamp + 3,))
        result = shorten_sentence(self.db, 2001, 101, 99, self.stamp)
        self.assertEqual(result['reduced'], 3)
        await self.cog.apply_user(self.guild, 101)
        self.assertNotIn(self.roles[55], self.member.roles)
        self.assertIn(self.roles[66], self.member.roles)

    async def test_button_indefinite_and_wrong_guild_denied(self):
        """무기 형기와 다른 서버 요청은 변경하지 않는다."""
        from util.prison import shorten_sentence
        with self.db:
            self.db.execute('UPDATE prison_sentences SET ends_at=NULL')
        with self.assertRaises(ValueError):
            shorten_sentence(self.db, 2001, 101, 99, self.stamp)
        with self.assertRaises(ValueError):
            shorten_sentence(self.db, 2002, 101, 98, self.stamp)
        self.assertIsNone(self.db.execute('SELECT ends_at FROM prison_sentences').fetchone()[0])

    async def test_unrelated_timeout_is_preserved(self):
        """감옥이 소유하지 않은 타임아웃은 버튼 기능 도입 후에도 해제하지 않는다."""
        self.member.timed_out_until = datetime.fromtimestamp(self.stamp + 600, timezone.utc)
        await self.cog.apply_user(self.guild, 101)
        self.member.timeout.assert_not_awaited()

    async def test_prison_button_callback_and_channel_guard(self):
        """실제 버튼 처리 경로는 본인만 차감하고 감옥 밖 요청은 거부한다."""
        self.bot.target_guild = SimpleNamespace(id=99)
        self.bot.public_config = {'PRISON_CHANNEL_ID': '88'}
        user = Mock(spec=discord.Member)
        user.id, user.bot = 101, False
        click = SimpleNamespace(id=2001, guild_id=99, channel_id=88, user=user, guild=self.guild,
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
        with patch('time.time', return_value=self.stamp):
            await self.cog.shorten(click)
            await self.cog.shorten(click)
        self.assertEqual(self.db.execute('SELECT ends_at FROM prison_sentences').fetchone()[0], self.stamp + 3595)
        self.assertTrue(click.followup.send.call_args.kwargs['ephemeral'])
        click.channel_id = 89
        await self.cog.shorten(click)
        click.response.send_message.assert_awaited_once()

    async def test_persistent_prison_view_registered(self):
        """재시작한 처리기가 동일한 영구 버튼을 등록한다."""
        from cogs.prison import Prison
        self.bot.add_view = Mock()
        restored = Prison(self.bot)
        await restored.cog_load()
        self.assertTrue(restored.view.is_persistent())
        self.assertEqual(restored.view.children[0].custom_id, self.cog.view.children[0].custom_id)
        self.bot.add_view.assert_called_once_with(restored.view)


class FinePaymentTests(unittest.IsolatedAsyncioTestCase):
    """기존 벌금 원장을 사용한 본인 납부 버튼과 원자적 자금 이동을 검증한다."""

    async def asyncSetUp(self):
        """독립 경제 DB와 실제 외부 요청 없는 DM 상호작용을 준비한다."""
        from cogs.fines import Fines
        self.db=sqlite3.connect(":memory:")
        self.db.row_factory=sqlite3.Row
        self.db.executescript(SCHEMA)
        self.stamp=int(time.time())
        self.guild=SimpleNamespace(id=99,owner_id=1,me=SimpleNamespace())
        self.actor=Mock(spec=discord.Member)
        self.actor.id,self.actor.guild,self.actor.roles=1,self.guild,[]
        self.target=Mock(spec=discord.Member)
        self.target.id,self.target.guild,self.target.roles,self.target.bot=101,self.guild,[],False
        self.target.send=AsyncMock()
        open_account(self.db,101,1,'open101',self.stamp)
        self.admin=SimpleNamespace(id=1001,user=self.actor,guild=self.guild,guild_id=99,channel_id=88,
            extras={},followup=SimpleNamespace(send=AsyncMock()))
        self.result,_=levy_fine(self.db,self.admin,self.target,100,'test',self.stamp,99)
        self.economy=SimpleNamespace(lock=asyncio.Lock(),catch_up=AsyncMock())
        self.punishments=SimpleNamespace(lock=asyncio.Lock(),flush_logs=AsyncMock())
        self.guild.fetch_member=AsyncMock(return_value=self.target)
        self.bot=SimpleNamespace(target_guild=SimpleNamespace(id=99),add_view=Mock(),
            get_guild=Mock(return_value=self.guild),get_cog=lambda name:self.economy if name=='Economy' else self.punishments)
        self.cog=Fines(self.bot)
        self.db_patch=patch('cogs.fines.db',self.db)
        self.db_patch.start()
        await self.cog.cog_load()

    async def asyncTearDown(self):
        """테스트 View와 메모리 DB만 정리한다."""
        self.cog.cog_unload()
        self.db_patch.stop()
        self.db.close()

    def fund(self,amount):
        """테스트 자금을 기존 발행 함수로 준비한다."""
        with transaction(self.db) as cursor:
            move_money(cursor,'mint','user:101',amount,'issuance',f'fund:{amount}:{time.time_ns()}',self.stamp)

    def click(self,identifier):
        """DM 납부 버튼의 가짜 상호작용을 만든다."""
        return SimpleNamespace(id=identifier,user=self.target,guild_id=None,
            response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()),
            message=SimpleNamespace(edit=AsyncMock()))

    def balances(self):
        """테스트 시민과 국고 잔액을 확인한다."""
        return (self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],
                self.db.execute('SELECT balance FROM treasury WHERE id=1').fetchone()[0])

    async def test_partial_payment_and_request_replay(self):
        """가능 금액만 납부하고 같은 요청은 잔액이 늘어도 추가 징수하지 않는다."""
        from util.fines import pay_unpaid_fines
        self.fund(40)
        result,created=pay_unpaid_fines(self.db,2001,101,99,self.stamp)
        self.assertTrue(created)
        self.assertEqual((result['paid'],result['due']),(40,60))
        self.assertEqual(self.balances(),(0,40))
        self.fund(100)
        repeated,created=pay_unpaid_fines(self.db,2001,101,99,self.stamp)
        self.assertFalse(created)
        self.assertEqual(repeated,result)
        self.assertEqual(self.balances(),(100,40))
        final,_=pay_unpaid_fines(self.db,2002,101,99,self.stamp)
        self.assertEqual((final['paid'],final['due']),(60,0))
        self.assertEqual(self.balances(),(40,100))

    async def test_payment_after_reduction_and_refund(self):
        """최신 감형액을 반영하고 납부 후 추가 감형 환불도 기존 원장과 일치한다."""
        from util.fines import pay_unpaid_fines
        self.admin.id=1002
        reduce_fines(self.db,self.admin,self.target,30,self.stamp,99)
        self.fund(80)
        result,_=pay_unpaid_fines(self.db,2001,101,99,self.stamp)
        self.assertEqual((result['paid'],result['due']),(70,0))
        self.admin.id=1003
        result,_=reduce_fines(self.db,self.admin,self.target,20,self.stamp,99)
        self.assertEqual(result['refunded'],20)
        self.assertEqual(self.balances(),(30,50))

    async def test_multiple_fines_are_paid_oldest_first(self):
        """잔액이 여러 벌금보다 적으면 오래된 미납부터 납부한다."""
        from util.fines import pay_unpaid_fines
        self.admin.id=1002
        levy_fine(self.db,self.admin,self.target,100,'second',self.stamp+1,99)
        self.fund(150)
        result,_=pay_unpaid_fines(self.db,2001,101,99,self.stamp+2)
        self.assertEqual((result['paid'],result['due']),(150,50))
        self.assertEqual([row[0] for row in self.db.execute('SELECT paid FROM financial_fines ORDER BY created_at,action_id')],[100,50])

    async def test_foreign_user_and_guild_are_denied(self):
        """다른 사람과 다른 서버에서 납부 버튼을 실행할 수 없다."""
        interaction=self.click(2001)
        interaction.user=SimpleNamespace(id=102,bot=False)
        with self.assertRaises(ValueError):
            await self.cog.pay(interaction,101)
        interaction.user=self.target
        interaction.guild_id=100
        with self.assertRaises(ValueError):
            await self.cog.pay(interaction,101)
        interaction.response.defer.assert_not_awaited()

    async def test_button_clicks_recalculate_and_do_not_overpay(self):
        """연속 버튼 요청이 동시에 들어와도 현재 미납 이상을 징수하지 않는다."""
        self.fund(150)
        first,second=self.click(2001),self.click(2002)
        await asyncio.gather(self.cog.pay(first,101),self.cog.pay(second,101))
        self.assertEqual(self.balances(),(50,100))
        self.assertEqual(self.cog.unpaid_total(101),0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type='fine'").fetchone()[0],1)
        first.message.edit.assert_awaited_once()
        self.assertTrue(first.message.edit.call_args.kwargs['view'].children[0].disabled)

    async def test_dm_button_and_restart_registration(self):
        """미납이 있는 DM에 영구 버튼을 붙이고 기존 벌금 대상의 버튼을 복원한다."""
        from cogs.fines import FinePaymentView
        embed=discord.Embed(title='벌금 통지서')
        await self.cog.notify(self.admin,self.target,embed,[self.result['action_id']])
        view=self.target.send.call_args.kwargs['view']
        self.assertIsInstance(view,FinePaymentView)
        self.assertTrue(view.is_persistent())
        self.assertIn('101',view.children[0].custom_id)
        self.bot.add_view.assert_called_once()
        self.assertTrue(any(field.name=='미납액 납부' for field in embed.fields))

    async def test_old_dm_after_forgiveness_does_not_charge(self):
        """오래된 통지서 버튼도 현재 감형·완납을 확인하여 추가 차감하지 않는다."""
        self.admin.id=1002
        reduce_fines(self.db,self.admin,self.target,None,self.stamp,99)
        self.fund(50)
        interaction=self.click(2001)
        await self.cog.pay(interaction,101)
        self.assertEqual(self.balances(),(50,0))
        self.assertEqual(self.cog.unpaid_total(101),0)
        self.assertIn('0 Nex',interaction.followup.send.call_args.kwargs['embed'].description)


class CitizensTests(unittest.IsolatedAsyncioTestCase):
    """실제 Discord와 프로젝트 DB에 접근하지 않고 시민 기능을 검사한다."""

    async def asyncSetUp(self):
        """등록 시민과 정상·중복 지역 역할을 독립 DB에 준비한다."""
        from cogs.citizens import Citizens
        from cogs.civic_services import CivicServices
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        open_account(self.db, 101, 1, 'test:citizen', 1700000000)
        self.db.execute('UPDATE citizens SET balance=777 WHERE user_id=101')
        self.db.execute('UPDATE departments SET role_id=201 WHERE id=1')
        self.db.execute('UPDATE departments SET role_id=202 WHERE id=2')
        self.db.commit()
        self.roles = {}
        for key in (200, 201, 202):
            role = MagicMock()
            role.id, role.managed = key, False
            role.is_default.return_value = False
            role.__ge__.return_value = False
            self.roles[key] = role
        self.guild = SimpleNamespace(id=99, get_role=self.roles.get,
            me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_roles=True), top_role=object()))
        self.member = SimpleNamespace(id=101, bot=False, guild=self.guild, roles=[], display_name='가상 시민')
        self.member.add_roles = AsyncMock(side_effect=self.add_roles)
        self.member.remove_roles = AsyncMock(side_effect=self.remove_roles)
        self.guild.fetch_member = AsyncMock(return_value=self.member)
        self.cogs = {'Economy': SimpleNamespace(lock=asyncio.Lock()), 'Punishments': SimpleNamespace(lock=asyncio.Lock())}
        self.bot = SimpleNamespace(target_guild=SimpleNamespace(id=99), citizen_role_id=200, get_cog=self.cogs.get)
        self.civic = CivicServices(self.bot)
        self.cogs['CivicServices'] = self.civic
        self.cog = Citizens(self.bot)
        self.patches = [patch.dict(Citizens.synchronize.__globals__, db=self.db), patch.dict(CivicServices.grant.__globals__, db=self.db)]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        """테스트 연결과 임시 모듈 설정을 되돌린다."""
        for item in reversed(self.patches):
            item.stop()
        self.db.close()

    def add_roles(self, *roles, **kwargs):
        """가짜 역할 부여를 실제 목록에 반영한다."""
        self.member.roles.extend(role for role in roles if role not in self.member.roles)

    def remove_roles(self, *roles, **kwargs):
        """가짜 역할 제거를 실제 목록에 반영한다."""
        self.member.roles = [role for role in self.member.roles if role not in roles]

    async def test_rejoin_preserves_and_reactivates(self):
        """재입장은 번호·재산·입국일을 보존하고 중복 없이 계좌 활동을 재개한다."""
        old = dict(self.db.execute('SELECT * FROM citizens WHERE user_id=101').fetchone())
        close_account_period(self.db, 101, 1700000100)
        await self.cog.synchronize(self.member)
        await self.cog.synchronize(self.member)
        row = self.db.execute('SELECT * FROM citizens WHERE user_id=101').fetchone()
        for key in ('citizen_id', 'balance', 'joined_at', 'department'):
            self.assertEqual(row[key], old[key])
        self.assertEqual(row['is_active'], 1)
        self.assertEqual({role.id for role in self.member.roles}, {200, 201})
        self.member.add_roles.assert_awaited_once()

    async def test_duplicate_and_wrong_region_repaired(self):
        """중복 지역 역할은 DB 거주지 하나로 복구한다."""
        self.member.roles = list(self.roles.values())
        await self.cog.synchronize(self.member)
        self.assertEqual({role.id for role in self.member.roles}, {200, 201})
        self.assertEqual(self.db.execute('SELECT department FROM citizens WHERE user_id=101').fetchone()[0], 1)

    async def test_unmanageable_duplicate_keeps_data(self):
        """제거할 수 없는 중복 역할이면 계좌를 변경하지 않고 오류를 알린다."""
        self.member.roles = [self.roles[202]]
        self.roles[202].managed = True
        with self.assertRaises(ValueError):
            await self.cog.synchronize(self.member)
        self.member.add_roles.assert_not_awaited()
        self.member.remove_roles.assert_not_awaited()

    async def test_pending_execution_is_protected(self):
        """예약 처형 대상의 시민 역할을 복구하지 않는다."""
        self.db.execute("INSERT INTO scheduled_executions(action_id,user_id,due_at,original_roles,status) VALUES (1,101,9999999999,'[]','scheduled')")
        self.db.commit()
        await self.cog.synchronize(self.member)
        self.member.add_roles.assert_not_awaited()

    async def test_active_prison_is_protected(self):
        """감옥 중에는 시민 역할 자동 복구로 수감 제한을 우회하지 않는다."""
        with patch.dict(self.cog.synchronize.__globals__, has_active_prison_sentence=lambda *args: True):
            await self.cog.synchronize(self.member)
        self.member.add_roles.assert_not_awaited()

    async def test_active_travel_is_protected(self):
        """이동 중에는 출발지 역할이 다시 부여되지 않는다."""
        self.db.execute('INSERT INTO travel(user_id,departure,destination,transport_id,price,started_at,arrival_at) VALUES (101,1,2,1,0,1,9999999999)')
        self.db.commit()
        await self.cog.synchronize(self.member)
        self.member.add_roles.assert_not_awaited()

    async def test_new_user_needs_citizen_role(self):
        """시민권 없는 신규 입장자는 임의 등록하지 않는다."""
        self.member.id = 102
        await self.cog.synchronize(self.member)
        self.assertIsNone(self.db.execute('SELECT 1 FROM citizens WHERE user_id=102').fetchone())
        self.member.roles = [self.roles[200]]
        await self.cog.synchronize(self.member)
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM citizens WHERE user_id=102').fetchone())

    async def test_categories_and_privacy(self):
        """일반 정보에 재산·처벌이 없고 각 본인 조회 분야는 기존 자료를 읽는다."""
        from cogs.citizens import citizen_embed
        embed, _, _ = citizen_embed(self.db, 101, '@everyone')
        self.assertIn('NR-', embed.fields[0].value)
        self.assertNotIn('777', str(embed.to_dict()))
        embed, _, _ = citizen_embed(self.db, 101, '시민', 'account')
        self.assertIn('777', str(embed.to_dict()))
        for category in ('stocks', 'punishments'):
            embed, page, pages = citizen_embed(self.db, 101, '시민', category, 999, 99)
            self.assertEqual((page, pages), (0, 1))
            self.assertIn('기록이 없습니다', str(embed.to_dict()))

    async def test_history_paging_and_other_guild_filter(self):
        """처벌은 지정 서버만 다섯 건씩 표시하고 페이지 범위를 제한한다."""
        from cogs.citizens import citizen_embed
        for index in range(7):
            self.db.execute("INSERT INTO moderation_actions(message_id,guild_id,channel_id,user_id,rule_ids,punishment_type,reason,created_at) VALUES (?,99,88,101,'[]','warn','사유',1700000000)", (index + 1,))
        self.db.execute("INSERT INTO moderation_actions(message_id,guild_id,channel_id,user_id,rule_ids,punishment_type,reason,created_at) VALUES (100,98,88,101,'[]','warn','다른서버비밀',1700000000)")
        self.db.commit()
        embed, page, pages = citizen_embed(self.db, 101, '시민', 'punishments', 999, 99)
        self.assertEqual((page, pages, len(embed.fields)), (1, 2, 2))
        self.assertNotIn('다른서버비밀', str(embed.to_dict()))

    async def test_dashboard_other_user_denied(self):
        """대시보드 소유자 외의 선택 조작을 차단한다."""
        from cogs.citizens import CitizenDashboard
        view = CitizenDashboard(self.cog, self.member)
        click = SimpleNamespace(user=SimpleNamespace(id=102), guild_id=99, response=SimpleNamespace(send_message=AsyncMock()))
        self.assertFalse(await view.interaction_check(click))
        click.response.send_message.assert_awaited_once()
        click.user.id = 101
        self.assertTrue(await view.interaction_check(click))

    async def test_stock_values_use_existing_holdings(self):
        """보유 주식의 평균 원가·평가액·수익률을 기존 원장에서 조회한다."""
        from cogs.citizens import citizen_embed
        self.db.execute("INSERT INTO companies(id,name,owner_id,department,created_at) VALUES (1,'가상기업',101,1,1)")
        self.db.execute("INSERT INTO stocks(id,company_id,symbol,price,previous_price,total_shares,available_shares,listed_at,updated_at) VALUES (1,1,'TEST',30,20,100,98,1,1)")
        self.db.execute("INSERT INTO holdings(user_id,stock_id,quantity,total_cost,updated_at) VALUES (101,1,2,40,1)")
        self.db.commit()
        embed, _, _ = citizen_embed(self.db, 101, '시민', 'stocks')
        text = str(embed.to_dict())
        self.assertIn('20.00 Nex', text)
        self.assertIn('60 Nex', text)
        self.assertIn('+50.00%', text)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0], 777)

    async def test_dashboard_callback_updates_category_and_page(self):
        """선택 콜백은 독립된 상태로 본인의 계좌 화면을 갱신한다."""
        from cogs.citizens import CitizenDashboard
        view = CitizenDashboard(self.cog, self.member)
        view.category, view.page = 'account', 0
        click = SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))
        await view.refresh(click)
        payload = click.response.edit_message.call_args.kwargs
        self.assertEqual(payload['embed'].title, '🪪 시민 계좌')
        self.assertTrue(view.previous.disabled)
        self.assertTrue(view.next.disabled)
        self.assertEqual([option.value for option in view.choose.options if option.default], ['account'])

    async def test_same_second_rejoin_reopens_account(self):
        """같은 초에 반복 입퇴장해도 이전 영수증으로 재활성화가 누락되지 않는다."""
        with patch('time.time', return_value=1700000300):
            await self.cog.synchronize(self.member)
            close_account_period(self.db, 101, 1700000300)
            await self.cog.synchronize(self.member)
        self.assertEqual(self.db.execute('SELECT is_active FROM citizens WHERE user_id=101').fetchone()[0], 1)


class LogDesignTests(unittest.IsolatedAsyncioTestCase):
    """사용자 양식과 원문 변경·비밀값 가림·이전 로그 호환을 검증한다."""

    async def asyncSetUp(self):
        """가상 작성자와 독립 메시지 대기열을 준비한다."""
        from cogs.audit_logs import AuditLogs
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.bot = SimpleNamespace(target_guild=SimpleNamespace(id=99), http=SimpleNamespace(token='fake-sensitive-value'),
            message_log_channel_id=90, command_log_channel_id=91, punishment_channel_id=92)
        self.cog = AuditLogs(self.bot)
        self.patch = patch.dict(AuditLogs.snapshot.__globals__, db=self.db)
        self.patch.start()
        self.payload = {'message_id': 123, 'user_id': 101, 'guild_id': 99, 'channel_id': 88,
            'event': 'create', 'at': 1796452080, 'content': '메시지 내용', 'content_available': True,
            'attachment_count': 1, 'author_name': '가상 시민', 'avatar_url': 'https://cdn.discordapp.com/avatar.png',
            'attachments': [{'filename': 'flag.png', 'image_url': 'https://cdn.discordapp.com/attachments/1/2/image.png'}]}

    async def asyncTearDown(self):
        """모듈 설정과 임시 기록을 정리한다."""
        self.patch.stop()
        self.db.close()

    async def test_message_template(self):
        """메시지 로그는 사용자 지정 필드와 파일명·이미지를 표시한다."""
        embed = self.cog.build_embed('message', self.payload)
        self.assertEqual(embed.title, '📝 메시지 전송 로그')
        self.assertEqual(embed.color.value, 0x5752F7)
        self.assertEqual(embed.author.name, '가상 시민')
        self.assertEqual([field.name for field in embed.fields], ['👤 작성자', '📍 채널', '🕒 전송 시간', '💬 메시지 내용', '📎 첨부파일', '사용자 ID', '메시지 ID'])
        self.assertEqual(embed.image.url, self.payload['attachments'][0]['image_url'])
        self.assertEqual(embed.footer.text, 'Nexus | 메시지 관리 시스템')

    async def test_edit_delete_and_old_payload(self):
        """수정 전후·삭제·작성자 미확인 기록도 새 양식으로 읽을 수 있다."""
        edit = self.cog.build_embed('message', {**self.payload, 'event': 'edit', 'before_content': '이전 내용'})
        self.assertIn('수정', edit.title)
        self.assertTrue(any('이전 내용' in field.value for field in edit.fields))
        old = {key: value for key, value in self.payload.items() if key not in ('attachments', 'author_name', 'avatar_url')}
        old.update(event='delete', user_id=None, content_available=False)
        embed = self.cog.build_embed('message', old)
        self.assertIn('삭제', embed.title)
        self.assertIn('원문 정보가 없어', str(embed.to_dict()))

    async def test_command_arguments_redact_nested(self):
        """중첩된 명령 인자는 표시하고 비밀 인자 이름과 값은 가린다."""
        from util.audit_logs import command_arguments
        interaction = SimpleNamespace(data={'options': [{'type': 1, 'name': '송금', 'options': [
            {'name': 'user', 'type': 6, 'value': '101'}, {'name': 'nex', 'type': 4, 'value': 100},
            {'name': 'api_key', 'type': 3, 'value': 'private-value'},
            {'name': 'reason', 'type': 3, 'value': 'fake-sensitive-value'}]}]})
        text = command_arguments(interaction, 'fake-sensitive-value')
        self.assertIn('user: <@101>', text)
        self.assertIn('nex: 100', text)
        self.assertNotIn('private-value', text)
        self.assertNotIn('fake-sensitive-value', text)

    async def test_command_template_and_record(self):
        """명령 인자와 작성자 정보를 저장하되 시작 단계는 중복 전송하지 않는다."""
        interaction = SimpleNamespace(id=123, guild_id=99, channel_id=88,
            user=SimpleNamespace(id=101, display_name='가상 시민', display_avatar=SimpleNamespace(url='https://cdn.discordapp.com/avatar.png')),
            data={'name': '계좌', 'options': [{'type': 1, 'name': '송금', 'options': [{'name': 'nex', 'type': 4, 'value': 100}]}]})
        self.cog.record_command(interaction, 'completed')
        payload = json.loads(self.db.execute('SELECT payload FROM audit_log_outbox').fetchone()[0])
        embed = self.cog.build_embed('command', payload)
        self.assertEqual(embed.color.value, 0x9B59B6)
        self.assertEqual(len(embed.fields), 8)
        self.assertIn('nex: 100', str(embed.to_dict()))
        self.assertTrue(any(field.name == '📊 실행 결과' and field.value == '성공' for field in embed.fields))
        self.assertIsNone(self.cog.build_embed('command', {**payload, 'phase': 'started'}))

    async def test_attachment_cache_survives_edit_and_delete(self):
        """첨부 수가 같아도 파일 교체를 감지하고 삭제 기록에 마지막 파일명을 남긴다."""
        author = SimpleNamespace(id=101, bot=False, display_name='가상 시민', display_avatar=SimpleNamespace(url='https://cdn.discordapp.com/avatar.png'))
        message = SimpleNamespace(id=123, guild=SimpleNamespace(id=99), channel=SimpleNamespace(id=88), author=author,
            content='본문', webhook_id=None, created_at=datetime.now(timezone.utc),
            attachments=[SimpleNamespace(filename='첫파일.png', url='https://cdn.discordapp.com/attachments/1/2/a.png', content_type='image/png')])
        await self.cog.on_message(message)
        payload = SimpleNamespace(guild_id=99, channel_id=88, message_id=123, cached_message=message,
            data={'attachments': [{'filename': '교체파일.png', 'url': 'https://cdn.discordapp.com/attachments/1/2/b.png', 'content_type': 'image/png'}]})
        await self.cog.on_raw_message_edit(payload)
        self.cog.record_delete(99, 88, 123)
        stored = self.db.execute("SELECT payload FROM audit_log_outbox WHERE event_key='message:123:delete'").fetchone()[0]
        self.assertIn('교체파일.png', stored)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM audit_log_outbox').fetchone()[0], 3)

    async def test_punishment_template_and_failure(self):
        """벌금 색상은 정수이고 실패·감형을 성공한 신규 집행으로 표시하지 않는다."""
        from util.log_embeds import punishment_embed
        action = {'id': 1, 'user_id': 101, 'punishment_type': 'fine', 'executor_id': 102,
            'sanction_status': 'success', 'reason': '법률 위반', 'fine_amount': 500, 'fine_paid': 300, 'fine_due': 200}
        payload = {'event': '집행 완료', 'result': 'success', 'occurred_at': 1796452080, 'actor_id': 102, 'detail': ''}
        embed = punishment_embed(action, payload, {'name': '가상 시민'})
        self.assertEqual(embed.title, '⚖️ 처벌 집행 로그 | 벌금')
        self.assertEqual(embed.color.value, 0xFF6600)
        self.assertEqual(len(embed.fields), 8)
        self.assertIn('#000001', embed.footer.text)
        failed = punishment_embed({**action, 'sanction_status': 'failed'}, {**payload, 'result': 'failed'}, {})
        self.assertNotIn('처벌 집행 로그', failed.title)
        self.assertIn('실패', str(failed.to_dict()))
        reduced = punishment_embed(action, {**payload, 'event': '처벌 감형'}, {})
        self.assertIn('처벌 감형', reduced.title)

    async def test_bounds_and_non_discord_image(self):
        """긴 입력과 외부 이미지 주소도 필드 길이를 지키고 외부 이미지는 연결하지 않는다."""
        from util.log_embeds import attachment_metadata
        records = attachment_metadata([{'filename': 'x.png', 'url': 'https://example.com/image.png'}])
        embed = self.cog.build_embed('message', {**self.payload, 'content': '@everyone **내용**' * 2000, 'attachments': records})
        self.assertFalse(embed.image.url)
        self.assertLessEqual(len(embed), 6000)
        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))

    async def test_existing_cache_migration_preserves_data(self):
        """구형 메시지 캐시를 반복 이전해도 본문과 대기열을 보존한다."""
        from util.audit_logs import migrate_audit_logs
        connection = sqlite3.connect(':memory:')
        connection.row_factory = sqlite3.Row
        try:
            connection.execute('CREATE TABLE audit_message_cache(message_id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,user_id INTEGER NOT NULL,content TEXT NOT NULL,attachment_count INTEGER NOT NULL DEFAULT 0,source_created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL,revision INTEGER NOT NULL DEFAULT 0)')
            connection.execute("INSERT INTO audit_message_cache VALUES (1,99,88,101,'기존 본문',0,1,1,0)")
            connection.commit()
            migrate_audit_logs(connection)
            migrate_audit_logs(connection)
            self.assertEqual(tuple(connection.execute('SELECT content,attachments FROM audit_message_cache').fetchone()), ('기존 본문', '[]'))
        finally:
            connection.close()


class RegionTests(unittest.IsolatedAsyncioTestCase):
    """지역 조회를 임시 원장·가짜 상호작용으로 확인한다."""

    async def asyncSetUp(self):
        """기존 지역이 있는 독립 DB와 본인 요청을 준비한다."""
        from cogs.regions import Regions
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        open_account(self.db, 101, 1, 'region-test', 1700000000)
        self.bot = SimpleNamespace(target_guild=SimpleNamespace(id=99), terminal_channel_ids={1: 88})
        self.cog = Regions(self.bot)
        self.patch = patch.dict(Regions.info.__globals__, db=self.db)
        self.patch.start()
        user = Mock(spec=discord.Member)
        user.id, user.bot = 101, False
        self.click = SimpleNamespace(user=user, guild_id=99, guild=SimpleNamespace(filesize_limit=1000000),
            response=SimpleNamespace(send_message=AsyncMock()))

    async def asyncTearDown(self):
        """운영 자료를 건드리지 않고 연결과 모듈 설정을 정리한다."""
        self.patch.stop()
        self.db.close()

    async def test_aggregate_cash_and_multiple_holdings(self):
        """주식이 여러 종목이어도 인구·현금을 중복 집계하지 않고 비재적 자산은 제외한다."""
        from util.regions import region_rows
        with self.db:
            self.db.execute('UPDATE citizens SET balance=100 WHERE user_id=101')
            self.db.execute("INSERT INTO companies(id,name,owner_id,department,created_at) VALUES (1,'가',101,1,1),(2,'나',101,1,1)")
            self.db.execute("INSERT INTO stocks(id,company_id,symbol,price,previous_price,total_shares,available_shares,listed_at,updated_at) VALUES (1,1,'A',30,30,100,98,1,1),(2,2,'B',20,20,100,97,1,1)")
            self.db.execute('INSERT INTO holdings(user_id,stock_id,quantity,total_cost,updated_at) VALUES (101,1,2,50,1),(101,2,3,50,1)')
        open_account(self.db, 102, 1, 'inactive', 1700000000)
        with self.db:
            self.db.execute('UPDATE citizens SET balance=9999,is_active=0 WHERE user_id=102')
        rows = region_rows(self.db)
        self.assertEqual((rows[0]['population'], rows[0]['cash'], rows[0]['stock_value'], rows[0]['assets']), (1, 100, 120, 220))
        self.assertEqual(rows[1]['population'], 0)

    async def test_region_lookup_optional_name_and_unicode(self):
        """지역 번호·정확한 이름·유니코드·기본 거주지와 잘못된 이름을 구분한다."""
        from util.regions import region_rows, select_region
        rows = region_rows(self.db)
        self.assertEqual(select_region(self.db, rows, 101)['id'], 1)
        self.assertEqual(select_region(self.db, rows, 101, '04')['id'], 4)
        self.assertEqual(select_region(self.db, rows, 101, ' LUMIE\u0300RE ')['id'], 4)
        with self.assertRaises(ValueError):
            select_region(self.db, rows, 999)
        with self.assertRaises(ValueError):
            select_region(self.db, rows, 101, '없는 지역')

    async def test_rank_ties_and_both_views(self):
        """동점은 공동 순위이며 한 명령에서 인구·총재산 두 순위를 표시한다."""
        from util.regions import regional_ranks
        ranked = regional_ranks([{'id': 3, 'assets': 0}, {'id': 2, 'assets': 100}, {'id': 1, 'assets': 100}], 'assets')
        self.assertEqual([(rank, row['id']) for rank, row in ranked], [(1, 1), (1, 2), (3, 3)])
        await self.cog.ranking(self.click)
        payload = self.click.response.send_message.call_args.kwargs
        self.assertIn('재적 시민 수 순위', payload['embed'].description)
        self.assertIn('총재산 순위', payload['embed'].description)
        self.assertTrue(payload['ephemeral'])

    async def test_info_terminal_population_and_empty_region(self):
        """정보는 현재 터미널 설정을 표시하고 인구가 없는 지역도 조회한다."""
        await self.cog.info(self.click)
        embed = self.click.response.send_message.call_args.kwargs['embed']
        self.assertTrue(any(field.name == '터미널' and field.value == '<#88>' for field in embed.fields))
        await self.cog.population(self.click, '2')
        embed = self.click.response.send_message.call_args.kwargs['embed']
        self.assertEqual(embed.fields[0].value, '0명')
        with self.db:
            self.db.execute('UPDATE citizens SET is_active=0')
        await self.cog.population(self.click, '1')
        self.assertEqual(self.click.response.send_message.call_args.kwargs['embed'].fields[1].value, '0.0%')

    async def test_guards_autocomplete_and_page_owner(self):
        """외부 서버 조회와 다른 사용자의 페이지 조작을 거부하고 자동완성을 제한한다."""
        from cogs.regions import RegionPages
        self.assertTrue(any(item.value == '4' for item in await self.cog.autocomplete(self.click, 'lumi')))
        self.click.guild_id = 98
        self.assertEqual(await self.cog.autocomplete(self.click, ''), [])
        with self.assertRaises(ValueError):
            await self.cog.listing(self.click)
        view = RegionPages('지역', ['내용'], 101, 99)
        self.assertFalse(await view.interaction_check(self.click))

    async def test_map_upload_and_file_closed(self):
        """지도 전송 후 파일을 닫고 첨부 용량 초과를 안내한다."""
        from cogs.regions import Regions
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '01.png'
            path.write_bytes(b'test-image')
            with patch.dict(Regions.map.__globals__, MAP_DIRECTORY=path.parent):
                await self.cog.map(self.click)
                payload = self.click.response.send_message.call_args.kwargs
                self.assertEqual(payload['embed'].image.url, 'attachment://nexus-region-01.png')
                self.assertTrue(payload['file'].fp.closed)
                self.click.guild.filesize_limit = 1
                with self.assertRaises(ValueError):
                    await self.cog.map(self.click)
            with patch.dict(Regions.map.__globals__, MAP_DIRECTORY=path.parent / 'missing'):
                with self.assertRaises(ValueError):
                    await self.cog.map(self.click)

    async def test_residence_selects_each_region_map(self):
        """모든 지역 번호를 같은 이름의 PNG로 연결하며 등록 거주지가 없으면 거부한다."""
        with tempfile.TemporaryDirectory() as directory:
            self.bot.public_config = {'REGION_MAP_DIR': directory}
            for region in range(1, 11):
                (Path(directory) / f'{region:02d}.png').write_bytes(b'fake-image')
                with self.db:
                    self.db.execute('UPDATE citizens SET department=? WHERE user_id=101', (region,))
                await self.cog.map(self.click)
                payload = self.click.response.send_message.call_args.kwargs
                self.assertEqual(payload['file'].filename, f'nexus-region-{region:02d}.png')
                self.assertIn(f'{region:02d}', payload['embed'].title)
            self.click.user.id = 999
            with self.assertRaises(ValueError):
                await self.cog.map(self.click)
