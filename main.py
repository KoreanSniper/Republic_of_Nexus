# main.py
import asyncio
import logging
import os
import re
import signal
import sys
import threading
from pathlib import Path
import dotenv
# 운영·주식 전용 실행기가 같은 토큰으로 동시에 접속하지 않게 한다.
if __name__ == '__main__':
    os.chdir(Path(__file__).resolve().parent)
    import atexit
    from util.bot_instance_lock import NexusInstanceLock
    _gateway_lock = NexusInstanceLock()
    _gateway_lock.__enter__()
    atexit.register(_gateway_lock.__exit__,None,None,None)

from util.public_config import load_public_config
from util.config_discovery import auto_configure
from util.db_setup import *
from util.db_utils import *
from util.rule import *
from util.local_news import configure_department_roles
from util.audit_logs import AuditCommandTree
from util.persistent_messages import find_existing_message
from util.runtime_threads import prepare_executor, install_heartbeat_diagnostics

import discord
from discord.ext import commands

dotenv.load_dotenv(Path(__file__).resolve().parent / ".env")
PUBLIC_CONFIG = load_public_config()
RULES_CHANNEL_ID = int(PUBLIC_CONFIG.get("RULES_CHANNEL_ID") or 0)
TOKEN = os.getenv("NEXUS_BOT_TOKEN", "").strip()
GUILD_ID = PUBLIC_CONFIG.get("NEXUS_GUILD_ID", "")




