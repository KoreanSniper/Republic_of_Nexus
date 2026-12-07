"""실제 Discord·운영 원장 없이 출석 보상·복구·중단 보정을 검증한다."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_basics as fixture
from util.economy import KST, DAY, open_account, close_account_period
from util.attendance import (migrate_attendance, check_in, quote_repair, confirm_repair, resume_attendance,
    save_heartbeat, process_offline_batch, record_attendance, tenths_text)
from util.moderation import transaction


def tearDownModule():
    """검사용 스키마를 만든 임시 연결과 작업 폴더를 정리한다."""
    fixture.tearDownModule()


class AttendanceTests(unittest.TestCase):
    """경제 원장과 동일한 스키마에서 날짜·화폐·중복 요청을 검사한다."""

    def setUp(self):
        """예전부터 등록된 시민과 독립된 메모리 원장을 준비한다."""
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript(fixture.SCHEMA)
        migrate_attendance(self.db)
        self.day = int(datetime(2026, 12, 1, tzinfo=KST).timestamp())
        open_account(self.db, 101, 1, 'attendance-test', self.day-200*DAY)
        with self.db:
            self.db.execute('UPDATE citizens SET balance=1000 WHERE user_id=101')

    def tearDown(self):
        """검사용 원장만 닫는다."""
        self.db.close()

    def money(self):
        """시민과 국고의 정수 Nex 잔액을 반환한다."""
        return (self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],
                self.db.execute('SELECT balance FROM treasury WHERE id=1').fetchone()[0])

    def catch_up(self):
        """아주 작은 묶음으로 복구를 반복해 재실행 경로를 검사한다."""
        while process_offline_batch(self.db, self.day+4*DAY, limit=1):
            pass

    def test_alias_equivalent_duplicate_and_kst_midnight(self):
        """같은 날 두 번 요청해도 한 번 지급하고 한국 자정에 새 출석을 연다."""
        first = check_in(self.db, 101, self.day+DAY-1)
        repeated = check_in(self.db, 101, self.day+DAY-1)
        second = check_in(self.db, 101, self.day+DAY)
        self.assertTrue(first['created'])
        self.assertFalse(repeated['created'])
        self.assertEqual(first['reward_tenths'], 101)
        self.assertEqual(second['streak'], 2)
        self.assertEqual(second['reward_tenths'], 102)
        self.assertEqual(second['fraction_tenths'], 3)
        self.assertEqual(self.money()[0], 1020)

    def test_fraction_accumulation_and_broken_streak(self):
        """십분의 일 보상을 버리지 않고 누적하며 빠진 날짜가 있으면 일수가 초기화된다."""
        for offset in range(10):
            result = check_in(self.db, 101, self.day+offset*DAY)
        self.assertEqual(self.money()[0], 1105)
        self.assertEqual(result['fraction_tenths'], 5)
        self.assertEqual(check_in(self.db, 101, self.day+11*DAY)['streak'], 1)
        self.assertEqual(tenths_text(606), '60.6')

    def test_repair_cost_treasury_no_reward_and_recomputed_streak(self):
        """누락 이틀의 비용은 국고에 들어가고 이미 받은 보상은 소급 변경하지 않는다."""
        check_in(self.db, 101, self.day-3*DAY)
        today = check_in(self.db, 101, self.day)
        quote = quote_repair(self.db, 101, self.day+1)
        self.assertEqual(quote['days'], [self.day-2*DAY, self.day-DAY])
        before = self.money()[0]
        result = confirm_repair(self.db, 101, quote['id'], self.day+2)
        self.assertEqual(result['cost'], 200)
        self.assertEqual(self.money(), (before-200, 200))
        self.assertEqual(result['streak'], 4)
        record = self.db.execute('SELECT streak,reward_streak,reward_tenths FROM attendance_records WHERE user_id=101 AND day=?', (self.day,)).fetchone()
        self.assertEqual(tuple(record), (4, 1, today['reward_tenths']))
        self.assertEqual(self.db.execute("SELECT SUM(reward_tenths) FROM attendance_records WHERE kind='recovered'").fetchone()[0], 0)
        self.assertEqual(result, confirm_repair(self.db, 101, quote['id'], self.day+3))
        self.assertEqual(self.money(), (before-200, 200))

    def test_repair_seven_day_limit_and_max_three_consecutive(self):
        """가장 최근 삼 일을 선택하고 반복 확인으로 연속 제한을 우회하지 못한다."""
        quote = quote_repair(self.db, 101, self.day)
        self.assertEqual(quote['days'], [self.day-3*DAY, self.day-2*DAY, self.day-DAY])
        confirm_repair(self.db, 101, quote['id'], self.day+1)
        with self.assertRaises(ValueError):
            quote_repair(self.db, 101, self.day+2)
        with transaction(self.db) as cursor:
            for offset in range(1, 8):
                record_attendance(cursor, 101, self.day-offset*DAY, 'normal', self.day)
        with self.assertRaises(ValueError):
            quote_repair(self.db, 101, self.day+3)

    def test_insufficient_balance_or_foreign_quote_never_charges(self):
        """잔액 부족·타인 견적이면 기록과 국고를 함께 보존한다."""
        quote = quote_repair(self.db, 101, self.day)
        with self.db:
            self.db.execute('UPDATE citizens SET balance=0 WHERE user_id=101')
        with self.assertRaises(ValueError):
            confirm_repair(self.db, 101, quote['id'], self.day+1)
        self.assertEqual(self.money(), (0, 0))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM attendance_records').fetchone()[0], 0)
        with self.assertRaises(ValueError):
            confirm_repair(self.db, 102, quote['id'], self.day+1)

    def test_expired_or_changed_dates_rejected(self):
        """확인 대기 중 날짜가 복구되거나 오 분이 지나면 재청구하지 않는다."""
        quote = quote_repair(self.db, 101, self.day)
        with self.assertRaises(ValueError):
            confirm_repair(self.db, 101, quote['id'], self.day+300)
        with transaction(self.db) as cursor:
            record_attendance(cursor, 101, self.day-DAY, 'offline', self.day)
        before = self.money()
        with self.assertRaises(ValueError):
            confirm_repair(self.db, 101, quote['id'], self.day+1)
        self.assertEqual(self.money(), before)

    def test_partial_days_short_restart_and_first_start_no_compensation(self):
        """몇 분 장애·부분 날짜·최초 설치는 자동 보상 날짜를 만들지 않는다."""
        resume_attendance(self.db, self.day+12*3600)
        resume_attendance(self.db, self.day+12*3600+60)
        resume_attendance(self.db, self.day+DAY+10)
        self.assertFalse(process_offline_batch(self.db, self.day+DAY+10))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM attendance_records').fetchone()[0], 0)

    def test_heartbeat_boundary_is_conservative(self):
        """자정 직전 하트비트 뒤 삼십 초 불확실 구간은 완전 중단일로 간주하지 않는다."""
        resume_attendance(self.db, self.day-10)
        resume_attendance(self.db, self.day+DAY+10)
        self.assertFalse(process_offline_batch(self.db, self.day+DAY+10))

    def test_healthy_heartbeat_excludes_online_dates(self):
        """매일 정상 기록이 있던 날짜를 제외하고 실제 공백 날짜만 보정한다."""
        resume_attendance(self.db, self.day+3600)
        save_heartbeat(self.db, self.day+DAY+3600)
        save_heartbeat(self.db, self.day)
        resume_attendance(self.db, self.day+3*DAY+3600)
        days = [row[0] for row in self.db.execute('SELECT day FROM attendance_offline_days')]
        self.assertEqual(days, [self.day+2*DAY])

    def test_one_hundred_streak_three_offline_days_and_replay(self):
        """백 일 후 삼 일 중단은 20.1·20.2·20.3 보상을 중복 없이 지급한다."""
        for offset in range(100, 0, -1):
            check_in(self.db, 101, self.day-offset*DAY)
        resume_attendance(self.db, self.day-DAY+12*3600)
        resume_attendance(self.db, self.day+3*DAY+12*3600)
        before = self.money()[0]
        self.catch_up()
        rows = self.db.execute("SELECT streak,reward_tenths FROM attendance_records WHERE kind='offline' ORDER BY day").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(101, 201), (102, 202), (103, 203)])
        self.assertEqual(self.money()[0]-before, 60)
        self.assertEqual(self.db.execute('SELECT tenths FROM attendance_fractions').fetchone()[0], 6)
        resume_attendance(self.db, self.day+3*DAY+12*3600+1)
        self.catch_up()
        self.assertEqual(self.money()[0]-before, 60)

    def test_offline_registration_period_and_existing_attendance(self):
        """당시 미등록 시민을 제외하고 기존 출석에 중복 보상하지 않는다."""
        open_account(self.db, 102, 1, 'late-citizen', self.day+DAY+3600)
        close_account_period(self.db, 102, self.day+3*DAY+3600)
        check_in(self.db, 101, self.day)
        resume_attendance(self.db, self.day-DAY+3600)
        resume_attendance(self.db, self.day+3*DAY+3600)
        self.catch_up()
        rows = self.db.execute('SELECT day FROM attendance_records WHERE user_id=102').fetchall()
        self.assertEqual([row[0] for row in rows], [self.day+2*DAY])
        self.assertEqual(self.db.execute('SELECT kind FROM attendance_records WHERE user_id=101 AND day=?', (self.day,)).fetchone()[0], 'normal')

    def test_restore_pre_registration_day_not_allowed(self):
        """오늘 처음 등록한 시민은 가입 전 날짜를 복구할 수 없다."""
        open_account(self.db, 102, 1, 'new-citizen', self.day+1)
        with self.assertRaises(ValueError):
            quote_repair(self.db, 102, self.day+10)

    def test_concurrent_connections_reward_once(self):
        """서로 다른 연결의 동시 명령어도 날짜 고유 키와 트랜잭션으로 한 번 지급한다."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'attendance.db'
            connection = sqlite3.connect(path)
            self.db.backup(connection)
            connection.close()
            def invoke(index):
                """스레드마다 별도 연결을 열어 같은 날짜에 출석한다."""
                db = sqlite3.connect(path, timeout=5)
                db.row_factory = sqlite3.Row
                try:
                    return check_in(db, 101, self.day)['created']
                finally:
                    db.close()
            with ThreadPoolExecutor(max_workers=2) as executor:
                self.assertEqual(sorted(executor.map(invoke, range(2))), [False, True])
            connection = sqlite3.connect(path)
            try:
                self.assertEqual(connection.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0], 1010)
            finally:
                connection.close()

    def test_failed_reward_rolls_back_money_record_and_fraction(self):
        """지급 중 실패하면 계좌·출석·소수 적립을 모두 되돌린다."""
        from util.economy import move_money
        def fail_after_payment(*args, **kwargs):
            """계좌 변경까지 수행한 뒤 고의 오류로 롤백 경로를 검증한다."""
            move_money(*args, **kwargs)
            raise ValueError('지급 중단 검사')
        with patch('util.attendance.move_money', side_effect=fail_after_payment):
            with self.assertRaises(ValueError):
                check_in(self.db, 101, self.day)
        self.assertEqual(self.money(), (1000, 0))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM attendance_records').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM attendance_fractions').fetchone()[0], 0)

    def test_offline_batch_restart_resumes_after_saved_user(self):
        """일부 시민 정산 뒤 재시작해도 처리 위치 이후 시민만 지급한다."""
        open_account(self.db, 102, 1, 'second-citizen', self.day-10*DAY)
        resume_attendance(self.db, self.day-DAY+3600)
        resume_attendance(self.db, self.day+DAY+3600)
        self.assertTrue(process_offline_batch(self.db, self.day+DAY, limit=1))
        balance = self.money()[0]
        resume_attendance(self.db, self.day+DAY+3601)
        self.catch_up()
        self.assertEqual(self.money()[0], balance)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM attendance_records WHERE day=?', (self.day,)).fetchone()[0], 2)


