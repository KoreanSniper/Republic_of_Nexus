"""사용자가 지정한 ORBIT 슬래시 명령어만 등록한다."""

import asyncio
import random
import time
import uuid
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from orbit.views import MusicPanel, QueuePanel, SafeView, SoundPanel, TTSSettings, queue_embed, sound_embed


class RepeatPanel(SafeView):
    """음악 반복 설정을 세 가지 선택지로 변경한다."""

    def __init__(self, bot):
        """미확정 자동 순환 대신 명시적인 선택 메뉴를 제공한다."""
        super().__init__(timeout=180)
        self.bot = bot

    @discord.ui.select(placeholder="반복 설정",options=[discord.SelectOption(label="반복 없음",value="none"),discord.SelectOption(label="현재 곡 반복",value="current"),discord.SelectOption(label="전체 대기열 반복",value="all")])
    async def choose(self, interaction, select):
        """같은 음성채널의 사용자만 반복 설정을 저장한다."""
        self.bot.require_member(interaction)
        self.bot.engine.require_same(interaction.user)
        async with self.bot.engine.lock(interaction.guild_id):
            self.bot.store.update_state(interaction.guild_id,repeat_mode=select.values[0])
        await interaction.response.edit_message(content="반복 설정을 저장했습니다.",view=None)
        await self.bot.refresh_music(interaction.guild_id)


