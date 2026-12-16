"""Nexus·ORBIT과 별도 토큰·프로세스로 디코이 봇을 실행한다."""

import asyncio
import json
import logging
import os
from pathlib import Path
import sys
import threading

from decoy.bot import DecoyBot
from decoy.store import DecoyStore
from util.public_config import load_public_config

ROOT = Path(__file__).resolve().parent


def snowflake(value):
    """공개 설정의 Discord ID를 양의 정수로 엄격히 확인한다."""
    text = str(value).strip()
    if not text.isascii() or not text.isdecimal() or not 0 < int(text) < 2**63:
        raise ValueError('디코이 설정의 서버·채널·사용자·역할 ID에는 올바른 숫자를 입력하세요.')
    return int(text)


def runtime_config(public, settings, root=ROOT):
    """비밀 파일에 접근하지 않고 전달된 공개 설정만 해석한다."""
    config = dict(settings)
    if type(config.get('enabled')) is not bool:
        raise ValueError('config/decoy.json의 enabled에는 true 또는 false를 입력하세요.')
    config['guild_id'] = snowflake(public.get('NEXUS_GUILD_ID', ''))
    for name, values in (
        ('channel_ids', public.get('DECOY_CHANNEL_IDS', [])),
        ('exempt_user_ids', settings.get('exempt_user_ids', [])),
        ('exempt_bot_ids', settings.get('exempt_bot_ids', [])),
        ('admin_role_ids', public.get('TICKET_ADMIN_ROLE_IDS', [])),
    ):
        if not isinstance(values, list):
            raise ValueError(f'디코이 {name} 설정은 ID 목록이어야 합니다.')
        config[name] = set(snowflake(value) for value in values)
    if not config['channel_ids']:
        raise ValueError('config/channels.json의 DECOY_CHANNEL_IDS에 대상 채널을 등록하세요.')
    inquiry = public.get('ADVERTISING_INQUIRY_CHANNEL_ID')
    if inquiry:
        config['inquiry_channel_id'] = snowflake(inquiry)
    for name in ('audit_retry_seconds', 'ban_retry_seconds'):
        if type(config.get(name)) is not int or not 1 <= config[name] <= 3600:
            raise ValueError(f'디코이 {name}에는 1~3600초 정수를 입력하세요.')
    for name, value in (
        ('database', settings.get('database_path', 'data/decoy/decoy.db')),
        ('nexus_database', public.get('ORBIT_NEXUS_DATABASE_PATH', 'data/nexus.db')),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'디코이 {name}의 DB 경로를 설정하세요.')
        path = Path(value)
        config[name] = str((path if path.is_absolute() else root/path).resolve())
    if config['database'] == config['nexus_database']:
        raise ValueError('디코이 원장은 Nexus 운영 DB와 다른 파일이어야 합니다.')
    return config


async def run_bot(token, config):
    """독립 DB로 접속하고 콘솔 실행기의 정상 종료 요청을 처리한다."""
    Path(config['database']).parent.mkdir(parents=True, exist_ok=True)
    store = DecoyStore(config['database'])
    bot = DecoyBot(config, store)
    loop = asyncio.get_running_loop()

    def request_close():
        """콘솔 제어 신호를 비동기 종료 작업으로 전달한다."""
        asyncio.create_task(bot.close())

    def control():
        """실행기 파이프 종료 또는 정상 종료 신호를 기다린다."""
        while not bot.is_closed():
            line = sys.stdin.readline()
            if not line or line.strip() == 'NEXUS_STOP':
                try:
                    loop.call_soon_threadsafe(request_close)
                except RuntimeError:
                    pass
                return

    if '--launcher-control' in sys.argv:
        threading.Thread(target=control, daemon=True).start()
    try:
        async with bot:
            await bot.start(token)
    finally:
        await bot.close()
        store.close()


def main():
    """실행할 때만 토큰을 읽고 미설정 상태에서는 다른 봇에 영향 없이 건너뛴다."""
    import dotenv
    from util.dev_logging import install_dev_logging
    dotenv.load_dotenv(ROOT/'.env')
    settings = json.loads((ROOT/'config/decoy.json').read_text(encoding='utf-8-sig'))
    if settings.get('enabled') is False:
        print('DECOY 비활성화 설정으로 실행을 건너뜁니다.', flush=True)
        return
    token = os.getenv('DECOY_BOT_TOKEN', '').strip()
    if not token:
        print('DECOY_BOT_TOKEN 미설정으로 실행을 건너뜁니다.', flush=True)
        return
    if token in {os.getenv('NEXUS_BOT_TOKEN', '').strip(), os.getenv('ORBIT_BOT_TOKEN', '').strip()}:
        raise ValueError('DECOY에는 Nexus·ORBIT과 다른 봇의 토큰을 설정하세요.')
    config = runtime_config(load_public_config(), settings)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    install_dev_logging('decoy')
    asyncio.run(run_bot(token, config))


if __name__ == '__main__':
    from util.bot_instance_lock import NexusInstanceLock
    with NexusInstanceLock(ROOT/'data/runtime/decoy.gateway.lock', message='DECOY가 이미 실행 중입니다.'):
        main()
