"""실제 봇·토큰·DB 없이 콘솔 실행기의 자식 프로세스를 검사한다."""

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('console_start', ROOT / 'Start.py')
start = importlib.util.module_from_spec(spec)
spec.loader.exec_module(start)


class ConsoleStartTests(unittest.TestCase):
    """가짜 봇 프로그램으로 동시 실행·정상 종료·강제 종료를 검증한다."""

    def test_two_processes_stop_using_existing_protocol(self):
        """별도 PID 두 개가 기존 종료 메시지를 받아 정상 종료한다."""
        with tempfile.TemporaryDirectory() as folder, patch.object(start, 'print_log'):
            script = Path(folder) / 'fake_bot.py'
            script.write_text("import sys\nprint('ready', flush=True)\nfor line in sys.stdin:\n    if line.strip() == 'NEXUS_STOP': break\n", encoding='utf-8')
            children = []
            try:
                for name in ('Nexus', 'ORBIT'):
                    process, reader = start.spawn_bot(name, script, sys.executable)
                    children.append((name, process, reader))
                self.assertNotEqual(children[0][1].pid, children[1][1].pid)
                self.assertTrue(all(process.poll() is None for _, process, _ in children))
            finally:
                start.stop_bots(children, timeout=5)
            self.assertTrue(all(process.returncode == 0 for _, process, _ in children))
            self.assertTrue(all(not reader.is_alive() for _, _, reader in children))

    def test_unresponsive_child_is_stopped(self):
        """종료 요청을 읽지 않는 자식도 제한 시간 뒤 정리한다."""
        with tempfile.TemporaryDirectory() as folder, patch.object(start, 'print_log'):
            script = Path(folder) / 'fake_stuck.py'
            script.write_text('import time\ntime.sleep(30)\n', encoding='utf-8')
            process, reader = start.spawn_bot('fake', script, sys.executable)
            start.stop_bots([('fake', process, reader)], timeout=0.1)
            self.assertIsNotNone(process.poll())
            self.assertFalse(reader.is_alive())

    def test_failed_bot_does_not_stop_other_bot(self):
        """한 프로세스가 실패해도 다른 프로세스는 종료 요청 전까지 유지된다."""
        with tempfile.TemporaryDirectory() as folder, patch.object(start, 'print_log'):
            failed = Path(folder) / 'failed.py'
            failed.write_text('raise SystemExit(7)\n', encoding='utf-8')
            alive = Path(folder) / 'alive.py'
            alive.write_text('import sys\nsys.stdin.readline()\n', encoding='utf-8')
            first, first_reader = start.spawn_bot('failed', failed, sys.executable)
            second, second_reader = start.spawn_bot('alive', alive, sys.executable)
            children = [('failed', first, first_reader), ('alive', second, second_reader)]
            try:
                self.assertEqual(first.wait(timeout=5), 7)
                self.assertIsNone(second.poll())
            finally:
                start.stop_bots(children, timeout=5)


if __name__ == '__main__':
    unittest.main()
