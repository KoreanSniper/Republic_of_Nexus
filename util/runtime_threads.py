"""접속 전 작업 스레드를 준비하고 하트비트 정지 시 전체 스택을 기록한다."""

from concurrent.futures import ThreadPoolExecutor
import faulthandler
import logging
import sys
import threading
import time


def prepare_executor(workers=8):
    """이벤트 루프 실행 전에 고정 수의 작업 스레드를 모두 기동한다."""
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='NexusIO')
    ready = threading.Barrier(workers + 1, timeout=10)
    release = threading.Event()

    def wait_ready():
        """각 작업자가 준비될 때까지 점유하여 모든 스레드를 미리 생성한다."""
        ready.wait()
        release.wait(15)

    try:
        jobs = [executor.submit(wait_ready) for _ in range(workers)]
        ready.wait()
        release.set()
        for job in jobs:
            job.result(timeout=10)
        return executor
    except BaseException:
        release.set()
        ready.abort()
        executor.shutdown(wait=False, cancel_futures=True)
        raise


class HeartbeatDiagnostics(logging.Handler):
    """하트비트 정지 경고에 전체 스레드 스택을 제한적으로 덧붙인다."""

    def __init__(self):
        """반복 경고마다 스택을 출력하지 않도록 마지막 기록 시각을 준비한다."""
        super().__init__(logging.WARNING)
        self.last_dump = None

    def emit(self, record):
        """최대 2분에 한 번 전체 스택을 출력하고 진단 실패는 원래 로깅을 막지 않는다."""
        if 'heartbeat blocked' not in record.getMessage():
            return
        stamp = time.monotonic()
        if self.last_dump is not None and stamp - self.last_dump < 120:
            return
        self.last_dump = stamp
        try:
            faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
        except (OSError, ValueError, AttributeError, RuntimeError):
            pass


def install_heartbeat_diagnostics():
    """동일 진단 핸들러의 중복 등록을 방지한다."""
    logger = logging.getLogger('discord.gateway')
    if not any(isinstance(handler, HeartbeatDiagnostics) for handler in logger.handlers):
        logger.addHandler(HeartbeatDiagnostics())