class OrbitCommands(commands.Cog):
    """음악·TTS·사운드보드·라디오와 음성 연결 명령을 분리한다."""

    music = app_commands.Group(name="음악",description="ORBIT 음악 서비스")
    tts = app_commands.Group(name="tts",description="ORBIT 사용자별 음성 합성")

    def __init__(self, bot):
        """독립 ORBIT 봇의 서비스와 저장소를 참조한다."""
        self.bot = bot

    @music.command(name="대시보드",description="음악 상태와 제어 버튼을 표시합니다.")
    async def dashboard(self, interaction: discord.Interaction):
        """영구 음악 대시보드를 저장하고 상태 변경 시 갱신하도록 연결한다."""
        self.bot.require_member(interaction)
        await interaction.response.send_message(embed=self.bot.music_embed(interaction.guild_id),view=MusicPanel(self.bot))
        message = await interaction.original_response()
        self.bot.save_panel(message,"music")

    @music.command(name="재생",description="대기열을 재생하거나 일시정지한 음악을 재개합니다.")
    async def play(self, interaction: discord.Interaction):
        """음악 레인을 재생한다."""
        await self.bot.music_action(interaction,"play")

    @music.command(name="정지",description="대기열을 유지하며 음악을 정지합니다.")
    async def stop(self, interaction: discord.Interaction):
        """음악만 정지한다."""
        await self.bot.music_action(interaction,"stop")

    @music.command(name="일시정지",description="음악을 일시정지합니다.")
    async def pause(self, interaction: discord.Interaction):
        """음악 위치를 유지하며 레인을 정지한다."""
        await self.bot.music_action(interaction,"pause")

    @music.command(name="반복",description="반복 없음·현재 곡·전체 대기열을 선택합니다.")
    async def repeat(self, interaction: discord.Interaction):
        """반복 선택 메뉴를 표시한다."""
        self.bot.require_member(interaction)
        self.bot.engine.require_same(interaction.user)
        await interaction.response.send_message("반복 설정을 선택하세요.",view=RepeatPanel(self.bot),ephemeral=True)

    @music.command(name="추가",description="MP3 파일 또는 YouTube 링크 하나를 추가합니다.")
    @app_commands.rename(mp3="mp3파일",youtube="youtube링크")
    async def add(self, interaction: discord.Interaction, mp3: discord.Attachment|None=None, youtube: str|None=None):
        """정확히 하나의 입력만 허용하고 미디어 검사 후 대기열에 추가한다."""
        self.bot.require_member(interaction)
        if (mp3 is None)==(youtube is None):
            raise ValueError("MP3 파일 또는 YouTube 링크 중 하나만 입력하세요." if mp3 else "MP3 파일이나 YouTube 링크를 하나 입력하세요.")
        await interaction.response.defer(ephemeral=True,thinking=True)
        track = await (self.bot.media.attachment(mp3) if mp3 else self.bot.media.youtube(youtube))
        async with self.bot.engine.lock(interaction.guild_id):
            self.bot.store.add_track(interaction.guild_id,**track)
        await interaction.followup.send(f"대기열에 추가했습니다: {discord.utils.escape_markdown(track['title'])}",ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
        await self.bot.refresh_music(interaction.guild_id)

    @music.command(name="셔플",description="대기 중인 음악 순서를 섞습니다.")
    async def shuffle(self, interaction: discord.Interaction):
        """현재 재생 중인 곡은 유지하고 나머지 순서만 섞는다."""
        self.bot.require_member(interaction)
        self.bot.engine.require_same(interaction.user)
        async with self.bot.engine.lock(interaction.guild_id):
            current = self.bot.store.state(interaction.guild_id)["current_id"]
            rows = self.bot.store.queue(interaction.guild_id)
            rest = [row["id"] for row in rows if row["id"]!=current]
            random.shuffle(rest)
            self.bot.store.reorder(interaction.guild_id,([current] if any(row["id"]==current for row in rows) else [])+rest)
        await interaction.response.send_message("대기열 순서를 섞었습니다.",ephemeral=True)
        await self.bot.refresh_music(interaction.guild_id)

    @music.command(name="대기열",description="번호·제목·재생 시간을 확인합니다.")
    async def queue(self, interaction: discord.Interaction):
        """번호가 붙은 대기열을 개인 조회 화면으로 표시한다."""
        self.bot.require_member(interaction)
        await interaction.response.send_message(embed=queue_embed(self.bot.store,interaction.guild_id,0),view=QueuePanel(self.bot,interaction.user.id,interaction.guild_id),ephemeral=True)

    @music.command(name="삭제",description="대기열에서 번호에 해당하는 곡을 삭제합니다.")
    async def delete(self, interaction: discord.Interaction, 번호: app_commands.Range[int,1]):
        """현재 곡 삭제 시 해당 곡만 정지하고 나머지 대기열을 보존한다."""
        self.bot.require_member(interaction)
        self.bot.engine.require_same(interaction.user)
        await interaction.response.defer(ephemeral=True)
        async with self.bot.engine.lock(interaction.guild_id):
            rows = self.bot.store.queue(interaction.guild_id)
            if 번호>len(rows):
                raise ValueError("대기열에 해당 번호가 없습니다.")
            ident = rows[번호-1]["id"]
            session = self.bot.engine.sessions[interaction.guild_id]
            if session.music_id==ident:
                session.generation += 1
                session.mixer.clear("music")
                session.music_id = None
                self.bot.store.update_state(interaction.guild_id,status="stopped",current_id=None,offset=0)
            with self.bot.store.db:
                self.bot.store.db.execute("DELETE FROM queue WHERE guild_id=? AND id=?", (interaction.guild_id,ident))
        await interaction.followup.send("대기열에서 삭제했습니다.",ephemeral=True)
        await self.bot.refresh_music(interaction.guild_id)

    @music.command(name="플리",description="현재 대기열을 순서대로 하나의 MP3로 합칩니다.")
    async def playlist(self, interaction: discord.Interaction):
        """임시 결과 파일의 크기를 검사하고 업로드 후 파일을 정리한다."""
        self.bot.require_member(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        output = self.bot.media.root / f"playlist-{uuid.uuid4().hex}.mp3"
        try:
            await asyncio.to_thread(self.bot.media.combine,self.bot.store.queue(interaction.guild_id),output,interaction.guild.filesize_limit)
            upload = discord.File(output,filename="ORBIT-playlist.mp3")
            try:
                await interaction.followup.send(file=upload,ephemeral=True)
            finally:
                upload.close()
        finally:
            output.unlink(missing_ok=True)

    @tts.command(name="재생",description="개인 설정으로 메시지를 읽습니다.")
    async def speak(self, interaction: discord.Interaction, 메시지: str):
        """음악과 별도인 TTS 대기열에 메시지를 추가한다."""
        self.bot.require_member(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        session = await self.bot.join_user(interaction)
        await self.bot.engine.tts(session,메시지,self.bot.store.tts_settings(interaction.user.id))
        await interaction.followup.send("TTS 대기열에 추가했습니다.",ephemeral=True)

    @tts.command(name="등록",description="관리자가 채팅채널과 음성채널을 연결합니다.")
    @app_commands.default_permissions(administrator=True)
    async def register(self, interaction: discord.Interaction, 채팅채널: discord.TextChannel, 음성채널: discord.VoiceChannel):
        """소유자·관리자만 자동 TTS 연결을 생성하거나 변경한다."""
        self.bot.require_member(interaction)
        if interaction.user.id!=interaction.guild.owner_id and not interaction.user.guild_permissions.administrator:
            raise ValueError("서버 소유자 또는 관리자만 TTS 채널을 연결할 수 있습니다.")
        if 채팅채널.guild.id!=interaction.guild_id or 음성채널.guild.id!=interaction.guild_id:
            raise ValueError("현재 서버의 채널만 연결할 수 있습니다.")
        if not 채팅채널.permissions_for(interaction.guild.me).read_messages:
            raise ValueError("ORBIT이 해당 채팅채널을 읽을 수 없습니다.")
        with self.bot.store.db:
            self.bot.store.db.execute("INSERT INTO tts_links VALUES (?,?,?) ON CONFLICT(chat_id) DO UPDATE SET voice_id=excluded.voice_id,guild_id=excluded.guild_id", (interaction.guild_id,채팅채널.id,음성채널.id))
        await interaction.response.send_message(f"{채팅채널.mention} → {음성채널.mention} 자동 TTS를 연결했습니다.",ephemeral=True)

    @tts.command(name="설정",description="내 목소리·성별·속도·높낮이·언어·모델을 설정합니다.")
    async def settings(self, interaction: discord.Interaction):
        """작성자 전용 TTS 설정 모달을 연다."""
        self.bot.require_member(interaction)
        await interaction.response.send_modal(TTSSettings(self.bot,interaction.user.id))

    @tts.command(name="스킵",description="현재 TTS만 건너뛰며 음악은 유지합니다.")
    async def skip(self, interaction: discord.Interaction):
        """음악과 무관하게 현재 TTS 레인 항목 하나만 제거한다."""
        self.bot.require_member(interaction)
        session = self.bot.engine.require_same(interaction.user)
        skipped = session.mixer.skip("tts")
        await interaction.response.send_message("현재 TTS를 건너뛰었습니다." if skipped else "재생 중인 TTS가 없습니다.",ephemeral=True)

    @app_commands.command(name="사운드보드",description="개인 효과음과 재생 버튼을 표시합니다.")
    async def soundboard(self, interaction: discord.Interaction):
        """사용자별 효과음 패널을 저장하고 재시작 시 복구한다."""
        self.bot.require_member(interaction)
        await interaction.response.send_message(embed=sound_embed(self.bot,interaction.user.id,0),view=SoundPanel(self.bot,interaction.user.id))
        self.bot.save_panel(await interaction.original_response(),"sound",interaction.user.id)

    @app_commands.command(name="라디오",description="서버 공용 실시간 라디오를 켜거나 끕니다.")
    async def radio(self, interaction: discord.Interaction):
        """시간표의 현재 위치에서 라디오를 시작하거나 해당 레인만 끈다."""
        self.bot.require_member(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        session = await self.bot.join_user(interaction)
        if session.radio:
            session.radio = False
            session.mixer.clear("radio")
            await interaction.followup.send("라디오를 껐습니다.",ephemeral=True)
            return
        await self.bot.radio.load()
        await self.bot.radio.prepare_news(time.time())
        current = self.bot.radio.current(time.time(), interaction.guild_id)
        if not current:
            raise ValueError("등록된 라디오 음악이 없습니다. 음악 대시보드에서 곡을 재생하면 라디오에 자동 등록됩니다.")
        session.mixer.put("radio",self.bot.engine.source(current,current["offset"]))
        session.radio,session.radio_key,session.radio_until = True,current["key"],current["until"]
        await interaction.followup.send(f"현재 방송부터 청취합니다: {discord.utils.escape_markdown(current['title'])}",ephemeral=True)

    @app_commands.command(name="국가",description="넥서스 공화국의 국가를 재생합니다.")
    async def anthem(self, interaction: discord.Interaction):
        """설정된 국가 파일을 다른 레인과 독립 재생한다."""
        self.bot.require_member(interaction)
        await interaction.response.defer(ephemeral=True)
        path = Path(self.bot.config["anthem_path"])
        if not path.is_file():
            raise ValueError("국가 MP3 파일을 찾을 수 없습니다. config.json의 ORBIT_ANTHEM_PATH를 확인하세요.")
        await asyncio.to_thread(self.bot.media.duration,path)
        session = await self.bot.join_user(interaction)
        session.mixer.put("anthem",self.bot.engine.source({"path":str(path)}))
        await interaction.followup.send("국가를 재생합니다.",ephemeral=True)

    @app_commands.command(name="orbit초대",description="참여 중인 음성채팅방으로 ORBIT을 초대합니다.")
    async def invite(self, interaction: discord.Interaction):
        """현재 사용자의 음성채널로만 접속한다."""
        self.bot.require_member(interaction)
        await interaction.response.defer(ephemeral=True)
        await self.bot.join_user(interaction)
        await interaction.followup.send("음성채널에 참가했습니다.",ephemeral=True)

    @app_commands.command(name="orbit추방",description="같은 음성채널의 ORBIT을 퇴장시킵니다.")
    async def kick(self, interaction: discord.Interaction):
        """인원 제한이 없는 채널에서만 사용자가 ORBIT을 퇴장시킨다."""
        self.bot.require_member(interaction)
        session = self.bot.engine.require_same(interaction.user)
        if session.voice.channel.user_limit:
            raise ValueError("인원 제한이 설정된 음성채널에서는 이 명령어를 사용할 수 없습니다.")
        await interaction.response.defer(ephemeral=True)
        await self.bot.engine.disconnect(interaction.guild_id,reason="사용자의 /orbit추방 요청")
        await interaction.followup.send("ORBIT이 음성채널에서 퇴장했습니다.",ephemeral=True)