class NexusBot(commands.Bot):
    def __init__(self, guild_id: int):
        """단일 서버와 채팅 본문 인텐트를 사용하도록 봇을 초기화한다."""
        from util.presence_ticker import PresenceTicker,settings as presence_settings
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.presences = presence_settings().get('member_presence_intent',False)
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, tree_cls=AuditCommandTree)
        self.target_guild = discord.Object(id=guild_id)
        self.public_config = PUBLIC_CONFIG.copy()
        self._startup_lock = asyncio.Lock()
        self._startup_done = False
        self.presence_ticker = PresenceTicker(self,'Nexus')
        from util.system_runtime import install_interaction_guard
        install_interaction_guard(self)
        self.apply_public_settings()

    def apply_public_settings(self):
        """확정된 공개 설정을 Cog가 읽는 실행 속성과 지역 DB 연결에 반영한다."""
        prison_role = (self.public_config.get("PRISON_ROLE_ID") or self.public_config.get("PRISON_ROLE", "")).strip()
        self.prison_role_id = int(prison_role) if prison_role.isascii() and prison_role.isdecimal() and 0 < int(prison_role) < 2**63 else None
        self.rules_channel_id = int(self.public_config.get("RULES_CHANNEL_ID") or 0)
        for setting, attribute in (("CITIZEN_SHIP_CHANNEL_ID", "citizenship_channel_id"), ("CITIZEN_ROLE_ID", "citizen_role_id"), ("TRAVEL_ROLE_ID", "travel_role_id")):
            value = self.public_config.get(setting, "").strip()
            setattr(self, attribute, int(value) if value.isascii() and value.isdecimal() and 0 < int(value) < 2**63 else None)
        self.terminal_channel_ids = {}
        for key, value in self.public_config.items():
            match = re.fullmatch(r"TERMINAL_CHANNEL_([1-9][0-9]*)_ID", key)
            if match and value.strip():
                if not value.strip().isascii() or not value.strip().isdecimal() or not 0 < int(value) < 2**63:
                    raise ValueError(f"{key}에는 채널 ID 숫자를 입력하세요.")
                self.terminal_channel_ids[int(match[1])] = int(value)
        if len(set(self.terminal_channel_ids.values())) != len(self.terminal_channel_ids):
            raise ValueError("하나의 터미널 채널을 여러 지역에 연결할 수 없습니다.")
        region_ids = {row["id"] for row in db.execute("SELECT id FROM departments").fetchall()}
        self.department_role_ids = configure_department_roles(db, {
            department_id: self.public_config.get(f"DEPARTMENT_ROLE_{department_id}_ID", "")
            for department_id in region_ids
        })
        punishment_channel = self.public_config.get("PUNISHMENT_CHANNEL_ID", "").strip()
        self.punishment_channel_id = (
            int(punishment_channel)
            if punishment_channel.isascii() and punishment_channel.isdecimal()
            and 0 < int(punishment_channel) < 2**63 else None
        )
        for setting, attribute in (
            ("MESSAGE_LOG_CHANNEL_ID", "message_log_channel_id"),
            ("COMMAND_LOG_CHANNEL_ID", "command_log_channel_id"),
        ):
            value = self.public_config.get(setting, "").strip()
            channel_id = int(value) if value.isascii() and value.isdecimal() and 0 < int(value) < 2**63 else None
            setattr(self, attribute, channel_id)
        self.local_news_channel_ids = {}
        for department_id in range(1, 11):
            channel_id = self.public_config.get(f"LOCAL_NEWS_CHANNEL_{department_id}_ID", "").strip()
            self.local_news_channel_ids[department_id] = (
                int(channel_id) if channel_id.isascii() and channel_id.isdecimal()
                and 0 < int(channel_id) < 2**63 else None
            )

    async def start(self, token, *, reconnect=True):
        """최초 로그인 주소 조회 전에 미리 준비한 작업 실행기를 연결한다."""
        if getattr(self, 'io_executor', None) is not None:
            asyncio.get_running_loop().set_default_executor(self.io_executor)
        await super().start(token, reconnect=reconnect)

    async def setup_hook(self):
        """로그인 전에는 서버 캐시가 없으므로 첫 READY까지 기능 시작을 기다린다."""
        return

    async def initialize_services(self):
        """첫 READY에서 빈 ID 탐색과 검증을 끝낸 후 기능과 명령어를 한 번만 시작한다."""
        async with self._startup_lock:
            if self._startup_done:
                return True
            guild = self.get_guild(self.target_guild.id)
            if guild is None:
                logging.getLogger(__name__).error("지정 서버를 찾을 수 없어 자동 설정과 기능 시작을 보류합니다.")
                return False
            logging.getLogger(__name__).info('서버 채널·역할 설정 확인 및 자동 생성을 시작합니다.')
            try:
                self.public_config = await auto_configure(guild)
            except Exception as error:
                logging.getLogger(__name__).warning("자동 설정 실패, 기존 공개 설정으로 시작합니다: %s", str(error) if isinstance(error, ValueError) else type(error).__name__)
            self.apply_public_settings()
            await self.load_services()
            self._startup_done = True
            for callback in list(self.extra_events.get('on_ready', [])):
                try:
                    await callback()
                except Exception:
                    logging.getLogger(__name__).exception("기능 시작 알림 실패")
            return True

    async def load_services(self):
        """자동 설정 이후 기능을 연결하고 공식 명령어를 지정 서버에 동기화한다."""
        if "cogs.config_review" not in self.extensions:
            await self.load_extension("cogs.config_review")
        if not getattr(self, "rules_view", None):
            self.rules_view = RulesView(cursor)
            self.add_view(self.rules_view)
        if "cogs.legal_library" not in self.extensions:
            await self.load_extension("cogs.legal_library")
        if "cogs.basic" not in self.extensions:
            await self.load_extension("cogs.basic")
        if "cogs.moderation" not in self.extensions:
            await self.load_extension("cogs.moderation")
        if "cogs.punishments" not in self.extensions:
            await self.load_extension("cogs.punishments")
        if "cogs.local_news" not in self.extensions:
            await self.load_extension("cogs.local_news")
        if "cogs.audit_logs" not in self.extensions:
            await self.load_extension("cogs.audit_logs")
        if "cogs.economy" not in self.extensions:
            await self.load_extension("cogs.economy")
        if "cogs.attendance" not in self.extensions:
            await self.load_extension("cogs.attendance")
        if "cogs.fines" not in self.extensions:
            await self.load_extension("cogs.fines")
        if "cogs.prison" not in self.extensions:
            await self.load_extension("cogs.prison")
        if "cogs.executions" not in self.extensions:
            await self.load_extension("cogs.executions")
        if "cogs.legal_adjudication" not in self.extensions:
            await self.load_extension("cogs.legal_adjudication")
        if "cogs.command_channels" not in self.extensions:
            await self.load_extension("cogs.command_channels")
        if "cogs.civic_services" not in self.extensions:
            await self.load_extension("cogs.civic_services")
        if "cogs.transport" not in self.extensions:
            await self.load_extension("cogs.transport")
        if "cogs.citizens" not in self.extensions:
            await self.load_extension("cogs.citizens")
        if "cogs.regions" not in self.extensions:
            await self.load_extension("cogs.regions")
        if "cogs.archived_goods" not in self.extensions:
            await self.load_extension("cogs.archived_goods")
        if "cogs.stock_market" not in self.extensions:
            await self.load_extension("cogs.stock_market")
        if "cogs.state_shops" not in self.extensions:
            await self.load_extension("cogs.state_shops")
        if "cogs.population_stats" not in self.extensions:
            await self.load_extension("cogs.population_stats")
        if "cogs.server_information" not in self.extensions:
            await self.load_extension("cogs.server_information")
        if "cogs.member_notices" not in self.extensions:
            await self.load_extension("cogs.member_notices")
        if "cogs.tickets" not in self.extensions:
            await self.load_extension("cogs.tickets")
        if "cogs.nation" not in self.extensions:
            await self.load_extension("cogs.nation")
        if "cogs.national_calendar" not in self.extensions:
            await self.load_extension("cogs.national_calendar")
        if "cogs.work" not in self.extensions:
            await self.load_extension("cogs.work")
        if "cogs.political_games" not in self.extensions:
            await self.load_extension("cogs.political_games")
        if "cogs.advertising" not in self.extensions:
            await self.load_extension("cogs.advertising")
        if "cogs.profiles" not in self.extensions:
            await self.load_extension("cogs.profiles")
        if "cogs.quotes" not in self.extensions:
            await self.load_extension("cogs.quotes")
        if "cogs.content" not in self.extensions:
            await self.load_extension("cogs.content")
        if "cogs.message_builder" not in self.extensions:
            await self.load_extension("cogs.message_builder")
        if "cogs.events" not in self.extensions:
            await self.load_extension("cogs.events")
        if "cogs.random_boxes" not in self.extensions:
            await self.load_extension("cogs.random_boxes")
        if "cogs.system" not in self.extensions:
            await self.load_extension("cogs.system")
        if "cogs.tutorial" not in self.extensions:
            await self.load_extension("cogs.tutorial")
        if "cogs.official_commands" in self.extensions:
            await self.unload_extension("cogs.official_commands")
        self.tree.clear_commands(guild=None)
        self.tree.clear_commands(guild=self.target_guild)
        await self.tree.sync()
        await self.load_extension("cogs.official_commands")
        from util.command_guide import apply_command_guide
        apply_command_guide(self.tree,self.target_guild)
        await self.tree.sync(guild=self.target_guild)

    async def on_error(self,event,*args,**kwargs):
        """서버 이벤트의 미처리 오류를 공통 추적 번호와 운영 로그로 남긴다."""
        from util.system_runtime import record_error
        error=sys.exc_info()[1] or RuntimeError('이벤트 처리 오류')
        if self.get_cog('System'):record_error(db,'event.'+event,error)
        else:logging.getLogger(__name__).exception('이벤트 처리 오류: %s',event)

    async def on_ready(self):
        """접속 상태를 기록하고 기존 규칙 메시지를 초기화한다."""
        if not await self.initialize_services():
            return
        self.presence_ticker.start()
        print(f"[Nexus] {self.user}({self.user.id}) 로그인 성공", flush=True)
        print(f"[Nexus] ==============================", flush=True)
        print(f"[Nexus] 봇 이름: {self.user.name}", flush=True)
        print(f"[Nexus] 봇 ID: {self.user.id}", flush=True)
        print(f"[Nexus] 서버 수: {len(self.guilds)}개", flush=True)
        print(f"[Nexus] 전체 멤버 수: {sum(g.member_count or 0 for g in self.guilds)}명", flush=True)
        print(f"[Nexus] 전체 채널 수: {sum(len(g.channels) for g in self.guilds)}개", flush=True)
        print(f"[Nexus] 전체 역할 수: {sum(len(g.roles) for g in self.guilds)}개", flush=True)
        print(f"[Nexus] API 지연 시간: {self.latency * 1000:.2f}ms", flush=True)
        print(f"[Nexus] ==============================", flush=True)

        for guild in self.guilds:
            print(f"[Nexus] 연결된 서버: {guild.name} ({guild.id})", flush=True)
            print(f"[Nexus] ├─ 멤버: {guild.member_count}명", flush=True)
            print(f"[Nexus] ├─ 채널: {len(guild.channels)}개", flush=True)
            print(f"[Nexus] └─ 역할: {len(guild.roles)}개", flush=True)

        print(f"[Nexus] ==============================", flush=True)
        print(f"[Nexus] 봇 준비 완료 (READY)", flush=True)
        await self.setup_rules()

    async def on_disconnect(self):
        """연결 단절을 공통 전광판에 반영한다."""
        await self.presence_ticker.disconnected()

    async def on_resumed(self):
        """세션 복구 때 기존 회전 기준으로 상태 전송을 재개한다."""
        self.presence_ticker.start()

    async def close(self):
        """공유 전광판 작업을 먼저 정리하고 봇 연결을 종료한다."""
        await self.presence_ticker.close()
        await super().close()

    async def setup_rules(self):
        """재연결 이벤트가 겹쳐도 한 번씩 기존 규칙 메시지를 연결한다."""
        if not hasattr(self, '_rules_publish_lock'):
            self._rules_publish_lock = asyncio.Lock()
        async with self._rules_publish_lock:
            await self._setup_rules_message()

    async def _setup_rules_message(self):
        """
        지정된 규칙 채널에 규칙 임베드를 전송한다.
        기존 규칙 메시지가 존재하면 새로 전송하지 않고 수정한다.
        메시지 ID는 settings 테이블에 저장한다.
        """
        if not self.rules_channel_id:
            logging.getLogger(__name__).warning("RULES_CHANNEL_ID가 비어 있어 규칙 패널 게시를 보류합니다.")
            return
        channel = self.get_channel(self.rules_channel_id)

        if channel is None:
            channel = await self.fetch_channel(self.rules_channel_id)

        result = create_rules_embed(cursor)

        if result is None:
            print("[Nexus] 등록된 규칙이 없습니다.")
            return

        embed, leader = result

        setting = select_one(cursor, "settings", {
            "key": "rules_message_id"
        })

        # ID 연결이 사라져도 기존 페이지 버튼이나 헌법 제목으로 복구한다.
        message = None
        try:
            if setting:
                try:
                    message = await channel.fetch_message(int(setting["value"]))
                except (discord.NotFound, ValueError, TypeError):
                    pass
            if message is None:
                message = await find_existing_message(channel, self.user.id,
                    custom_prefixes=('nexus:rules:',),
                    titles=('📖 Nexus 헌법 · 전문', '📖  Nexus 제1공화국 헌법 · 전문',
                            '📖 Nexus 제1공화국 헌법 · 전문'))
            if message is not None:
                if message.author.id != self.user.id:
                    raise ValueError('저장된 규칙 메시지가 현재 봇의 메시지가 아닙니다.')
                await message.edit(embed=embed, attachments=[leader], view=self.rules_view)
                print("[Nexus] 규칙 메시지 갱신 완료")
            else:
                message = await channel.send(embed=embed, file=leader, view=self.rules_view)
                print("[Nexus] 기존 규칙 메시지가 없어 최초 게시 완료")
        finally:
            leader.close()

        if setting:
            update_data(
                cursor,
                "settings",
                {"value": str(message.id)},
                {"key": "rules_message_id"}
            )
        else:
            insert_data(cursor, "settings", {
                "key": "rules_message_id",
                "value": str(message.id)
            })

        commit(db)

        await self.get_cog('LegalLibrary').publish(channel, message)


