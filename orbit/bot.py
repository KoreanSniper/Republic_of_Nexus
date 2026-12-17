"""ORBIT 봇의 연결 이벤트·영구 패널·임시 음성방을 관리한다."""

import asyncio
import logging
import json
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from orbit.commands import OrbitCommands
from orbit.engine import Engine
from orbit.views import MusicPanel, RoomPanel, SoundPanel, clock, room_embed, sound_embed
from util.config_discovery import auto_configure

LOGGER = logging.getLogger(__name__)


class OrbitTree(app_commands.CommandTree):
    """명령어 오류를 ORBIT의 비공개 안내로 통합한다."""

    async def interaction_check(self,interaction):
        """명령 채널 제한 없이 지정 서버만 허용한다."""
        if interaction.guild_id==self.client.target_guild.id:
            from util.command_channels import interaction_event,observe_shared
            event=interaction_event(interaction)
            if event:
                async def record():
                    """Nexus의 공유 관측 대기열만 기록하고 음성 명령 응답을 지연시키지 않는다."""
                    try:
                        await asyncio.to_thread(observe_shared,event)
                    except Exception:
                        LOGGER.exception('ORBIT 명령어 채널 관측 저장 실패')
                task=asyncio.create_task(record())
                pending=getattr(self.client,'command_observation_tasks',None)
                if pending is None:
                    self.client.command_observation_tasks=pending=set()
                pending.add(task)
                task.add_done_callback(pending.discard)
        from util.system_runtime import allow_interaction
        allowed=await allow_interaction(self.client,interaction)
        if allowed:
            try:
                from util.log_store import shared_command
                await shared_command(self.client,interaction,'started')
            except Exception:LOGGER.exception('ORBIT 명령 시작 로그 저장 실패')
        return allowed

    async def on_error(self, interaction, error):
        """명령어 콜백 예외의 실제 원인을 공통 안내기로 전달한다."""
        try:
            from util.log_store import shared_command
            await shared_command(self.client,interaction,'failed',type(getattr(error,'original',error)).__name__)
        except Exception:LOGGER.exception('ORBIT 명령 실패 로그 저장 실패')
        await self.client.explain(interaction,getattr(error,"original",error))


