"""환경 설정을 실행 시에만 읽는 ORBIT 독립 프로세스 진입점이다."""

import asyncio
import logging
import os
import re
import shutil
import sys
import threading
from pathlib import Path

from orbit.bot import OrbitBot
from orbit.media import Media
from orbit.radio import Radio
from orbit.store import Store
from util.public_config import load_public_config

ROOT = Path(__file__).resolve().parent
PATH_SETTINGS = {
    "database": ("ORBIT_DATABASE_PATH", "data/orbit/orbit.db"),
    "media_folder": ("ORBIT_MEDIA_FOLDER", "data/orbit/media"),
    "radio_folder": ("ORBIT_RADIO_FOLDER", "asset/orbit/radio"),
    "nexus_database": ("ORBIT_NEXUS_DATABASE_PATH", "data/nexus.db"),
    "anthem_path": ("ORBIT_ANTHEM_PATH", "asset/orbit/anthem.mp3"),
    "ffmpeg": ("ORBIT_FFMPEG_PATH", "ffmpeg"),
    "ffprobe": ("ORBIT_FFPROBE_PATH", "ffprobe"),
}


def runtime_paths(settings, root=ROOT):
    """루트 공개 설정의 모든 음성 경로를 해석하고 실행 파일의 PATH 검색을 보존한다."""
    config = {}
    for name, (key, default) in PATH_SETTINGS.items():
        raw = settings.get(key, default)
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"config.json의 {key}에 파일·폴더 경로를 입력하세요.")
        raw = raw.strip()
        path = Path(raw).expanduser()
        if name in ("ffmpeg", "ffprobe") and not any(marker in raw for marker in ("/", "\\", ":")):
            config[name] = raw
        else:
            config[name] = str(path if path.is_absolute() else (root/path).resolve())
    return config


def runtime_config(environment, root=ROOT):
    """전달된 공개 JSON 설정으로 서버 ID·생성 채널·모든 음성 경로를 구성한다."""
    config = runtime_paths(environment, root)
    raw_guild = environment.get("ORBIT_GUILD_ID") or environment.get("NEXUS_GUILD_ID","")
    if not raw_guild.strip().isdecimal() or not 0<int(raw_guild)<2**63:
        raise ValueError("ORBIT_GUILD_ID 또는 NEXUS_GUILD_ID에 서버 ID를 설정하세요.")
    config["guild_id"] = int(raw_guild)
    raw_room = environment.get("ORBIT_TEMP_VOICE_CHANNEL_ID","").strip()
    if raw_room and (not raw_room.isdecimal() or not 0<int(raw_room)<2**63):
        raise ValueError("ORBIT_TEMP_VOICE_CHANNEL_ID에는 음성채널 ID 숫자를 입력하세요.")
    config["temp_channel_id"] = int(raw_room) if raw_room else None
    config["temp_channel_ids"] = {}
    for key, raw in environment.items():
        match = re.fullmatch(r"ORBIT_TEMP_VOICE_CHANNEL_([1-9][0-9]*)_ID",key)
        if not match or not raw.strip():
            continue
        value = raw.strip()
        if not value.isascii() or not value.isdecimal() or not 0<int(value)<2**63:
            raise ValueError(f"{key}에는 음성채널 ID 숫자를 입력하세요.")
        config["temp_channel_ids"][int(match[1])] = int(value)
    if len(set(config["temp_channel_ids"].values()))!=len(config["temp_channel_ids"]):
        raise ValueError("지역별 생성용 음성채널 ID는 서로 달라야 합니다.")
    return config


async def run_bot(token, config):
    """ORBIT만 실행하며 런처의 종료 요청을 독립적으로 처리한다."""
    Path(config["database"]).parent.mkdir(parents=True,exist_ok=True)
    store = Store(config["database"])
    media = Media(config["media_folder"],config["ffmpeg"],config["ffprobe"])
    radio = Radio(store,media,config["radio_folder"],config["nexus_database"])
    bot = OrbitBot(config,store,media,radio)
    loop = asyncio.get_running_loop()
    def request_close():
        """런처 종료 신호를 이벤트 루프의 정상 종료 작업으로 전환한다."""
        asyncio.create_task(bot.close())
    def control():
        """콘솔 없는 런처가 보낸 정상 종료 요청만 처리한다."""
        while not bot.is_closed():
            line = sys.stdin.readline()
            if not line or line.strip()=="NEXUS_STOP":
                try:
                    loop.call_soon_threadsafe(request_close)
                except RuntimeError:
                    pass
                return
    if "--launcher-control" in sys.argv:
        threading.Thread(target=control,daemon=True).start()
    try:
        async with bot:
            await bot.start(token)
    finally:
        await bot.close()


def main():
    """토큰을 출력하지 않고 필수 음성 의존성을 확인한 후 ORBIT을 시작한다."""
    import dotenv
    dotenv.load_dotenv(ROOT/".env")
    token = os.getenv("ORBIT_BOT_TOKEN","").strip()
    if not token:
        raise ValueError("ORBIT_BOT_TOKEN을 설정하세요.")
    config = runtime_config(load_public_config())
    for name in ("ffmpeg", "ffprobe"):
        if not shutil.which(config[name]):
            raise ValueError(f"실행 파일을 찾을 수 없습니다. config.json의 {PATH_SETTINGS[name][0]}를 확인하세요.")
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("edge_tts").setLevel(logging.WARNING)
    asyncio.run(run_bot(token,config))


if __name__=="__main__":
    from util.bot_instance_lock import NexusInstanceLock
    with NexusInstanceLock(ROOT/'data/runtime/orbit.gateway.lock'):
        main()