class AttendanceUiTests(unittest.IsolatedAsyncioTestCase):
    """공식 별칭·서버 제한·복구 버튼의 실제 진입점을 검사한다."""

    async def test_official_command_aliases_and_guild_restriction(self):
        """출석 두 별칭은 같은 처리기로 연결되고 다른 서버는 거부한다."""
        from cogs.official_commands import OfficialCommands
        from cogs.attendance import Attendance
        target = NS(attend=AsyncMock(), repair=AsyncMock())
        bot = NS(get_cog=Mock(return_value=target), target_guild=NS(id=99))
        cog = OfficialCommands(bot)
        interaction = NS(guild_id=99, user=NS(id=101, bot=False))
        await cog.attendance_check.callback(cog, interaction)
        await cog.attendance_alias.callback(cog, interaction)
        await cog.attendance_repair.callback(cog, interaction)
        self.assertEqual(target.attend.await_count, 2)
        target.repair.assert_awaited_once_with(interaction)
        with self.assertRaises(ValueError):
            Attendance(bot).require(NS(guild_id=100, user=interaction.user))

    async def test_repair_view_persistent_and_embed_limits(self):
        """복구 확인 버튼이 재시작 가능한 식별자를 쓰고 필드가 제한 안에 있다."""
        from cogs.attendance import RecoveryView, attendance_embed, repair_embed
        view = RecoveryView(NS(), 'a'*32, 300)
        self.assertTrue(view.is_persistent())
        self.assertEqual(view.children[0].custom_id, 'nexus:attendance-repair:'+'a'*32)
        embed = attendance_embed(dict(created=True,day=0,streak=101,reward_tenths=201,paid_nex=20,fraction_tenths=1))
        self.assertLess(len(embed), 6000)
        self.assertIn('20.1', embed.fields[1].value)
        self.assertLess(len(repair_embed(dict(days=[0,DAY,2*DAY],cost=300))), 6000)
        view.stop()

    async def test_restart_restores_repair_view_and_repeated_confirm_charges_once(self):
        """저장된 버튼을 재시작 후 복구하고 실제 콜백을 두 번 눌러도 한 번 청구한다."""
        from cogs.attendance import Attendance
        case = AttendanceTests()
        case.setUp()
        cog = None
        try:
            quote = quote_repair(case.db, 101, case.day)
            economy = NS(cog_app_command_error=AsyncMock())
            bot = NS(target_guild=NS(id=99), add_view=Mock(), get_cog=Mock(return_value=economy))
            cog = Attendance(bot)
            interaction = NS(guild_id=99, user=NS(id=101, bot=False),
                response=NS(defer=AsyncMock()), edit_original_response=AsyncMock())
            with patch('cogs.attendance.db', case.db), patch('cogs.attendance.time.time', return_value=case.day+1):
                await cog.cog_load()
                view = cog.views[quote['id']]
                await view.confirm(interaction)
                await view.confirm(interaction)
            self.assertEqual(case.money(), (700, 300))
            self.assertEqual(case.db.execute("SELECT COUNT(*) FROM attendance_records WHERE kind='recovered'").fetchone()[0], 3)
            economy.cog_app_command_error.assert_not_awaited()
        finally:
            if cog:
                cog.cog_unload()
            case.tearDown()

    async def test_heartbeat_worker_requires_live_connection(self):
        """준비되지 않았거나 끊긴 연결에서는 하트비트를 저장하지 않는다."""
        from cogs.attendance import Attendance
        bot = NS(target_guild=NS(id=99),get_guild=Mock(return_value=NS(unavailable=False)),is_ready=Mock(return_value=False))
        cog = Attendance(bot)
        cog.online = True
        cog.catch_up = AsyncMock()
        with patch('cogs.attendance.save_heartbeat') as heartbeat:
            await cog.worker.coro(cog)
            heartbeat.assert_not_called()
            bot.is_ready.return_value = True
            await cog.worker.coro(cog)
            heartbeat.assert_called_once()
            await cog.on_disconnect()
            await cog.worker.coro(cog)
            heartbeat.assert_called_once()
        cog.cog_unload()


if __name__ == '__main__':
    unittest.main()