class OrbitBot(commands.Bot):
    """Nexus 프로세스와 명령 트리를 공유하지 않는 음성 전용 봇이다."""

    async def on_app_command_completion(self,interaction,command):
        """성공·실패 처리 결과만 공유 로그에 기록하고 버튼 조작은 기록하지 않는다."""
        from util.log_store import shared_command
        try:await shared_command(self,interaction,interaction.extras.get('audit_result','completed'),interaction.extras.get('audit_error_type'))
        except Exception:LOGGER.exception('ORBIT 명령 결과 로그 저장 실패')

    def __init__(self, config, store, media, radio):
        """네트워크 로그인 없이 설정과 독립 서비스를 준비한다."""
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(command_prefix=commands.when_mentioned,intents=intents,tree_cls=OrbitTree)
        self.config,self.store,self.media,self.radio = config,store,media,radio
        self.temp_channel_ids = set(config.get("temp_channel_ids",{}).values())
        if config.get("temp_channel_id"):
            self.temp_channel_ids.add(config["temp_channel_id"])
        self.target_guild = discord.Object(id=config["guild_id"])
        from util.system_runtime import install_interaction_guard
        install_interaction_guard(self)
        from util.dev_logging import install_dev_logging
        install_dev_logging('orbit')
        self.engine = Engine(self,store,media,radio)
        self.room_locks = {}
        self.initialized = False
        self.next_rooms = 0
        self.store_closed = False
        self.shutting_down = False
        self.close_lock = asyncio.Lock()
        self.panel_signatures = {}
        self.panel_locks = {}
        self.room_panels = {}
        self.discovery_checked = False
        self.debate_service = None
        from util.presence_ticker import PresenceTicker
        self.presence_ticker = PresenceTicker(self,'ORBIT')

    async def discover_startup_config(self,guild):
        """첫 접속 시 공유 공개 설정을 검사하고 자동 발견된 임시 음성 생성 채널을 반영한다."""
        if self.discovery_checked:
            return
        try:
            public=await auto_configure(guild)
            regional={}
            for region in range(1,11):
                raw=str(public.get(f'ORBIT_TEMP_VOICE_CHANNEL_{region}_ID') or '')
                if raw.isascii() and raw.isdecimal() and 0<int(raw)<2**63:
                    regional[region]=int(raw)
            raw=str(public.get('ORBIT_TEMP_VOICE_CHANNEL_ID') or '')
            single=int(raw) if raw.isascii() and raw.isdecimal() and 0<int(raw)<2**63 else None
            self.config.update(temp_channel_ids=regional,temp_channel_id=single)
            self.temp_channel_ids=set(regional.values()) | ({single} if single else set())
        except Exception as error:
            LOGGER.warning('공개 설정 자동 검사 실패, 기존 ORBIT 설정 유지: %s',str(error) if isinstance(error,ValueError) else type(error).__name__)
        self.discovery_checked=True

    async def setup_hook(self):
        """ORBIT의 영구 컴포넌트와 지정 서버 명령어만 등록한다."""
        await self.add_cog(OrbitCommands(self),guild=self.target_guild)
        from orbit.debate import DebateService
        self.debate_service=DebateService(self)
        self.add_view(MusicPanel(self))
        owners = {row["owner_id"] for row in self.store.rows("SELECT owner_id FROM panels WHERE kind='sound'")}
        for owner in owners:
            count = self.store.db.execute("SELECT COUNT(*) FROM sounds WHERE user_id=?", (owner,)).fetchone()[0]
            for page in range(max(1,(count+4)//5)):
                self.add_view(SoundPanel(self,owner,page))
        for row in self.store.rows("SELECT channel_id FROM rooms"):
            self.add_view(RoomPanel(self,row["channel_id"]))
        from util.command_guide import apply_command_guide
        apply_command_guide(self.tree,self.target_guild)
        await self.tree.sync(guild=self.target_guild)

    def require_member(self, interaction):
        """지정된 Nexus 서버의 실제 사용자만 ORBIT 기능에 접근시킨다."""
        if interaction.guild_id!=self.target_guild.id or not isinstance(interaction.user,discord.Member) or interaction.user.bot:
            raise ValueError("지정된 서버의 사용자만 이용할 수 있습니다.")

    async def explain(self, interaction, error):
        """비밀 데이터나 외부 서비스 원문을 노출하지 않고 이해 가능한 오류를 보낸다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        if isinstance(error,ValueError):
            message = str(error)
        elif isinstance(error,discord.Forbidden):
            message = "ORBIT의 채널·역할 권한이 부족합니다. 관리자에게 확인을 요청하세요."
        else:
            LOGGER.error("ORBIT 처리 실패: %s",type(error).__name__)
            message = "요청을 처리하지 못했습니다. 음성 연결·파일·외부 서비스 상태를 확인하고 다시 시도하세요."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
            else:
                await interaction.response.send_message(message,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            LOGGER.warning("ORBIT 오류 안내 전송 실패")

    async def join_user(self, interaction):
        """명령 사용자의 음성채널을 확인한 뒤 기존 연결을 보존하며 접속한다."""
        self.require_member(interaction)
        if not interaction.user.voice or not interaction.user.voice.channel:
            raise ValueError("먼저 음성채널에 참여하세요.")
        return await self.engine.connect(interaction.user.voice.channel,interaction.user)

    async def music_action(self, interaction, action):
        """버튼과 슬래시 명령어가 같은 조건으로 음악 레인을 제어한다."""
        self.require_member(interaction)
        await interaction.response.defer(ephemeral=True)
        if action=="play":
            await self.join_user(interaction)
        else:
            self.engine.require_same(interaction.user)
        await self.engine.music(interaction.guild_id,action)
        await interaction.followup.send({"play":"음악을 재생합니다.","pause":"음악을 일시정지했습니다.","stop":"음악을 정지했습니다. 대기열은 유지합니다."}[action],ephemeral=True)
        await self.refresh_music(interaction.guild_id)

    def music_embed(self, guild_id):
        """실제 오디오 위치와 저장된 대기열·반복 상태로 대시보드를 구성한다."""
        state = self.store.state(guild_id)
        session = self.engine.sessions.get(guild_id)
        queue = self.store.queue(guild_id)
        current = next((row for row in queue if row["id"]==state["current_id"]),None)
        position = session.music_base+session.mixer.seconds("music") if session and session.music_id else state["offset"]
        status = {"playing":"재생 중","paused":"일시정지","stopped":"정지"}[state["status"]]
        embed = discord.Embed(title="🪐 ORBIT 음악 대시보드",description=discord.utils.escape_markdown(current["title"]) if current else "현재 재생 중인 음악이 없습니다.",color=0x5865F2)
        embed.add_field(name="상태",value=status)
        embed.add_field(name="재생 시간",value=f"{clock(position)} / {clock(current['duration'])}" if current else "0:00")
        embed.add_field(name="반복",value={"none":"없음","current":"현재 곡","all":"전체 대기열"}[state["repeat_mode"]])
        embed.add_field(name="음악 볼륨",value=f"{state['volume']}%")
        embed.add_field(name="대기열",value="\n".join(f"{index+1}. {discord.utils.escape_markdown(row['title'])[:80]} · {clock(row['duration'])}" for index,row in enumerate(queue[:5])) or "비어 있음",inline=False)
        embed.set_footer(text=f"총 {len(queue)}곡 · 음성 통계는 아래 버튼에서 조회")
        return embed

    def save_panel(self, message, kind, owner=0):
        """새로 발행한 영구 패널의 메시지 ID를 기록한다."""
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO panels VALUES (?,?,?,?,?)", (message.id,message.guild.id,message.channel.id,kind,owner))

    async def edit_panel(self, row, embed, view):
        """저장된 메시지만 갱신하며 삭제된 패널을 임의로 재발행하지 않는다."""
        signature = json.dumps([embed.to_dict(),view.to_components()],sort_keys=True)
        async with self.panel_locks.setdefault(row["message_id"],asyncio.Lock()):
            if self.panel_signatures.get(row["message_id"])==signature:
                return
            if await self.send_panel_edit(row,embed,view):
                self.panel_signatures[row["message_id"]] = signature

    async def send_panel_edit(self, row, embed, view):
        """패널 편집 성공 여부를 반환하고 실패는 다음 갱신 때 재시도한다."""
        guild = self.get_guild(row["guild_id"])
        channel = guild.get_channel(row["channel_id"]) if guild else None
        if channel is None:
            return
        try:
            message = channel.get_partial_message(row["message_id"])
            await message.edit(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
            return True
        except discord.NotFound:
            with self.store.db:
                self.store.db.execute("DELETE FROM panels WHERE message_id=?", (row["message_id"],))
        except discord.HTTPException:
            LOGGER.warning("ORBIT 패널 갱신을 보류합니다.")

    async def refresh_music(self, guild_id):
        """해당 서버의 모든 음악 대시보드에 최신 상태를 반영한다."""
        for row in self.store.rows("SELECT * FROM panels WHERE kind='music' AND guild_id=?", (guild_id,)):
            await self.edit_panel(row,self.music_embed(guild_id),MusicPanel(self))

    async def refresh_soundboards(self, owner):
        """개인 효과음 목록 변경을 기존 사운드보드에 반영한다."""
        for row in self.store.rows("SELECT * FROM panels WHERE kind='sound' AND owner_id=?", (owner,)):
            await self.edit_panel(row,sound_embed(self,owner,0),SoundPanel(self,owner))

    def owned_room(self, interaction, channel_id):
        """DB 소유권과 실제 채널을 모두 확인하여 설정 권한을 검사한다."""
        self.require_member(interaction)
        rows = self.store.rows("SELECT * FROM rooms WHERE channel_id=? AND guild_id=? AND owner_id=?", (channel_id,interaction.guild_id,interaction.user.id))
        channel = interaction.guild.get_channel(channel_id)
        if not rows or not isinstance(channel,discord.VoiceChannel):
            raise ValueError("이 임시 음성채팅방의 소유자만 설정할 수 있습니다.")
        return channel

    async def room_message(self, channel, row):
        """저장된 설정 메시지를 복구하고 누락된 경우에만 하나 생성한다."""
        if self.room_panels.get(channel.id)==(row["message_id"],row["owner_id"]):
            return
        view = RoomPanel(self,channel.id)
        self.add_view(view)
        message = None
        if row["message_id"]:
            try:
                message = await channel.fetch_message(row["message_id"])
            except discord.NotFound:
                pass
        if message is None:
            async for candidate in channel.history(limit=None):
                if candidate.author.id==self.user.id and f"orbit:room:{channel.id}:settings" in str([item.to_dict() for item in candidate.components]):
                    message = candidate
                    break
        if message:
            await message.edit(embed=room_embed(row["owner_id"]),view=view,allowed_mentions=discord.AllowedMentions.none())
        else:
            message = await channel.send(embed=room_embed(row["owner_id"]),view=view,allowed_mentions=discord.AllowedMentions.none())
        with self.store.db:
            self.store.db.execute("UPDATE rooms SET message_id=? WHERE channel_id=?", (message.id,channel.id))
        self.room_panels[channel.id] = (message.id,row["owner_id"])

    async def on_raw_message_delete(self, payload):
        """임시 방 설정 메시지가 삭제되면 다음 복구에서 다시 확인하게 한다."""
        if payload.guild_id==self.target_guild.id and self.room_panels.get(payload.channel_id,(None,))[0]==payload.message_id:
            self.room_panels.pop(payload.channel_id,None)

    async def clean_room(self, channel):
        """임시 방만 확인하며 사람이 없는 방은 봇 연결을 종료한 뒤 삭제한다."""
        rows = self.store.rows("SELECT * FROM rooms WHERE channel_id=?", (channel.id,))
        if not rows or any(not member.bot for member in channel.members):
            return
        session = self.engine.sessions.get(channel.guild.id)
        if session and session.voice.channel.id==channel.id:
            await self.engine.disconnect(channel.guild.id,reason="빈 임시 음성채팅방 정리")
        try:
            await channel.delete(reason="ORBIT 빈 임시 음성채팅방 정리")
        except discord.NotFound:
            pass
        with self.store.db:
            self.store.db.execute("DELETE FROM rooms WHERE channel_id=?", (channel.id,))

    async def recover_rooms(self, guild):
        """재시작 후 기존 방·소유권·버튼을 연결하고 빈 방을 정리한다."""
        for row in self.store.rows("SELECT * FROM rooms WHERE guild_id=?", (guild.id,)):
            channel = guild.get_channel(row["channel_id"])
            if channel is None:
                try:
                    channel = await guild.fetch_channel(row["channel_id"])
                except discord.NotFound:
                    with self.store.db:
                        self.store.db.execute("DELETE FROM rooms WHERE channel_id=?", (row["channel_id"],))
                    continue
            if any(not member.bot for member in channel.members):
                await self.room_message(channel,row)
            else:
                await self.clean_room(channel)

    async def on_ready(self):
        """재접속 시 음성 상태를 다시 관측하고 반복 작업을 시작한다."""
        guild = self.get_guild(self.target_guild.id)
        if not guild:
            LOGGER.warning("ORBIT이 지정 서버에 없습니다. 봇 초대를 확인하세요.")
            return
        self.presence_ticker.start()
        await self.discover_startup_config(guild)
        stamp = time.time()
        present = {member.id:(channel,member) for channel in guild.voice_channels for member in channel.members if not member.bot}
        for row in self.store.rows("SELECT * FROM voice_sessions WHERE guild_id=?", (guild.id,)):
            if row["user_id"] not in present:
                self.store.voice_change(guild.id,row["user_id"],None,row["seen"])
        for user_id,(channel,_) in present.items():
            self.store.voice_change(guild.id,user_id,channel.id,stamp)
        try:
            await self.recover_rooms(guild)
        except discord.HTTPException:
            LOGGER.warning("임시 음성방 복구 권한을 확인하세요.")
        if not self.background.is_running():
            self.background.start()
        if not self.radio_worker.is_running():
            self.radio_worker.start()
        if not self.debate_worker.is_running():
            self.debate_worker.start()
        LOGGER.info("ORBIT 접속 완료")

    async def on_resumed(self):
        """READY가 다시 발생하지 않는 세션 복구에서도 전광판을 재개한다."""
        self.presence_ticker.start()

    async def on_disconnect(self):
        """관측할 수 없는 연결 공백을 추측하지 않고 마지막 관측 시각에 통계 구간을 닫는다."""
        await self.presence_ticker.disconnected()
        if not self.store_closed and not self.shutting_down:
            for row in self.store.rows("SELECT * FROM voice_sessions"):
                self.store.voice_change(row["guild_id"],row["user_id"],None,row["seen"])

    async def on_message(self, message):
        """연결된 채팅채널의 사용자 메시지만 작성자 설정으로 자동 읽는다."""
        if message.author.bot or not message.guild or message.guild.id!=self.target_guild.id or not message.content.strip():
            return
        rows = self.store.rows("SELECT voice_id FROM tts_links WHERE guild_id=? AND chat_id=?", (message.guild.id,message.channel.id))
        if not rows:
            return
        channel = message.guild.get_channel(rows[0]["voice_id"])
        if not isinstance(channel,discord.VoiceChannel) or not any(not member.bot for member in channel.members):
            return
        try:
            session = await self.engine.connect(channel)
            await self.engine.tts(session,message.content,self.store.tts_settings(message.author.id))
        except Exception as error:
            LOGGER.warning("자동 TTS 보류: %s",type(error).__name__)
            try:
                await message.channel.send(str(error) if isinstance(error,ValueError) else "자동 TTS를 처리하지 못했습니다. 연결과 음성 서비스 상태를 확인하세요.",allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    async def on_voice_state_update(self, member, before, after):
        """입퇴장·이동 통계와 임시 방 생성·자동 퇴장을 독립적으로 처리한다."""
        if member.guild.id!=self.target_guild.id or before.channel==after.channel:
            return
        if not member.bot:
            self.store.voice_change(member.guild.id,member.id,after.channel.id if after.channel else None,time.time())
        lock = self.room_locks.setdefault(member.guild.id,asyncio.Lock())
        async with lock:
            if not member.bot and after.channel and after.channel.id in self.temp_channel_ids:
                if not member.voice or not member.voice.channel or member.voice.channel.id!=after.channel.id:
                    return
                created = await member.guild.create_voice_channel(f"{member.display_name}의 음성채팅방"[:100],category=after.channel.category,overwrites=after.channel.overwrites,reason="ORBIT 임시 음성채팅방 생성")
                with self.store.db:
                    self.store.db.execute("INSERT INTO rooms(channel_id,guild_id,owner_id) VALUES (?,?,?)", (created.id,member.guild.id,member.id))
                try:
                    await member.move_to(created,reason="ORBIT 임시 음성채팅방 입장")
                    await self.room_message(created,{"owner_id":member.id,"message_id":None})
                except discord.HTTPException:
                    await self.clean_room(created)
                    LOGGER.warning("임시 음성방 생성 후 이동·메시지 권한을 확인하세요.")
            if before.channel:
                session = self.engine.sessions.get(member.guild.id)
                if session and session.voice.channel.id==before.channel.id and not any(not item.bot for item in before.channel.members):
                    await self.engine.disconnect(member.guild.id,reason="음성채널에 사람이 없어 자동 퇴장")
                await self.clean_room(before.channel)
            if member.id==getattr(self.user,"id",None) and after.channel is None:
                await self.engine.disconnect(member.guild.id,reason="Discord에서 ORBIT 음성 연결 해제 감지")

    @tasks.loop(seconds=5)
    async def background(self):
        """세션 관측 시각·음악 위치·대시보드를 주기적으로 갱신한다."""
        try:
            guild = self.get_guild(self.target_guild.id)
            if not guild or not self.is_ready() or guild.unavailable:
                return
            with self.store.db:
                self.store.db.execute("UPDATE voice_sessions SET seen=? WHERE guild_id=?", (time.time(),guild.id))
            session = self.engine.sessions.get(guild.id)
            if session:
                self.engine.checkpoint(guild.id,session)
            await self.refresh_music(guild.id)
            if time.time()>=self.next_rooms:
                self.next_rooms = time.time()+60
                async with self.room_locks.setdefault(guild.id,asyncio.Lock()):
                    await self.recover_rooms(guild)
        except Exception:
            LOGGER.exception("ORBIT 상태 갱신 보류")

    @tasks.loop(seconds=2)
    async def radio_worker(self):
        """뉴스 음성 준비가 대시보드와 다른 레인을 막지 않게 별도 실행한다."""
        try:
            await self.engine.tick()
        except Exception:
            LOGGER.exception("ORBIT 라디오 편성 갱신 보류")

    @tasks.loop(seconds=2)
    async def debate_worker(self):
        """토론 음성 작업을 라디오·음악과 독립적으로 갱신한다."""
        if not self.is_ready() or self.debate_service is None:
            return
        try:
            await self.debate_service.tick()
        except Exception as error:
            LOGGER.warning('ORBIT 토론 연동 보류: %s',type(error).__name__)

    async def close(self):
        """이 봇의 작업·연결·저장소만 종료하고 Nexus에는 신호를 보내지 않는다."""
        async with self.close_lock:
            await self.presence_ticker.close()
            self.shutting_down = True
            if self.store_closed:
                return
            for loop in (self.background,self.radio_worker,self.debate_worker):
                task = loop.get_task()
                loop.cancel()
                if task and task is not asyncio.current_task():
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            if self.debate_service is not None:
                await self.debate_service.close()
            for guild_id in list(self.engine.sessions):
                try:
                    await self.engine.disconnect(guild_id,reason="ORBIT 프로세스 정상 종료")
                except discord.HTTPException:
                    LOGGER.warning("ORBIT 종료 시 음성 연결 정리 실패")
            if self.engine.registration_tasks:
                await asyncio.gather(*self.engine.registration_tasks, return_exceptions=True)
            await super().close()
            self.store.close(time.time())
            self.store_closed = True
