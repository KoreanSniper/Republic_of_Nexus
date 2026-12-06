"""실제 Discord·토큰·외부 음성 서비스를 사용하지 않는 ORBIT 회귀 검사다."""

import array
import asyncio
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import discord

from orbit.audio import FRAME, Mixer, SILENCE
from orbit.bot import OrbitBot
from orbit.commands import OrbitCommands
from orbit.engine import Engine, Session
from orbit.media import Media, run_media
from orbit.radio import Radio, news_script
from orbit.store import KST, Store
from orbit.views import MusicPanel, RoomPanel, SoundPanel, TTSSettings


class PCM(discord.AudioSource):
    """외부 프로세스 없이 일정한 PCM 프레임을 반환한다."""

    def __init__(self, value=1000, frames=10):
        """테스트 샘플과 재생 가능한 프레임 수를 보관한다."""
        self.value,self.left,self.cleaned = value,frames,False

    def read(self):
        """남은 프레임을 20ms씩 반환한다."""
        if self.left==0:
            return b""
        self.left -= 1
        return array.array("h",[self.value]*(FRAME//2)).tobytes()

    def cleanup(self):
        """테스트 소스가 정리되었는지 기록한다."""
        self.cleaned = True


class OrbitTests(unittest.IsolatedAsyncioTestCase):
    """임시 ORBIT DB와 가짜 음성 연결로 주요 기능을 검증한다."""

    async def asyncSetUp(self):
        """독립 저장소·미디어·봇과 실제 연결 없는 테스트 서버를 준비한다."""
        self.temporary = tempfile.TemporaryDirectory(prefix="orbit-test-")
        self.root = Path(self.temporary.name)
        self.store = Store(self.root/"orbit.db")
        self.media = Media(self.root/"media")
        self.radio = Radio(self.store,self.media,self.root/"radio",self.root/"nexus.db")
        self.bot = OrbitBot({"guild_id":99,"temp_channel_id":500,"anthem_path":str(self.root/"anthem.mp3")},self.store,self.media,self.radio)
        self.guild = SimpleNamespace(id=99,owner_id=1,voice_client=None,me=SimpleNamespace(),filesize_limit=10000000)
        self.channel = SimpleNamespace(id=88,guild=self.guild,user_limit=0,members=[],permissions_for=lambda member:SimpleNamespace(connect=True,speak=True,view_channel=True))
        self.member = Mock(spec=discord.Member)
        self.member.id,self.member.bot,self.member.guild = 101,False,self.guild
        self.member.voice = SimpleNamespace(channel=self.channel)
        self.member.guild_permissions = SimpleNamespace(administrator=False)
        self.voice = SimpleNamespace(channel=self.channel,play=Mock(),is_connected=Mock(return_value=True),disconnect=AsyncMock())
        self.channel.connect = AsyncMock(return_value=self.voice)
        self.interaction = SimpleNamespace(guild_id=99,guild=self.guild,user=self.member,
            response=SimpleNamespace(defer=AsyncMock(),send_message=AsyncMock(),send_modal=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))

    async def asyncTearDown(self):
        """가짜 음성 연결과 임시 파일만 정리한다."""
        await self.bot.close()
        self.temporary.cleanup()

    def track(self, guild_id=99, title="검사 음악"):
        """임시 오디오 경로를 등록하고 대기열 식별자를 반환한다."""
        path = self.root/"sample.mp3"
        path.write_bytes(b"test")
        return self.store.add_track(guild_id,title,path,100)

    async def test_commands_and_persistent_components(self):
        """명령어가 지정 서버에만 등록되고 모든 영구 버튼이 유효한지 확인한다."""
        self.bot.tree.sync = AsyncMock()
        with patch("discord.http.HTTPClient.request",new=AsyncMock(side_effect=AssertionError("실제 API 금지"))):
            await self.bot.setup_hook()
        commands = self.bot.tree.get_commands(guild=self.bot.target_guild)
        self.assertEqual({command.name for command in commands},{"음악","tts","사운드보드","라디오","국가","orbit초대","orbit추방"})
        self.assertEqual(len(self.bot.tree.get_commands()),0)
        music = next(command for command in commands if command.name=="음악")
        self.assertEqual({command.name for command in music.commands},{"대시보드","재생","정지","일시정지","반복","추가","셔플","대기열","삭제","플리"})
        self.assertTrue(MusicPanel(self.bot).is_persistent())
        self.assertTrue(RoomPanel(self.bot,88).is_persistent())
        self.assertTrue(SoundPanel(self.bot,101).is_persistent())
        self.assertEqual(len(TTSSettings(self.bot,101).children),5)

    async def test_mixer_simultaneous_pause_skip(self):
        """TTS와 효과음을 섞어도 음악 프레임이 유지되고 스킵이 독립적인지 확인한다."""
        mixer = Mixer()
        mixer.put("music",PCM(1000))
        mixer.put("tts",PCM(2000))
        mixer.put("tts",PCM(3000))
        mixer.put("sfx",PCM(1000))
        self.assertEqual(array.array("h",mixer.read())[0],2600)
        self.assertAlmostEqual(mixer.seconds("music"),0.02)
        mixer.skip("tts")
        self.assertEqual(array.array("h",mixer.read())[0],3250)
        mixer.pause("music",True)
        before = mixer.seconds("music")
        mixer.read()
        self.assertEqual(mixer.seconds("music"),before)
        mixer.pause("music",False)
        mixer.read()
        self.assertGreater(mixer.seconds("music"),before)
        mixer.cleanup()
        self.assertEqual(mixer.read(),b"")

    async def test_mixer_silence_clip_and_cleanup(self):
        """빈 연결의 무음·믹싱 범위 제한·소스 종료 정리를 검사한다."""
        mixer = Mixer()
        self.assertEqual(mixer.read(),SILENCE)
        completed = Mock()
        for lane in ("music","tts","radio"):
            mixer.put(lane,PCM(32000,1),completed)
        self.assertEqual(array.array("h",mixer.read())[0],32767)
        self.assertEqual(mixer.read(),SILENCE)
        self.assertEqual(completed.call_count,3)
        mixer.cleanup()

    async def test_connect_does_not_move_existing_bot(self):
        """서로 다른 음성채널 요청이 기존 연결을 종료하거나 옮기지 않는지 확인한다."""
        session = await self.bot.engine.connect(self.channel,self.member)
        self.assertIs(await self.bot.engine.connect(self.channel,self.member),session)
        other = SimpleNamespace(id=89,guild=self.guild,permissions_for=self.channel.permissions_for)
        with self.assertRaisesRegex(ValueError,"다른 음성채널"):
            await self.bot.engine.connect(other)
        self.voice.disconnect.assert_not_awaited()
        self.channel.connect.assert_awaited_once()

    async def test_music_pause_stop_queue_and_repeat(self):
        """재생·일시정지·정지의 대기열 보존과 반복 종류별 완료 동작을 확인한다."""
        first,second = self.track(),self.track(title="두 번째")
        session = await self.bot.engine.connect(self.channel,self.member)
        with patch.object(self.bot.engine,"source",side_effect=lambda track,offset=0:PCM()):
            await self.bot.engine.music(99,"play")
            session.mixer.read()
            await self.bot.engine.music(99,"pause")
            self.assertEqual(self.store.state(99)["status"],"paused")
            await self.bot.engine.music(99,"play")
            self.assertGreater(session.mixer.seconds("music"),0)
            await self.bot.engine.music(99,"stop")
            self.assertEqual(len(self.store.queue(99)),2)
            await self.bot.engine.music(99,"play")
            self.store.update_state(99,repeat_mode="current")
            session.mixer.clear("music")
            await self.bot.engine.finished(99,first,session.generation)
            self.assertEqual(session.music_id,first)
            self.store.update_state(99,repeat_mode="all")
            session.mixer.clear("music")
            await self.bot.engine.finished(99,first,session.generation)
            self.assertEqual([row["id"] for row in self.store.queue(99)],[second,first])
            self.store.update_state(99,repeat_mode="none")
            session.mixer.clear("music")
            await self.bot.engine.finished(99,second,session.generation)
            self.assertEqual([row["id"] for row in self.store.queue(99)],[first])

    async def test_tts_fifo_and_user_isolation(self):
        """TTS 요청 생성 순서·개인 설정·음악 위치 불변을 확인한다."""
        session = await self.bot.engine.connect(self.channel,self.member)
        requested = []
        async def speech(text, settings):
            """요청 도착 순서를 기록하고 가짜 음성 파일 정보를 반환한다."""
            requested.append((text,settings["voice"]))
            await asyncio.sleep(0)
            return {"path":"fake","title":text,"duration":1}
        session.mixer.put("music",PCM())
        with patch.object(self.media,"speech",side_effect=speech),patch.object(self.bot.engine,"source",side_effect=lambda track:PCM()):
            await asyncio.gather(self.bot.engine.tts(session,"하나",self.store.tts_settings(101)),self.bot.engine.tts(session,"둘",self.store.tts_settings(102)))
        self.assertEqual([text for text,_ in requested],["하나","둘"])
        self.assertEqual(len(session.mixer.lanes["tts"]),2)
        self.assertEqual(session.mixer.seconds("music"),0)
        settings = self.store.tts_settings(101)
        settings["voice"] = "different"
        with self.store.db:
            self.store.db.execute("INSERT INTO tts VALUES (?,?)", (101,json.dumps(settings)))
        self.assertNotEqual(self.store.tts_settings(101)["voice"],self.store.tts_settings(102)["voice"])

    async def test_add_requires_exactly_one_input(self):
        """음악 추가의 입력 없음·두 입력을 다운로드 전에 거부한다."""
        cog = OrbitCommands(self.bot)
        with patch.object(self.media,"attachment",new=AsyncMock()) as download:
            with self.assertRaises(ValueError):
                await cog.add.callback(cog,self.interaction,None,None)
            with self.assertRaises(ValueError):
                await cog.add.callback(cog,self.interaction,SimpleNamespace(),"https://youtu.be/test")
            download.assert_not_awaited()

    async def test_tts_registration_permissions(self):
        """채널 연결은 관리자 또는 소유자만 생성할 수 있는지 확인한다."""
        cog = OrbitCommands(self.bot)
        text = SimpleNamespace(id=44,guild=self.guild,mention="#chat",permissions_for=lambda member:SimpleNamespace(read_messages=True))
        voice = SimpleNamespace(id=88,guild=self.guild,mention="#voice")
        with self.assertRaisesRegex(ValueError,"관리자"):
            await cog.register.callback(cog,self.interaction,text,voice)
        self.member.guild_permissions.administrator = True
        await cog.register.callback(cog,self.interaction,text,voice)
        self.assertEqual(self.store.rows("SELECT * FROM tts_links")[0]["voice_id"],88)

    async def test_kick_limited_channel_and_voice_requirement(self):
        """인원 제한 방 추방 금지와 음성 미참가 안내를 검사한다."""
        cog = OrbitCommands(self.bot)
        await self.bot.engine.connect(self.channel,self.member)
        self.channel.user_limit = 5
        with self.assertRaisesRegex(ValueError,"인원 제한"):
            await cog.kick.callback(cog,self.interaction)
        self.voice.disconnect.assert_not_awaited()
        self.member.voice = None
        with self.assertRaisesRegex(ValueError,"먼저 음성채널"):
            await self.bot.join_user(self.interaction)

    async def test_voice_time_boundaries_moves_and_restart(self):
        """한국 자정·월요일·월 경계와 재시작 중 오프라인 미산입을 확인한다."""
        start = datetime(2026,11,30,23,59,tzinfo=KST).timestamp()
        self.store.voice_change(99,101,88,start)
        self.store.voice_change(99,101,89,start+90)
        self.store.voice_change(99,101,None,start+180)
        self.assertEqual(self.store.usage(99,101,"day",start+180),120)
        self.assertEqual(self.store.usage(99,101,"month",start+180),120)
        self.assertEqual(self.store.usage(99,101,"week",start+180),180)
        self.assertEqual(self.store.usage(99,101,"all",start+180),180)
        self.store.voice_change(99,101,88,start+200)
        self.store.voice_change(99,101,88,start+210)
        with self.store.db:
            self.store.db.execute("UPDATE voice_sessions SET seen=?", (start+210,))
        path = self.root/"restart.db"
        backup = sqlite3.connect(path)
        self.store.db.backup(backup)
        backup.close()
        restored = Store(path)
        try:
            self.assertEqual(restored.usage(99,101,"all",start+10000),190)
        finally:
            restored.close(start+10000)

    async def test_sound_pages_owners_and_persistence(self):
        """사용자별 효과음이 다섯 개씩 표시되고 등록 모달이 생성되는지 확인한다."""
        with self.store.db:
            for index in range(7):
                self.store.db.execute("INSERT INTO sounds(user_id,name,path,duration) VALUES (101,?,'fake',1)", (f"소리 {index}",))
        first,second = SoundPanel(self.bot,101),SoundPanel(self.bot,101,1)
        self.assertEqual(len([item for item in first.children if item.row==0]),5)
        self.assertEqual(len([item for item in second.children if item.row==0]),2)
        self.assertFalse([item for item in SoundPanel(self.bot,102).children if item.row==0])
        self.member.id = 102
        with self.assertRaises(ValueError):
            await first.require_owner(self.interaction)
        from orbit.views import SoundUpload
        self.assertEqual(len(SoundUpload(self.bot,101).children),2)

    async def test_radio_absolute_clock_and_news_priority(self):
        """테마 없는 공용 시간표·동일 청취 위치·21시 뉴스 우선순위를 검사한다."""
        start = datetime(2026,12,4,20,0,tzinfo=KST).timestamp()
        playlist=[{"id":1,"path":"one","duration":60,"title":"곡 1"},
                  {"id":2,"path":"two","duration":90,"title":"곡 2"}]
        with self.store.db:
            self.store.db.execute("INSERT INTO radio_programs VALUES(?,?,?)",(99,start,json.dumps(playlist)))
        current = self.radio.current(start+125,99)
        self.assertEqual(current["offset"],65)
        self.assertEqual(current["path"],"two")
        self.assertEqual(current,self.radio.current(start+125,99))
        self.assertIsNone(self.radio.current(start+125,100))
        with self.store.db:
            self.store.db.execute("INSERT INTO news(day,path,duration,status) VALUES ('2026-12-04','news',120,'ready')")
        self.assertEqual(self.radio.current(start+3600+30,99)["offset"],30)
        self.assertEqual(self.radio.current(start+3600+30,99)["path"],"news")
        self.assertEqual(self.radio.current(start+3600+125,99)["path"],"two")
        self.assertEqual(self.radio.current(start+3600+125,99)["offset"],65)

    async def test_news_reads_only_published_public_data(self):
        """Nexus DB를 읽기 전용으로 사용하고 미게시·다음 날 기사를 제외한다."""
        path = self.root/"nexus.db"
        stamp = datetime(2026,12,4,21,0,tzinfo=KST).timestamp()
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE regional_punishment_news(id INTEGER,department_id INTEGER,payload TEXT,delivered_at INTEGER,suppressed INTEGER)")
            payload = json.dumps({"kind":"warn","source":"automatic","article_type":"punishment","at":stamp})
            db.executemany("INSERT INTO regional_punishment_news VALUES (?,1,?,?,0)", [(1,payload,stamp-100),(2,payload,None),(3,payload,stamp+100)])
            db.commit()
        before = path.read_bytes()
        script = news_script(path,stamp)
        self.assertEqual(script.count("Nexus 시민"),1)
        self.assertNotIn("다음 소식",script)
        self.assertEqual(path.read_bytes(),before)

    async def test_media_validation_and_tts_configuration(self):
        """지원하지 않는 링크·첨부·음성 설정을 외부 호출 전에 거부한다."""
        with self.assertRaises(ValueError):
            await self.media.youtube("https://127.0.0.1/music.mp3")
        with self.assertRaises(ValueError):
            await self.media.attachment(SimpleNamespace(filename="x.exe",size=1))
        settings = self.store.tts_settings(101)
        settings["rate"] = "+999%"
        with self.assertRaises(ValueError):
            await self.media.validate_tts(settings)
        settings["rate"] = "+0%"
        with patch.object(self.media,"voices",new=AsyncMock(return_value=[{"ShortName":"ko-KR-SunHiNeural","Gender":"Female","Locale":"ko-KR"}])):
            await self.media.validate_tts(settings)
            settings["gender"] = "Male"
            with self.assertRaises(ValueError):
                await self.media.validate_tts(settings)

    async def test_real_ffmpeg_mixing_and_playlist_limit(self):
        """실제 FFmpeg로 생성한 음원의 길이·합치기·업로드 한도와 디코딩을 확인한다."""
        path = self.root/"tone.mp3"
        await asyncio.to_thread(run_media,["ffmpeg","-v","error","-y","-f","lavfi","-i","sine=frequency=440:duration=0.15",str(path)])
        length = await asyncio.to_thread(self.media.duration,path)
        self.assertGreater(length,0)
        output = self.root/"combined.mp3"
        tracks = [{"path":str(path)}]*2
        await asyncio.to_thread(self.media.combine,tracks,output,1000000)
        self.assertGreater(self.media.duration(output),length)
        with self.assertRaisesRegex(ValueError,"용량 제한"):
            await asyncio.to_thread(self.media.combine,tracks,output,1)
        self.assertFalse(output.exists())
        source = self.bot.engine.source({"path":str(path)})
        try:
            mixer = Mixer()
            mixer.put("music",source)
            decoded = mixer.read()
            self.assertEqual(len(decoded),FRAME)
            self.assertTrue(any(array.array("h",decoded)))
        finally:
            mixer.cleanup()

    async def test_runtime_and_launcher_separation(self):
        """환경 파일 없이 설정 파싱과 두 프로젝트 코드 감시 범위 분리를 검사한다."""
        from orbit_main import runtime_config
        from launcher import source_snapshot
        config = runtime_config({"NEXUS_GUILD_ID":"99","ORBIT_TEMP_VOICE_CHANNEL_ID":"500"})
        self.assertEqual((config["guild_id"],config["temp_channel_id"]),(99,500))
        self.assertTrue(config["database"].endswith("orbit.db"))
        with self.assertRaises(ValueError):
            runtime_config({"NEXUS_GUILD_ID":"99","ORBIT_TEMP_VOICE_CHANNEL_ID":"invalid"})
        nexus,orbit = source_snapshot(),source_snapshot(project="ORBIT")
        self.assertNotIn("orbit/bot.py",nexus)
        self.assertIn("orbit/bot.py",orbit)
        self.assertNotIn("main.py",orbit)

    async def test_temporary_room_creation_owner_and_cleanup(self):
        """생성 채널 입장 시 같은 카테고리 방·소유자 저장·이동·빈 방 삭제를 확인한다."""
        generator = SimpleNamespace(id=500,category=SimpleNamespace(id=400),overwrites={})
        room = Mock(spec=discord.VoiceChannel)
        room.id,room.guild,room.members = 501,self.guild,[self.member]
        room.delete = AsyncMock()
        self.guild.create_voice_channel = AsyncMock(return_value=room)
        self.guild.get_channel = lambda ident: room if ident==501 else None
        self.member.display_name = "테스트 시민"
        self.member.voice = SimpleNamespace(channel=generator)
        self.member.move_to = AsyncMock()
        with patch.object(self.bot,"room_message",new=AsyncMock()) as panel:
            await self.bot.on_voice_state_update(self.member,SimpleNamespace(channel=None),SimpleNamespace(channel=generator))
            self.assertEqual(self.store.rows("SELECT * FROM rooms")[0]["owner_id"],101)
            self.assertEqual(self.guild.create_voice_channel.call_args.kwargs["category"],generator.category)
            self.member.move_to.assert_awaited_once()
            panel.assert_awaited_once()
            self.assertIs(self.bot.owned_room(self.interaction,501),room)
            self.member.id = 102
            with self.assertRaises(ValueError):
                self.bot.owned_room(self.interaction,501)
            room.members = []
            await self.bot.clean_room(room)
            room.delete.assert_awaited_once()
            self.assertFalse(self.store.rows("SELECT * FROM rooms"))

    async def test_temporary_room_restart_and_unlimited_setting(self):
        """재시작 시 빈 방 정리·사용 중 방 버튼 복구·인원 제한 0 설정을 확인한다."""
        from orbit.views import RoomSettings
        empty = Mock(spec=discord.VoiceChannel)
        empty.id,empty.guild,empty.members,empty.delete = 501,self.guild,[],AsyncMock()
        active = Mock(spec=discord.VoiceChannel)
        active.id,active.guild,active.members = 502,self.guild,[self.member]
        active.name,active.user_limit,active.edit = "현재 방",5,AsyncMock()
        self.guild.get_channel = lambda ident:{501:empty,502:active}.get(ident)
        with self.store.db:
            self.store.db.executemany("INSERT INTO rooms(channel_id,guild_id,owner_id) VALUES (?,99,101)",[(501,),(502,)])
        with patch.object(self.bot,"room_message",new=AsyncMock()) as panel:
            await self.bot.recover_rooms(self.guild)
            empty.delete.assert_awaited_once()
            panel.assert_awaited_once()
        modal = RoomSettings(self.bot,active)
        modal.limit._value = "0"
        await modal.on_submit(self.interaction)
        self.assertEqual(active.edit.call_args.kwargs["user_limit"],0)

    async def test_empty_channel_autoleave_and_bot_stats_exclusion(self):
        """사람이 없는 채널에서 퇴장하며 봇 계정의 통계는 만들지 않는다."""
        await self.bot.engine.connect(self.channel,self.member)
        self.channel.members = [SimpleNamespace(bot=True)]
        self.member.voice = None
        await self.bot.on_voice_state_update(self.member,SimpleNamespace(channel=self.channel),SimpleNamespace(channel=None))
        self.voice.disconnect.assert_awaited_once()
        self.assertFalse(self.bot.engine.sessions)
        self.member.bot = True
        await self.bot.on_voice_state_update(self.member,SimpleNamespace(channel=None),SimpleNamespace(channel=self.channel))
        self.assertFalse(self.store.rows("SELECT * FROM voice_sessions"))

    async def test_auto_tts_ignores_bots_and_uses_author_settings(self):
        """자동 읽기는 봇을 무시하고 실제 작성자의 설정만 사용한다."""
        voice = Mock(spec=discord.VoiceChannel)
        voice.members = [self.member]
        self.guild.get_channel = lambda ident:voice
        with self.store.db:
            self.store.db.execute("INSERT INTO tts_links VALUES (99,44,88)")
        message = SimpleNamespace(author=self.member,guild=self.guild,channel=SimpleNamespace(id=44,send=AsyncMock()),content="안녕하세요")
        with patch.object(self.bot.engine,"connect",new=AsyncMock(return_value=SimpleNamespace())) as connect,patch.object(self.bot.engine,"tts",new=AsyncMock()) as speak:
            self.member.bot = True
            await self.bot.on_message(message)
            speak.assert_not_awaited()
            self.member.bot = False
            await self.bot.on_message(message)
            self.assertEqual(speak.call_args.args[2],self.store.tts_settings(101))
            speak.assert_awaited_once()

    async def test_news_preparation_once_and_no_invented_script(self):
        """21시 뉴스는 한 번 생성하고 재시작에 사용할 원본 대본을 그대로 저장한다."""
        stamp = datetime(2026,12,4,21,0,tzinfo=KST).timestamp()
        async def speech(text, settings):
            """외부 호출 없이 대본 그대로 오디오 정보를 반환한다."""
            return {"path":"fake","duration":20,"title":text}
        with patch("orbit.radio.news_script",return_value="원본 기사 문장") as script,patch.object(self.media,"speech",side_effect=speech) as tts,patch.object(self.media,"combine",return_value=self.root/"news.mp3"),patch.object(self.media,"duration",return_value=20):
            await self.radio.prepare_news(stamp)
            await self.radio.prepare_news(stamp+5)
            script.assert_called_once()
            tts.assert_awaited_once()
            self.assertEqual(self.store.rows("SELECT * FROM news")[0]["script"],"원본 기사 문장")

    async def test_disconnect_does_not_guess_offline_voice_time(self):
        """게이트웨이 연결이 끊기면 마지막 관측 시각까지만 통계를 보존한다."""
        self.store.voice_change(99,101,88,1000)
        self.store.voice_change(99,101,88,1005)
        await self.bot.on_disconnect()
        self.assertFalse(self.store.rows("SELECT * FROM voice_sessions"))
        self.assertEqual(self.store.usage(99,101,"all",2000),5)

    async def test_concurrent_shutdown_is_idempotent(self):
        """런처 종료와 클라이언트 종료가 겹쳐도 DB를 한 번만 닫는다."""
        await asyncio.gather(self.bot.close(),self.bot.close())
        self.assertTrue(self.bot.store_closed)

    async def test_regional_generator_configuration(self):
        """지역별 생성 채널을 읽고 빈 값·중복·잘못된 ID를 검사한다."""
        from orbit_main import runtime_config
        config = runtime_config({"NEXUS_GUILD_ID":"99","ORBIT_TEMP_VOICE_CHANNEL_1_ID":"500",
                                 "ORBIT_TEMP_VOICE_CHANNEL_2_ID":"600","ORBIT_TEMP_VOICE_CHANNEL_10_ID":"700",
                                 "ORBIT_TEMP_VOICE_CHANNEL_11_ID":""})
        self.assertEqual(config["temp_channel_ids"],{1:500,2:600,10:700})
        self.assertIsNone(config["temp_channel_id"])
        for values in ({"ORBIT_TEMP_VOICE_CHANNEL_1_ID":"wrong"},
                       {"ORBIT_TEMP_VOICE_CHANNEL_1_ID":"500","ORBIT_TEMP_VOICE_CHANNEL_2_ID":"500"}):
            with self.assertRaises(ValueError):
                runtime_config({"NEXUS_GUILD_ID":"99",**values})

    async def test_regional_rooms_use_the_entered_category(self):
        """두 지역 생성 채널 각각의 카테고리에 방을 만들고 미등록 채널은 무시한다."""
        self.bot.temp_channel_ids = {500,600}
        self.member.display_name = "테스트 시민"
        self.member.move_to = AsyncMock()
        self.guild.create_voice_channel = AsyncMock()
        with patch.object(self.bot,"room_message",new=AsyncMock()):
            for index,channel_id in enumerate((500,600)):
                generator = SimpleNamespace(id=channel_id,category=SimpleNamespace(id=400+index),overwrites={})
                room = SimpleNamespace(id=800+index,guild=self.guild,members=[self.member])
                self.guild.create_voice_channel.return_value = room
                self.member.voice = SimpleNamespace(channel=generator)
                await self.bot.on_voice_state_update(self.member,SimpleNamespace(channel=None),SimpleNamespace(channel=generator))
                self.assertIs(self.guild.create_voice_channel.call_args.kwargs["category"],generator.category)
                self.assertIs(self.member.move_to.call_args.args[0],room)
            unregistered = SimpleNamespace(id=999)
            self.member.voice = SimpleNamespace(channel=unregistered)
            await self.bot.on_voice_state_update(self.member,SimpleNamespace(channel=None),SimpleNamespace(channel=unregistered))
        self.assertEqual(self.guild.create_voice_channel.await_count,2)
        self.assertEqual(len(self.store.rows("SELECT * FROM rooms")),2)

    async def test_decoder_failure_preserves_queue(self):
        """실패 콜백은 정상 종료를 호출하지 않으며 현재 곡과 대기열을 보존한다."""
        first = self.track()
        session = await self.bot.engine.connect(self.channel,self.member)
        source = PCM()
        source.read = Mock(side_effect=OSError("검사 오류"))
        done,failed = Mock(),Mock()
        mixer = Mixer()
        mixer.put("music",source,done,failed)
        with self.assertLogs("orbit.audio",level="ERROR"):
            self.assertEqual(mixer.read(),SILENCE)
        done.assert_not_called()
        failed.assert_called_once()
        session.music_id,session.generation = first,3
        self.store.update_state(99,status="playing",current_id=first)
        with self.assertLogs("orbit.engine",level="ERROR"):
            await self.bot.engine.failed(99,first,3,"디코딩 실패")
        self.assertEqual(self.store.state(99)["status"],"paused")
        self.assertEqual([row["id"] for row in self.store.queue(99)],[first])
        mixer.cleanup()

    async def test_decoder_error_capture_and_signal(self):
        """실제 잘못된 파일의 FFmpeg 오류와 정상 PCM 신호를 구분한다."""
        from orbit.audio import DiagnosticPCM
        invalid = self.root/"broken.mp3"
        invalid.write_bytes(b"not audio")
        source = DiagnosticPCM(str(invalid),"ffmpeg")
        try:
            with self.assertLogs("orbit.audio",level="ERROR"):
                self.assertEqual(source.read(),b"")
            self.assertIn("디코딩 종료 코드",source.decode_error)
        finally:
            source.cleanup()
        path = self.root/"signal.mp3"
        await asyncio.to_thread(run_media,["ffmpeg","-v","error","-y","-f","lavfi","-i","sine=frequency=440:duration=0.1",str(path)])
        source = DiagnosticPCM(str(path),"ffmpeg")
        try:
            with self.assertLogs("orbit.audio",level="INFO"):
                self.assertTrue(source.read())
            self.assertTrue(source.signal_reported)
            source.cleanup()
            self.assertIsNone(source.decode_error)
        finally:
            source.cleanup()

    async def test_closed_output_is_recovered_without_voice_move(self):
        """출력 스레드가 종료되어도 같은 연결에서 새 믹서를 연결한다."""
        original = await self.bot.engine.connect(self.channel,self.member)
        original.mixer.cleanup()
        restored = await self.bot.engine.connect(self.channel,self.member)
        self.assertIsNot(original,restored)
        self.assertFalse(restored.mixer.closed)
        self.assertIs(restored.voice,self.voice)
        self.voice.disconnect.assert_not_awaited()

    async def test_disconnect_reason_is_logged(self):
        """자동 퇴장과 명령 종료의 원인이 로그에 남는지 확인한다."""
        await self.bot.engine.connect(self.channel,self.member)
        with self.assertLogs("orbit.engine",level="INFO") as captured:
            await self.bot.engine.disconnect(99,reason="테스트 퇴장 사유")
        self.assertIn("테스트 퇴장 사유"," ".join(captured.output))

    async def test_music_volume_only_affects_music(self):
        """음악을 음소거·절반으로 바꿔도 TTS와 재생 위치는 독립적으로 진행한다."""
        mixer = Mixer()
        mixer.put("music",PCM(1000))
        mixer.put("tts",PCM(2000))
        mixer.set_volume("music",0)
        self.assertEqual(array.array("h",mixer.read())[0],1300)
        self.assertAlmostEqual(mixer.seconds("music"),0.02)
        mixer.set_volume("music",50)
        self.assertEqual(array.array("h",mixer.read())[0],1625)
        mixer.clear("music")
        mixer.put("music",PCM(1000))
        self.assertEqual(array.array("h",mixer.read())[0],1625)
        mixer.cleanup()

    async def test_music_volume_saved_and_restored(self):
        """서버별 음량이 분리되고 재연결·저장소 복구 뒤에도 유지된다."""
        await self.bot.engine.set_music_volume(99,35)
        self.assertEqual(self.store.state(100)["volume"],100)
        session = await self.bot.engine.connect(self.channel,self.member)
        self.assertEqual(session.mixer.volumes["music"],0.35)
        await self.bot.engine.set_music_volume(99,80)
        self.assertEqual(session.mixer.volumes["music"],0.8)
        await self.bot.engine.disconnect(99)
        session = await self.bot.engine.connect(self.channel,self.member)
        self.assertEqual(session.mixer.volumes["music"],0.8)
        path = self.root/"volume-backup.db"
        backup = sqlite3.connect(path)
        self.store.db.backup(backup)
        backup.close()
        restored = Store(path)
        try:
            self.assertEqual(restored.state(99)["volume"],80)
        finally:
            restored.close(0)

    async def test_music_volume_modal_validation_and_same_channel(self):
        """음량 모달의 범위 검사·다른 음성채널 거부·대시보드 갱신을 확인한다."""
        from orbit.views import MusicVolume
        await self.bot.engine.connect(self.channel,self.member)
        modal = MusicVolume(self.bot,99)
        with patch.object(self.bot,"refresh_music",new=AsyncMock()) as refresh:
            for value in ("-1","101","abc",""):
                modal.percent._value = value
                with self.assertRaises(ValueError):
                    await modal.on_submit(self.interaction)
            self.assertEqual(self.store.state(99)["volume"],100)
            modal.percent._value = "25"
            await modal.on_submit(self.interaction)
            self.assertEqual(self.store.state(99)["volume"],25)
            refresh.assert_awaited_once_with(99)
            self.member.voice = SimpleNamespace(channel=SimpleNamespace(id=77))
            with self.assertRaises(ValueError):
                await modal.on_submit(self.interaction)
        for value in (-1,101,True,0.5):
            with self.assertRaises(ValueError):
                self.store.update_state(99,volume=value)

    async def test_music_volume_legacy_schema_migration(self):
        """기존 음악 상태를 유지하면서 볼륨 기본값 열만 추가한다."""
        path = self.root/"old-volume.db"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE state(guild_id INTEGER PRIMARY KEY,status TEXT NOT NULL DEFAULT 'stopped',repeat_mode TEXT NOT NULL DEFAULT 'none',offset REAL NOT NULL DEFAULT 0,current_id INTEGER)")
            db.execute("INSERT INTO state VALUES (99,'paused','all',12.5,123)")
            db.commit()
        migrated = Store(path)
        try:
            state = migrated.state(99)
            self.assertEqual((state["volume"],state["offset"],state["current_id"],state["repeat_mode"]),(100,12.5,123,"all"))
        finally:
            migrated.close(0)

    async def test_identical_panel_updates_are_coalesced(self):
        """동일한 대시보드의 겹친 갱신·정지 중 반복 갱신은 PATCH 한 번으로 처리한다."""
        message = SimpleNamespace(edit=AsyncMock())
        channel = SimpleNamespace(get_partial_message=Mock(return_value=message))
        guild = SimpleNamespace(get_channel=lambda ident:channel)
        row = {"guild_id":99,"channel_id":88,"message_id":777}
        with patch.object(self.bot,"get_guild",return_value=guild):
            embed = self.bot.music_embed(99)
            await asyncio.gather(self.bot.edit_panel(row,embed,MusicPanel(self.bot)),self.bot.edit_panel(row,embed,MusicPanel(self.bot)))
            message.edit.assert_awaited_once()
            await self.bot.edit_panel(row,embed,MusicPanel(self.bot))
            message.edit.assert_awaited_once()
            embed.description = "다음 상태"
            await self.bot.edit_panel(row,embed,MusicPanel(self.bot))
            self.assertEqual(message.edit.await_count,2)

    async def test_room_panel_not_refetched_until_deleted(self):
        """확인된 임시 방 패널은 매 분 다시 GET 하지 않고 삭제 시에만 복구한다."""
        channel = SimpleNamespace(id=88,fetch_message=AsyncMock(),send=AsyncMock())
        row = {"message_id":777,"owner_id":101}
        self.bot.room_panels[88] = (777,101)
        await self.bot.room_message(channel,row)
        channel.fetch_message.assert_not_awaited()
        await self.bot.on_raw_message_delete(SimpleNamespace(guild_id=99,channel_id=88,message_id=777))
        self.assertNotIn(88,self.bot.room_panels)

    async def test_music_registers_only_after_first_pcm_frame(self):
        """추가·재생 예약만으로 등록하지 않고 실제 첫 프레임에서 한 번 등록한다."""
        self.track()
        session=await self.bot.engine.connect(self.channel,self.member)
        with patch.object(self.bot.engine,"source",return_value=PCM(1000,frames=10)):
            await self.bot.engine.music(99,"play")
        self.assertEqual(self.store.rows("SELECT * FROM radio_tracks"),[])
        session.mixer.read()
        await asyncio.sleep(0)
        await asyncio.gather(*self.bot.engine.registration_tasks)
        rows=self.store.rows("SELECT * FROM radio_tracks")
        self.assertEqual(len(rows),1)
        self.assertTrue(Path(rows[0]["path"]).is_file())
        session.mixer.read()
        await asyncio.sleep(0)
        self.assertEqual(len(self.store.rows("SELECT * FROM radio_tracks")),1)

    async def test_radio_deduplicates_and_survives_original_removal(self):
        """같은 파일 내용의 다른 이름을 중복 등록하지 않고 공용 복사본을 보존한다."""
        first=self.root/"first.mp3"
        second=self.root/"second.mp3"
        first.write_bytes(b"identical test audio")
        second.write_bytes(first.read_bytes())
        with patch("orbit.radio.time.time",return_value=100):
            await self.radio.register(99,{"path":str(first),"title":"곡 1","duration":100})
            await self.radio.register(99,{"path":str(second),"title":"다른 제목","duration":100})
        first.unlink()
        second.unlink()
        self.assertEqual(len(self.store.rows("SELECT * FROM radio_tracks")),1)
        current=self.radio.current(125,99)
        self.assertEqual(current["offset"],25)
        self.assertTrue(Path(current["path"]).is_file())
        restored=Radio(self.store,self.media,self.root/"radio",self.root/"nexus.db")
        self.assertEqual(current,restored.current(125,99))

    async def test_new_radio_song_waits_until_next_cycle(self):
        """새 음악 등록이 현재 방송 위치를 바꾸지 않고 다음 순환에 반영된다."""
        first=self.root/"first.mp3"
        second=self.root/"second.mp3"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        with patch("orbit.radio.time.time",return_value=100):
            await self.radio.register(99,{"path":str(first),"title":"곡 1","duration":100})
        before=self.radio.current(110,99)
        with patch("orbit.radio.time.time",return_value=110):
            await self.radio.register(99,{"path":str(second),"title":"곡 2","duration":70})
            await self.radio.load()
        self.assertEqual(before,self.radio.current(110,99))
        self.assertEqual(self.radio.current(310,99)["title"],"곡 2")
        self.assertEqual(self.radio.current(310,99)["offset"],10)
        self.assertEqual(len(self.store.rows("SELECT * FROM radio_programs")),2)

    async def test_source_failure_before_first_frame_does_not_register(self):
        """첫 프레임도 못 읽은 소스는 라디오 등록 콜백을 실행하지 않는다."""
        from orbit.audio import StartedPCM
        callback=Mock()
        source=StartedPCM(PCM(0,frames=0),callback)
        self.assertEqual(source.read(),b"")
        callback.assert_not_called()
        source.cleanup()
