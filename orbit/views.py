"""재시작 후에도 연결되는 ORBIT 임베드·버튼·모달을 제공한다."""

import json

import discord


def clock(seconds):
    """음악 재생 초를 분·초 형태로 표시한다."""
    seconds = max(0,int(seconds))
    return f"{seconds//60}:{seconds%60:02d}"


class SafeView(discord.ui.View):
    """모든 컴포넌트 오류를 같은 비공개 안내 경로로 전달한다."""

    async def on_error(self, interaction, error, item):
        """실제 예외의 비밀 정보 없이 사용자가 이해할 수 있는 오류를 보낸다."""
        await interaction.client.explain(interaction,error)


class SafeModal(discord.ui.Modal):
    """모달 검증 실패를 비공개로 안내한다."""

    async def on_error(self, interaction, error):
        """모달의 오류를 공통 처리기로 전달한다."""
        await interaction.client.explain(interaction,error)


class MusicPanel(SafeView):
    """서버 음악 제어 및 개인 음성 통계를 표시하는 영구 버튼이다."""

    def __init__(self, bot):
        """동일한 고정 ID로 모든 음악 대시보드를 복구한다."""
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="재생",custom_id="orbit:music:play",style=discord.ButtonStyle.success)
    async def play(self, interaction, button):
        """같은 음성채널 사용자가 대기열을 재생하거나 재개한다."""
        await self.bot.music_action(interaction,"play")

    @discord.ui.button(label="일시정지",custom_id="orbit:music:pause")
    async def pause(self, interaction, button):
        """음악만 일시정지한다."""
        await self.bot.music_action(interaction,"pause")

    @discord.ui.button(label="정지",custom_id="orbit:music:stop",style=discord.ButtonStyle.danger)
    async def stop_music(self, interaction, button):
        """대기열을 보존하면서 음악만 정지한다."""
        await self.bot.music_action(interaction,"stop")

    @discord.ui.button(label="대기열",custom_id="orbit:music:queue")
    async def queue(self, interaction, button):
        """대기열을 개인에게 페이지 형태로 표시한다."""
        self.bot.require_member(interaction)
        await interaction.response.send_message(embed=queue_embed(self.bot.store,interaction.guild_id,0),view=QueuePanel(self.bot,interaction.user.id,interaction.guild_id),ephemeral=True)

    @discord.ui.button(label="음성 통계",custom_id="orbit:music:stats",row=1)
    async def statistics(self, interaction, button):
        """본인의 일간·주간·월간·전체 이용 시간을 표시한다."""
        import time
        self.bot.require_member(interaction)
        embed = discord.Embed(title="🎙️ 내 음성채팅 이용 시간",color=0x9B59B6)
        for key,label in (("day","오늘"),("week","이번 주"),("month","이번 달"),("all","전체")):
            seconds = self.bot.store.usage(interaction.guild_id,interaction.user.id,key,time.time())
            embed.add_field(name=label,value=f"{seconds//3600}시간 {seconds%3600//60}분 {seconds%60}초")
        await interaction.response.send_message(embed=embed,ephemeral=True)

    @discord.ui.button(label="볼륨",custom_id="orbit:music:volume",row=1)
    async def volume(self, interaction, button):
        """같은 음성채널 사용자에게 음악 볼륨 입력 모달을 연다."""
        self.bot.require_member(interaction)
        self.bot.engine.require_same(interaction.user)
        await interaction.response.send_modal(MusicVolume(self.bot,interaction.guild_id))


class MusicVolume(SafeModal):
    """서버 음악만 0~100% 범위에서 조절한다."""

    def __init__(self, bot, guild_id):
        """저장된 현재 음악 볼륨을 입력칸에 채운다."""
        super().__init__(title="음악 볼륨 조절")
        self.bot,self.guild_id = bot,guild_id
        self.percent = discord.ui.TextInput(label="음악 볼륨 (%) · 0은 음소거",default=str(bot.store.state(guild_id)["volume"]),
                                           placeholder="0~100",max_length=3)
        self.add_item(self.percent)

    async def on_submit(self, interaction):
        """제출 시 채널·숫자 범위를 재확인하고 음악만 즉시 조정한다."""
        self.bot.require_member(interaction)
        self.bot.engine.require_same(interaction.user)
        if interaction.guild_id!=self.guild_id:
            raise ValueError("이 서버의 음악 대시보드에서 이용하세요.")
        value = str(self.percent).strip()
        if not value.isascii() or not value.isdecimal() or not 0<=int(value)<=100:
            raise ValueError("음악 볼륨은 0~100 사이의 정수로 입력하세요.")
        await interaction.response.defer(ephemeral=True)
        await self.bot.engine.set_music_volume(self.guild_id,int(value))
        await interaction.followup.send(f"음악 볼륨을 {int(value)}%로 설정했습니다.",ephemeral=True)
        await self.bot.refresh_music(self.guild_id)