def handle_console_stop(signum, frame):
    """변경 감지 실행기의 Windows 종료 요청을 정상적인 봇 종료로 변환한다."""
    raise KeyboardInterrupt


def read_launcher_control(stop_event):
    """GUI 실행기의 종료 요청이나 제어 파이프 종료를 별도 스레드에서 기다린다."""
    try:
        for line in sys.stdin:
            if line.strip() == "NEXUS_STOP":
                break
    finally:
        stop_event.set()


async def wait_launcher_stop(stop_event):
    """봇 이벤트 루프를 막지 않고 실행기 종료 신호를 기다린다."""
    while not stop_event.is_set():
        await asyncio.sleep(0.2)


async def run_from_launcher(bot, stop_event):
    """접속 중이거나 실행 중인 봇을 GUI 요청에 따라 정상 종료한다."""
    async with bot:
        connection = asyncio.create_task(bot.start(TOKEN))
        stopping = asyncio.create_task(wait_launcher_stop(stop_event))
        try:
            done, _ = await asyncio.wait((connection, stopping), return_when=asyncio.FIRST_COMPLETED)
            if connection in done:
                await connection
            else:
                connection.cancel()
                await asyncio.gather(connection, return_exceptions=True)
                await bot.close()
        finally:
            for task in (connection, stopping):
                if not task.done():
                    task.cancel()
            await asyncio.gather(connection, stopping, return_exceptions=True)


