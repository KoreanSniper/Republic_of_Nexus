"""같은 Nexus 토큰을 사용하는 운영·주식 테스트 프로세스의 동시 접속을 막는다."""

import os
from pathlib import Path


class OperationBusyError(RuntimeError,ValueError):
    """안내 가능한 작업 잠금 충돌을 내부 실행 오류와 구분한다."""


class NexusInstanceLock:
    """프로세스 종료 시 운영체제가 해제하는 파일 잠금을 사용한다."""

    def __init__(self, path=None, message=None):
        """토큰을 식별자나 파일명으로 사용하지 않고 프로젝트 공통 경로를 고정한다."""
        self.path = Path(path) if path else Path(__file__).resolve().parents[1] / 'data/runtime/nexus.gateway.lock'
        self.handle = None
        self.message=message or 'Nexus 운영 봇 또는 주식 테스트 봇이 실행 중입니다. 먼저 해당 봇을 종료하세요.'

    def __enter__(self):
        """이미 운영 또는 테스트 봇이 실행 중이면 접속 전에 명확히 중단한다."""
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.handle = self.path.open('a+b')
        self.handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.handle.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            if os.fstat(self.handle.fileno()).st_size == 0:
                self.handle.write(b'0')
                self.handle.flush()
        except OSError:
            self.handle.close()
            self.handle = None
            raise OperationBusyError(self.message) from None
        return self

    def __exit__(self, kind, value, traceback):
        """잠금을 해제하되 다른 프로세스가 사용할 파일 자체는 삭제하지 않는다."""
        if self.handle:
            try:
                self.handle.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(self.handle.fileno(),msvcrt.LK_UNLCK,1)
                else:
                    import fcntl
                    fcntl.flock(self.handle.fileno(),fcntl.LOCK_UN)
            finally:
                self.handle.close()
                self.handle = None
