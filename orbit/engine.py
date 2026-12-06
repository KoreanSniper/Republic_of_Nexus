"""음성 연결 및 각 재생 레인의 비동기 수명 주기를 관리한다."""

import asyncio
import logging
import time
from pathlib import Path

import discord

from orbit.audio import DiagnosticPCM, Mixer, StartedPCM
from orbit.voice import OrbitVoiceClient

LOGGER = logging.getLogger(__name__)


class Session:
    """한 서버의 단일 연결과 독립 서비스 재생 상태를 보관한다."""

    def __init__(self, voice):
        """연결에 하나의 믹서를 연결한다."""
        self.voice,self.mixer = voice,Mixer()
        self.music_base = 0
        self.music_id = None
        self.radio = False
        self.radio_key = None
        self.radio_until = 0
        self.tts_lock = asyncio.Lock()
        self.generation = 0
        voice.play(self.mixer,after=self.player_finished)

    def player_finished(self, error):
        """전송·인코딩 오류로 출력 스레드가 멈추면 원인을 기록한다."""
        if error:
            LOGGER.error("음성 출력 스레드 중단: %s: %s",type(error).__name__,str(error))


class Engine:
    """다른 채널의 기존 연결을 옮기거나 종료하지 않는 재생 관리자다."""

    def __init__(self, bot, store, media, radio):
        """서버별 잠금·세션과 미디어 공급자를 연결한다."""
        self.bot,self.store,self.media,self.radio = bot,store,media,radio
        self.sessions,self.locks = {},{}
        self.registration_tasks = set()

    def lock(self, guild_id):
        """같은 서버의 연결과 대기열 변경을 직렬화한다."""
        return self.locks.setdefault(guild_id,asyncio.Lock())

    async def connect(self, channel, member=None):
        """접속·발언 권한을 검사하고 같은 서버의 다른 채널 연결은 그대로 유지한다."""
        if member and member.voice and member.voice.channel!=channel:
            raise ValueError("참여 중인 음성채널에서 이용하세요.")
        permissions = channel.permissions_for(channel.guild.me)
        if not permissions.connect or not permissions.speak or not permissions.view_channel:
            raise ValueError("ORBIT에 채널 보기·연결·말하기 권한이 필요합니다.")
        async with self.lock(channel.guild.id):
            current = self.sessions.get(channel.guild.id)
            if current and current.voice.is_connected():
                if current.voice.channel.id!=channel.id:
                    raise ValueError("ORBIT이 다른 음성채널에서 서비스를 제공 중입니다. 기존 연결을 유지합니다.")
                if current.mixer.closed:
                    self.checkpoint(channel.guild.id,current)
                    self.store.update_state(channel.guild.id,status="paused")
                    current = Session(current.voice)
                    current.mixer.set_volume("music",self.store.state(channel.guild.id)["volume"])
                    self.sessions[channel.guild.id] = current
                    LOGGER.info("종료된 음성 출력기를 새 믹서로 복구했습니다.")
                return current
            if current:
                current.mixer.cleanup()
            voice = channel.guild.voice_client
            if voice and voice.is_connected():
                if voice.channel.id!=channel.id:
                    raise ValueError("ORBIT이 이미 다른 음성채널에 연결되어 있습니다.")
            else:
                voice = await channel.connect(cls=OrbitVoiceClient,reconnect=True,timeout=30)
            if isinstance(voice,OrbitVoiceClient):
                try:
                    await voice.wait_security_ready()
                except TimeoutError as error:
                    await voice.disconnect(force=True)
                    raise ValueError("DAVE 음성 암호화 키 교환이 완료되지 않았습니다. 다시 초대하세요.") from error
            session = Session(voice)
            session.mixer.set_volume("music",self.store.state(channel.guild.id)["volume"])
            self.sessions[channel.guild.id] = session
            return session

    def require_same(self, member):
        """사용자와 ORBIT이 같은 음성채널에 있을 때만 현재 세션을 반환한다."""
        session = self.sessions.get(member.guild.id)
        if not member.voice or not member.voice.channel or not session or not session.voice.is_connected() or session.voice.channel.id!=member.voice.channel.id:
            raise ValueError("ORBIT과 같은 음성채널에 참여하세요.")
        return session

    async def set_music_volume(self, guild_id, percent):
        """서버별 음악 음량을 저장하고 현재 믹서에 즉시 반영한다."""
        async with self.lock(guild_id):
            self.store.update_state(guild_id,volume=percent)
            session = self.sessions.get(guild_id)
            if session:
                session.mixer.set_volume("music",percent)

    def source(self, track, offset=0):
        """검증된 로컬 파일만 FFmpeg로 20ms PCM 소스로 디코딩한다."""
        if not Path(track["path"]).is_file():
            raise ValueError("오디오 파일을 찾을 수 없습니다. 파일 설정을 확인하세요.")
        return DiagnosticPCM(str(Path(track["path"]).resolve()),self.media.ffmpeg,offset)

    async def music(self, guild_id, action):
        """음악 레인만 재생·일시정지·정지하며 다른 음성은 건드리지 않는다."""
        async with self.lock(guild_id):
            session = self.sessions[guild_id]
            state = self.store.state(guild_id)
            if action=="pause":
                if not session.mixer.active("music"):
                    raise ValueError("현재 재생 중인 음악이 없습니다.")
                session.mixer.pause("music",True)
                self.store.update_state(guild_id,status="paused")
                return
            if action=="stop":
                LOGGER.info("음악 정지 요청 · 서버 %s · 대기열 유지",guild_id)
                session.generation += 1
                session.mixer.clear("music")
                session.music_id = None
                self.store.update_state(guild_id,status="stopped",offset=0,current_id=None)
                return
            if session.mixer.active("music"):
                session.mixer.pause("music",False)
                self.store.update_state(guild_id,status="playing")
                return
            queue = self.store.queue(guild_id)
            if not queue:
                raise ValueError("음악 대기열이 비어 있습니다.")
            track = next((row for row in queue if row["id"]==state["current_id"]),queue[0])
            offset = min(state["offset"],max(0,track["duration"]-0.02)) if track["id"]==state["current_id"] else 0
            source = self.source(track,offset)
            session.mixer.clear("music")
            session.music_base,session.music_id = offset,track["id"]
            session.generation += 1
            generation = session.generation
            loop = asyncio.get_running_loop()
            def done():
                """음성 스레드의 곡 종료를 원래 이벤트 루프에서 처리한다."""
                loop.call_soon_threadsafe(self.schedule_finished,guild_id,track["id"],generation)
            def failed(error):
                """실패한 곡을 정상 완료로 삭제하지 않고 이벤트 루프에서 보존한다."""
                loop.call_soon_threadsafe(self.schedule_failed,guild_id,track["id"],generation,error)
            def started():
                """음성 스레드에서 파일 복사나 DB 작업 없이 자동 등록만 예약한다."""
                loop.call_soon_threadsafe(self.schedule_radio_registration, guild_id, dict(track))
            session.mixer.put("music",StartedPCM(source, started),done,failed)
            self.store.update_state(guild_id,status="playing",current_id=track["id"],offset=offset)
            voice_state = getattr(session.voice.channel.guild.me,"voice",None)
            LOGGER.info("음악 소스 시작 · 곡 %s · 위치 %.2f초 · 연결 %s · 서버 음소거 %s · 발언 억제 %s",
                        track["id"],offset,session.voice.is_connected(),bool(getattr(voice_state,"mute",False)),bool(getattr(voice_state,"suppress",False)))

    def schedule_radio_registration(self, guild_id, track):
        """실제 재생한 곡을 공용 라디오에 등록하는 비동기 작업을 예약한다."""
        if getattr(self.bot, "shutting_down", False):
            return
        task = asyncio.create_task(self.register_radio_track(guild_id, track))
        self.registration_tasks.add(task)
        task.add_done_callback(self.registration_tasks.discard)
        task.add_done_callback(self.finished_error)

    async def register_radio_track(self, guild_id, track):
        """라디오 저장 실패가 개인 음악 재생을 중단하지 않게 분리한다."""
        try:
            await self.radio.register(guild_id, track)
        except Exception as error:
            LOGGER.warning("라디오 자동 등록 실패 · 곡 %s · %s", track["id"], type(error).__name__)

    def schedule_failed(self, guild_id, track_id, generation, error):
        """디코딩 실패 상태 저장을 메인 루프에 예약한다."""
        task = asyncio.create_task(self.failed(guild_id,track_id,generation,error))
        task.add_done_callback(self.finished_error)

    async def failed(self, guild_id, track_id, generation, error):
        """실패한 현재 곡과 대기열을 보존하고 재생 상태를 일시정지로 기록한다."""
        async with self.lock(guild_id):
            session = self.sessions.get(guild_id)
            if not session or session.music_id!=track_id or session.generation!=generation:
                return
            self.checkpoint(guild_id,session)
            self.store.update_state(guild_id,status="paused")
            session.music_id = None
            LOGGER.error("음악 디코딩 실패 · 곡 %s · 대기열 보존 · %s",track_id,error)

    def schedule_finished(self, guild_id, track_id, generation):
        """곡 종료 작업의 예외를 관측하여 무음 실패를 방지한다."""
        task = asyncio.create_task(self.finished(guild_id,track_id,generation))
        task.add_done_callback(self.finished_error)

    def finished_error(self, task):
        """비동기 다음 곡 재생 오류를 로그로 남긴다."""
        if not task.cancelled() and task.exception():
            LOGGER.error("다음 곡 재생 실패: %s",type(task.exception()).__name__)

    async def finished(self, guild_id, track_id, generation):
        """반복 설정에 따라 완료 곡을 유지·회전·제거한 뒤 다음 곡을 시작한다."""
        async with self.lock(guild_id):
            session = self.sessions.get(guild_id)
            if not session or session.music_id!=track_id or session.generation!=generation:
                return
            state = self.store.state(guild_id)
            with self.store.db:
                if state["repeat_mode"]=="none":
                    self.store.db.execute("DELETE FROM queue WHERE id=? AND guild_id=?", (track_id,guild_id))
                elif state["repeat_mode"]=="all":
                    self.store.db.execute("UPDATE queue SET position=(SELECT COALESCE(MAX(position),0)+1 FROM queue WHERE guild_id=?) WHERE id=?", (guild_id,track_id))
            session.music_id = None
            self.store.update_state(guild_id,status="stopped",offset=0,current_id=track_id if state["repeat_mode"]=="current" else None)
        if self.store.queue(guild_id):
            try:
                await self.music(guild_id,"play")
            except Exception:
                self.store.update_state(guild_id,status="stopped")
                raise

    async def tts(self, session, text, settings):
        """TTS 생성 요청을 순서대로 준비하고 음악과 별도 레인에 추가한다."""
        async with session.tts_lock:
            if session.mixer.closed:
                raise ValueError("음성 연결이 종료되었습니다.")
            track = await self.media.speech(text,settings)
            if session.mixer.closed:
                raise ValueError("음성 연결이 종료되었습니다.")
            session.mixer.put("tts",self.source(track))

    async def disconnect(self, guild_id, reason="요청에 의한 종료"):
        """재생 위치를 저장하고 이 봇의 연결만 종료한다."""
        async with self.lock(guild_id):
            session = self.sessions.pop(guild_id,None)
            if session:
                LOGGER.info("음성 연결 종료 · 서버 %s · 채널 %s · 사유: %s",guild_id,session.voice.channel.id,reason)
                self.checkpoint(guild_id,session)
                if session.music_id is not None:
                    self.store.update_state(guild_id,status="paused")
                session.mixer.cleanup()
                await session.voice.disconnect(force=True)

    def checkpoint(self, guild_id, session):
        """오디오 스레드가 실제 출력한 위치를 DB에 주기적으로 저장한다."""
        if session.music_id is not None:
            self.store.update_state(guild_id,offset=session.music_base+session.mixer.seconds("music"))

    async def tick(self):
        """음악 위치를 저장하고 라디오를 절대 시각의 현재 방송으로 맞춘다."""
        stamp = time.time()
        await self.radio.load()
        await self.radio.prepare_news(stamp)
        for guild_id,session in list(self.sessions.items()):
            self.checkpoint(guild_id,session)
            if not session.radio:
                continue
            current = self.radio.current(stamp, guild_id)
            if current and (current["key"]!=session.radio_key or stamp>=session.radio_until or not session.mixer.active("radio")):
                source = self.source(current,current["offset"])
                session.mixer.clear("radio")
                session.mixer.put("radio",source)
                session.radio_key,session.radio_until = current["key"],current["until"]
