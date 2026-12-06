"""실제 봇 접속 없이 작업 스레드 준비와 정지 진단을 검증한다."""

import asyncio
import ast
import logging
from pathlib import Path
import socket
import threading
import unittest
from unittest.mock import patch

from util.runtime_threads import prepare_executor, HeartbeatDiagnostics, install_heartbeat_diagnostics


class RuntimeThreadsTests(unittest.TestCase):
    """접속 이후의 주소 조회·일반 작업이 새 스레드를 시작하지 않는지 검사한다."""

    def test_prepared_pool_dns_and_concurrent_jobs(self):
        """주소 조회와 작업이 기존 스레드만 재사용하고 이벤트 루프도 응답한다."""
        executor = prepare_executor(4)

        async def exercise():
            """준비된 실행기에 DNS와 병렬 작업을 전달한다."""
            loop = asyncio.get_running_loop()
            loop.set_default_executor(executor)
            with patch.object(threading.Thread, 'start', side_effect=AssertionError('실행 중 새 스레드 생성')):
                jobs = [asyncio.to_thread(lambda: threading.current_thread().name) for _ in range(20)]
                names = await asyncio.gather(*jobs)
                addresses = await loop.getaddrinfo('127.0.0.1', 443, type=socket.SOCK_STREAM)
                self.assertTrue(addresses)
                self.assertTrue(all(name.startswith('NexusIO') for name in names))
                await asyncio.sleep(0)

        try:
            asyncio.run(exercise())
        finally:
            executor.shutdown(wait=True)

    def test_diagnostics_throttle_and_normal_logs(self):
        """전체 스택은 하트비트 경고에만 제한적으로 출력한다."""
        handler = HeartbeatDiagnostics()
        normal = logging.LogRecord('discord.gateway', logging.WARNING, '', 1, 'normal warning', (), None)
        blocked = logging.LogRecord('discord.gateway', logging.WARNING, '', 1, 'Shard heartbeat blocked', (), None)
        with patch('util.runtime_threads.faulthandler.dump_traceback') as dump, patch('util.runtime_threads.time.monotonic', side_effect=[0, 10, 121]):
            handler.emit(normal)
            for _ in range(3):
                handler.emit(blocked)
            self.assertEqual(dump.call_count, 2)
            self.assertTrue(dump.call_args.kwargs['all_threads'])

    def test_diagnostics_failure_and_duplicate_install(self):
        """진단 출력 실패를 무시하며 반복 초기화로 핸들러를 늘리지 않는다."""
        record = logging.LogRecord('discord.gateway', logging.WARNING, '', 1, 'heartbeat blocked', (), None)
        with patch('util.runtime_threads.faulthandler.dump_traceback', side_effect=ValueError('닫힌 스트림')):
            HeartbeatDiagnostics().emit(record)
        logger = logging.getLogger('discord.gateway')
        original = logger.handlers[:]
        try:
            install_heartbeat_diagnostics()
            install_heartbeat_diagnostics()
            self.assertEqual(sum(isinstance(item, HeartbeatDiagnostics) for item in logger.handlers), 1)
        finally:
            logger.handlers[:] = original

    def test_executor_installed_before_login(self):
        """비밀 설정을 불러오지 않고 로그인 호출 전에 준비된 실행기가 연결되는지 검사한다."""
        tree = ast.parse((Path(__file__).resolve().parents[1] / 'main.py').read_text(encoding='utf-8'))
        bot_class = next(item for item in tree.body if isinstance(item, ast.ClassDef) and item.name == 'NexusBot')
        method = next(item for item in bot_class.body if isinstance(item, ast.AsyncFunctionDef) and item.name == 'start')
        executor = prepare_executor(2)
        checked = []

        class FakeBase:
            """실제 Discord 대신 로그인 직전 실행기만 관찰한다."""

            async def start(self, token, *, reconnect=True):
                """DNS 작업이 준비된 실행기에서 수행되는지 확인한다."""
                name = await asyncio.to_thread(lambda: threading.current_thread().name)
                checked.append((token, reconnect, name))

        minimal = ast.Module(body=[ast.ClassDef(name='NexusBot', bases=[ast.Name(id='FakeBase', ctx=ast.Load())], keywords=[], body=[method], decorator_list=[])], type_ignores=[])
        scope = {'asyncio': asyncio, 'FakeBase': FakeBase}
        exec(compile(ast.fix_missing_locations(minimal), '<접속 순서 검사>', 'exec'), scope)
        bot = scope['NexusBot']()
        bot.io_executor = executor
        try:
            asyncio.run(bot.start('가짜 토큰', reconnect=False))
            self.assertEqual(checked[0][:2], ('가짜 토큰', False))
            self.assertTrue(checked[0][2].startswith('NexusIO'))
        finally:
            executor.shutdown(wait=True)
