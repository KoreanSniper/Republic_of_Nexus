"""시민 활동 로그와 분리한 개발용 회전 파일 로그를 준비한다."""

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from util.audit_logs import redact_content
from util.log_store import settings


class SafeFormatter(logging.Formatter):
    """예외 스택까지 완성한 뒤 인증 문자열을 가린다."""

    def format(self,record):
        """토큰·비밀번호가 파일에 그대로 남지 않게 출력 직전에 가린다."""
        return redact_content(super().format(record))


def install_dev_logging(name):
    """프로세스별 로그 파일을 회전시키고 중복 핸들러 등록을 막는다."""
    root=logging.getLogger()
    if any(getattr(handler,'nexus_development',None)==name for handler in root.handlers):return
    config=settings()
    size=config.get('development_file_max_bytes',5242880)
    backups=config.get('development_file_backups',5)
    if type(size) is not int or size<1024 or type(backups) is not int or not 1<=backups<=100:
        raise ValueError('개발 로그 회전 설정을 확인하세요.')
    directory=Path(__file__).resolve().parents[1]/'data/development-logs'
    directory.mkdir(parents=True,exist_ok=True)
    handler=RotatingFileHandler(directory/f'{name}.log',maxBytes=size,backupCount=backups,encoding='utf-8')
    handler.nexus_development=name
    handler.setFormatter(SafeFormatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    root.addHandler(handler)
