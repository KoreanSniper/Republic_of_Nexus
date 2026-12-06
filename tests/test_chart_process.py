"""그래프 작업의 별도 프로세스 실행·시간 제한·취소 정리를 검사한다."""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from util.chart_process import chart_image


class ChartProcessTests(unittest.IsolatedAsyncioTestCase):
    """실제 서버 없이 그래프와 이벤트 루프의 분리를 확인한다."""

    async def test_real_png_and_loop_responsiveness(self):
        """실제 국고·상점 그래프를 만들면서 이벤트 루프가 계속 진행하는지 확인한다."""
        for kind in ('treasury','shop'):
            task = asyncio.create_task(chart_image(kind, [{'day': 1700000000, 'balance': 500,'gross':100,'net':97,'cost':10,'profit':87}]))
            ticks = 0
            while not task.done():
                await asyncio.sleep(0.01)
                ticks += 1
            image = await task
            try:
                self.assertTrue(image.getvalue().startswith(b'\x89PNG'))
                self.assertGreater(ticks, 1)
            finally:
                image.close()

    async def test_timeout_kills_only_child_and_releases_slot(self):
        """멈춘 렌더러만 종료하고 다음 그래프 요청을 허용한다."""
        process = Mock(returncode=None, communicate=AsyncMock(side_effect=TimeoutError), wait=AsyncMock())
        with patch('util.chart_process.asyncio.create_subprocess_exec', AsyncMock(return_value=process)):
            with self.assertRaisesRegex(ValueError, '30초'):
                await chart_image('treasury', [{'day': 1, 'balance': 1}])
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()
        process = Mock(returncode=0, communicate=AsyncMock(return_value=(b'\x89PNG\r\n\x1a\n', b'')))
        with patch('util.chart_process.asyncio.create_subprocess_exec', AsyncMock(return_value=process)):
            image = await chart_image('treasury', [{'day': 1, 'balance': 1}])
            image.close()

    async def test_cancellation_and_busy_request(self):
        """취소한 작업을 정리하고 연타로 자식 프로세스를 중복 생성하지 않는다."""
        entered = asyncio.Event()

        async def hanging(payload):
            """렌더러가 멈춘 상태를 재현한다."""
            entered.set()
            await asyncio.Future()

        process = Mock(returncode=None, communicate=hanging, wait=AsyncMock())
        with patch('util.chart_process.asyncio.create_subprocess_exec', AsyncMock(return_value=process)) as spawn:
            task = asyncio.create_task(chart_image('treasury', [{'day': 1, 'balance': 1}]))
            await entered.wait()
            with self.assertRaisesRegex(ValueError, '다른 그래프'):
                await chart_image('treasury', [{'day': 1, 'balance': 1}])
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(spawn.await_count, 1)
            process.kill.assert_called_once()

    async def test_worker_failure_and_invalid_request(self):
        """잘못된 입력과 렌더링 실패를 사용자용 오류로 처리한다."""
        with self.assertRaises(ValueError):
            await chart_image('unknown', [])
        process = Mock(returncode=1, communicate=AsyncMock(return_value=(b'', b'failure')))
        with patch('util.chart_process.asyncio.create_subprocess_exec', AsyncMock(return_value=process)):
            with self.assertRaisesRegex(ValueError, '생성에 실패'):
                await chart_image('treasury', [{'day': 1, 'balance': 1}])