def main():
    """설정된 토큰과 서버 ID로 봇을 실행하고 종료 및 인증 오류를 안내한다."""
    try:
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, handle_console_stop)
        # 음성 기능은 사용하지 않으므로 선택적 음성 라이브러리 경고는 생략합니다.
        logging.getLogger("discord.client").setLevel(logging.ERROR)
        install_heartbeat_diagnostics()
        bot = NexusBot(int(GUILD_ID))
        print("[Nexus] 접속 전 작업 스레드를 준비합니다.", flush=True)
        io_executor = prepare_executor()
        bot.io_executor = io_executor
        try:
            if "--launcher-control" in sys.argv:
                stop_event = threading.Event()
                threading.Thread(target=read_launcher_control, args=(stop_event,), daemon=True).start()
                discord.utils.setup_logging()
                print("[Nexus] GUI 실행기에서 연결 중입니다.", flush=True)
                asyncio.run(run_from_launcher(bot, stop_event))
            else:
                print("[Nexus] 연결 중입니다. 종료하려면 Ctrl+C를 누르세요.", flush=True)
                bot.run(TOKEN)
        finally:
            io_executor.shutdown(wait=False, cancel_futures=True)
    except discord.LoginFailure:
        print("[Nexus] 봇 토큰이 올바르지 않습니다. 다시 실행해 주세요.")
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\n[Nexus] 종료했습니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