def queue_embed(store, guild_id, page):
    """대기열 번호·제목·길이를 열 곡씩 표시한다."""
    queue = store.queue(guild_id)
    pages = max(1,(len(queue)+9)//10)
    page %= pages
    lines = [f"**{i+1}.** {discord.utils.escape_markdown(row['title'])[:140]} · {clock(row['duration'])}" for i,row in enumerate(queue) if page*10<=i<(page+1)*10]
    return discord.Embed(title="🎶 음악 대기열",description="\n".join(lines) or "등록된 음악이 없습니다.",color=0x3498DB).set_footer(text=f"{page+1}/{pages} · 총 {len(queue)}곡")


class QueuePanel(SafeView):
    """비공개 대기열의 페이지를 넘긴다."""

    def __init__(self, bot, owner, guild_id):
        """조회 화면별 페이지와 사용자를 보관한다."""
        super().__init__(timeout=180)
        self.bot,self.owner,self.guild_id,self.page = bot,owner,guild_id,0

    async def change(self, interaction, direction):
        """현재 대기열 길이 안에서 페이지만 바꾼다."""
        self.bot.require_member(interaction)
        if interaction.user.id!=self.owner:
            raise ValueError("본인이 연 대기열 화면을 이용하세요.")
        self.page = (self.page+direction)%max(1,(len(self.bot.store.queue(self.guild_id))+9)//10)
        await interaction.response.edit_message(embed=queue_embed(self.bot.store,self.guild_id,self.page),view=self)

    @discord.ui.button(label="<")
    async def previous(self, interaction, button):
        """이전 대기열 페이지로 이동한다."""
        await self.change(interaction,-1)

    @discord.ui.button(label=">")
    async def next(self, interaction, button):
        """다음 대기열 페이지로 이동한다."""
        await self.change(interaction,1)


class TTSSettings(SafeModal):
    """다섯 입력칸에 여섯 음성 설정을 담고 작성자 설정만 변경한다."""

    def __init__(self, bot, owner):
        """기존 사용자 설정을 기본값으로 채운다."""
        super().__init__(title="내 TTS 설정")
        self.bot,self.owner = bot,owner
        current = bot.store.tts_settings(owner)
        self.fields = {}
        for key,label,value in (("voice","목소리 이름",current["voice"]),("gender","성별: Female / Male",current["gender"]),
                                ("rate","속도: -90% ~ +100%",current["rate"]),("pitch","높낮이: -100Hz ~ +100Hz",current["pitch"]),
                                ("locale","언어 / 음성 모델",current["language"]+" / "+current["model"])):
            field = discord.ui.TextInput(label=label,default=value,max_length=100)
            self.fields[key] = field
            self.add_item(field)

    async def on_submit(self, interaction):
        """현재 제공자가 지원하는 조합인지 검증한 후 본인 설정만 저장한다."""
        self.bot.require_member(interaction)
        if interaction.user.id!=self.owner:
            raise ValueError("본인의 TTS 설정만 변경할 수 있습니다.")
        await interaction.response.defer(ephemeral=True)
        parts = str(self.fields["locale"]).split("/")
        if len(parts)!=2:
            raise ValueError("언어 / 음성 모델 형식으로 입력하세요. 예: ko-KR / edge")
        settings = {key:str(self.fields[key]).strip() for key in ("voice","gender","rate","pitch")}
        settings.update(language=parts[0].strip(),model=parts[1].strip().lower())
        await self.bot.media.validate_tts(settings)
        with self.bot.store.db:
            self.bot.store.db.execute("INSERT INTO tts VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET settings=excluded.settings", (self.owner,json.dumps(settings)))
        await interaction.followup.send("내 TTS 설정을 저장했습니다.",ephemeral=True)


class SoundUpload(SafeModal):
    """사운드보드에서 개인 MP3 효과음을 등록한다."""

    def __init__(self, bot, owner):
        """효과음 이름과 MP3 첨부 입력칸을 표시한다."""
        super().__init__(title="내 효과음 등록")
        self.bot,self.owner = bot,owner
        self.name_input = discord.ui.TextInput(label="효과음 이름",max_length=50)
        self.upload = discord.ui.FileUpload(min_values=1,max_values=1)
        self.add_item(self.name_input)
        self.add_item(discord.ui.Label(text="MP3 파일",component=self.upload))

    async def on_submit(self, interaction):
        """실제 MP3를 검사한 후 이 사용자 소유로 DB에 등록한다."""
        self.bot.require_member(interaction)
        if interaction.user.id!=self.owner:
            raise ValueError("본인의 사운드보드만 변경할 수 있습니다.")
        await interaction.response.defer(ephemeral=True)
        track = await self.bot.media.attachment(self.upload.values[0])
        with self.bot.store.db:
            self.bot.store.db.execute("INSERT INTO sounds(user_id,name,path,duration) VALUES (?,?,?,?)", (self.owner,str(self.name_input),track["path"],track["duration"]))
        await self.bot.refresh_soundboards(self.owner)
        await interaction.followup.send("효과음을 등록했습니다.",ephemeral=True)


class SoundPanel(SafeView):
    """효과음 다섯 개와 페이지·등록·삭제 버튼을 제공한다."""

    def __init__(self, bot, owner, page=0):
        """사용자 ID와 효과음 ID로 재시작 가능한 버튼을 생성한다."""
        super().__init__(timeout=None)
        self.bot,self.owner = bot,owner
        rows = bot.store.rows("SELECT * FROM sounds WHERE user_id=? ORDER BY id", (owner,))
        self.page = page%max(1,(len(rows)+4)//5)
        for row in rows[self.page*5:(self.page+1)*5]:
            button = discord.ui.Button(label=row["name"][:80],custom_id=f"orbit:sound:{owner}:{row['id']}",row=0)
            button.callback = self.callback(row["id"])
            self.add_item(button)
        for action,label in (("previous","<"),("next",">"),("add","등록"),("delete","삭제")):
            button = discord.ui.Button(label=label,custom_id=f"orbit:sound:{owner}:{self.page}:{action}",row=1)
            button.disabled = action in ("previous","next") and len(rows)<=5
            button.callback = self.control(action)
            self.add_item(button)

    async def require_owner(self, interaction):
        """개인 사운드보드는 본인만 조작하도록 검사한다."""
        self.bot.require_member(interaction)
        if interaction.user.id!=self.owner:
            raise ValueError("자신의 /사운드보드를 열어 사용하세요.")

    def callback(self, sound_id):
        """특정 소유 효과음을 재생하는 콜백을 만든다."""
        async def play(interaction):
            """소유자를 확인하고 효과음 레인에만 오디오를 추가한다."""
            await self.require_owner(interaction)
            await interaction.response.defer(ephemeral=True)
            session = await self.bot.join_user(interaction)
            rows = self.bot.store.rows("SELECT * FROM sounds WHERE id=? AND user_id=?", (sound_id,self.owner))
            if not rows:
                raise ValueError("삭제된 효과음입니다. 사운드보드를 다시 여세요.")
            session.mixer.put("sfx",self.bot.engine.source(rows[0]))
            await interaction.followup.send("효과음을 재생합니다.",ephemeral=True)
        return play

    def control(self, action):
        """페이지와 개인 효과음 관리 버튼의 콜백을 만든다."""
        async def handle(interaction):
            """목록 페이지를 바꾸거나 등록·삭제 모달을 연다."""
            await self.require_owner(interaction)
            if action=="add":
                await interaction.response.send_modal(SoundUpload(self.bot,self.owner))
            elif action=="delete":
                await interaction.response.send_modal(SoundDelete(self.bot,self.owner))
            else:
                view = SoundPanel(self.bot,self.owner,self.page+(-1 if action=="previous" else 1))
                await interaction.response.edit_message(embed=sound_embed(self.bot,self.owner,view.page),view=view)
        return handle


def sound_embed(bot, owner, page):
    """개인 효과음 이름과 삭제에 사용하는 번호를 표시한다."""
    rows = bot.store.rows("SELECT * FROM sounds WHERE user_id=? ORDER BY id", (owner,))
    page %= max(1,(len(rows)+4)//5)
    lines = [f"**{row['id']}** · {discord.utils.escape_markdown(row['name'])} · {clock(row['duration'])}" for row in rows[page*5:(page+1)*5]]
    return discord.Embed(title="🔊 내 사운드보드",description="\n".join(lines) or "등록 버튼으로 MP3 효과음을 추가하세요.",color=0xE67E22).set_footer(text=f"{page+1}/{max(1,(len(rows)+4)//5)}")


class SoundDelete(SafeModal):
    """소유 효과음의 목록 항목을 삭제한다."""

    def __init__(self, bot, owner):
        """사운드보드에 표시된 고유 번호를 입력받는다."""
        super().__init__(title="내 효과음 삭제")
        self.bot,self.owner = bot,owner
        self.number = discord.ui.TextInput(label="삭제할 효과음 번호",max_length=20)
        self.add_item(self.number)

    async def on_submit(self, interaction):
        """다른 사람의 효과음을 삭제하지 않고 개인 목록만 수정한다."""
        self.bot.require_member(interaction)
        if interaction.user.id!=self.owner or not str(self.number).isdecimal():
            raise ValueError("본인의 효과음 번호를 입력하세요.")
        with self.bot.store.db:
            changed = self.bot.store.db.execute("DELETE FROM sounds WHERE id=? AND user_id=?", (int(str(self.number)),self.owner)).rowcount
        if not changed:
            raise ValueError("내 목록에 해당 효과음이 없습니다.")
        await interaction.response.defer(ephemeral=True)
        await self.bot.refresh_soundboards(self.owner)
        await interaction.followup.send("효과음을 목록에서 삭제했습니다.",ephemeral=True)


class RoomSettings(SafeModal):
    """임시 음성방 소유자가 이름과 인원 제한을 변경한다."""

    def __init__(self, bot, channel):
        """현재 방 설정을 입력칸 기본값으로 표시한다."""
        super().__init__(title="임시 음성채팅방 설정")
        self.bot,self.channel_id = bot,channel.id
        self.name_input = discord.ui.TextInput(label="방 제목",default=channel.name,max_length=100)
        self.limit = discord.ui.TextInput(label="최대 참여 인원: 0은 제한 없음",default=str(channel.user_limit),max_length=2)
        self.add_item(self.name_input)
        self.add_item(self.limit)

    async def on_submit(self, interaction):
        """모달 제출 시 소유권을 다시 확인하고 채널 설정을 변경한다."""
        channel = self.bot.owned_room(interaction,self.channel_id)
        if not str(self.limit).isdecimal() or not 0<=int(str(self.limit))<=99:
            raise ValueError("최대 참여 인원은 0~99 사이 숫자입니다.")
        await interaction.response.defer(ephemeral=True)
        await channel.edit(name=str(self.name_input),user_limit=int(str(self.limit)),reason="ORBIT 소유자 설정")
        await interaction.followup.send("음성채팅방 설정을 저장했습니다.",ephemeral=True)


class RoomPanel(SafeView):
    """채널 ID를 고정한 임시 음성방 영구 설정 버튼이다."""

    def __init__(self, bot, channel_id):
        """재시작 후 같은 채널 설정 버튼에 다시 연결한다."""
        super().__init__(timeout=None)
        self.bot,self.channel_id = bot,channel_id
        button = discord.ui.Button(label="방 설정",custom_id=f"orbit:room:{channel_id}:settings")
        button.callback = self.settings
        self.add_item(button)

    async def settings(self, interaction):
        """소유자가 맞을 때만 방 설정 모달을 연다."""
        channel = self.bot.owned_room(interaction,self.channel_id)
        await interaction.response.send_modal(RoomSettings(self.bot,channel))


def room_embed(owner):
    """자동 생성된 방의 소유자와 설정 방법을 안내한다."""
    return discord.Embed(title="🎙️ 임시 음성채팅방",description=f"소유자: <@{owner}>\n소유자는 아래 버튼에서 방 제목과 최대 참여 인원을 변경할 수 있습니다.\n인원 제한 0은 제한 없음입니다. 사용자가 모두 나가면 방이 삭제됩니다.",color=0x9B59B6)
