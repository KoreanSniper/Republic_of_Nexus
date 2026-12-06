"""그래프 렌더링을 DNS 작업자와 분리한 단기 프로세스에서 실행한다."""

import asyncio
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import weakref

ROOT = Path(__file__).resolve().parents[1]
TIMEOUT = 30
LIMITERS = weakref.WeakKeyDictionary()


async def chart_image(kind, points):
    """한 번에 하나의 그래프를 만들고 시간 초과·취소 시 해당 자식만 종료한다."""
    if kind not in ('treasury','shop') or not points or len(points) > 366:
        raise ValueError('그래프 종류 또는 표시할 잔액 기록을 확인하세요.')
    loop = asyncio.get_running_loop()
    guard = LIMITERS.setdefault(loop, asyncio.Lock())
    if guard.locked():
        raise ValueError('다른 그래프를 생성하고 있습니다. 잠시 후 다시 요청해주세요.')
    async with guard:
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, '-m', 'util.chart_worker', kind,
                cwd=str(ROOT), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            payload = json.dumps(points, ensure_ascii=True).encode('ascii')
            output, _ = await asyncio.wait_for(process.communicate(payload), timeout=TIMEOUT)
            if process.returncode != 0 or not output.startswith(b'\x89PNG\r\n\x1a\n'):
                raise ValueError('그래프 생성에 실패했습니다. 잠시 후 다시 요청해주세요.')
            return BytesIO(output)
        except TimeoutError:
            raise ValueError('그래프 생성이 30초를 초과해 중단했습니다. 잠시 후 다시 요청해주세요.') from None
        finally:
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
