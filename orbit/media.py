"""MP3·YouTube·TTS를 검증된 로컬 음성 파일로 준비한다."""

import asyncio
import hashlib
import json
import re
import subprocess
import uuid
from pathlib import Path
from urllib.parse import urlparse


def run_media(arguments):
    """셸 없이 미디어 명령을 실행하고 상세 외부 출력 대신 한국어 오류를 반환한다."""
    result = subprocess.run(arguments, capture_output=True, timeout=300,
                            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    if result.returncode:
        raise ValueError("오디오 파일을 처리하지 못했습니다. 파일 형식과 config.json의 ORBIT_FFMPEG_PATH·ORBIT_FFPROBE_PATH를 확인하세요.")
    return result.stdout


class Media:
    """미디어 캐시와 외부 음성 생성기를 경제 데이터와 분리한다."""

    def __init__(self, root, ffmpeg="ffmpeg", ffprobe="ffprobe"):
        """미디어 캐시 경로와 실행 파일 이름을 보관한다."""
        self.root = Path(root)
        self.root.mkdir(parents=True,exist_ok=True)
        self.ffmpeg,self.ffprobe = ffmpeg,ffprobe

    def duration(self, path):
        """파일에 실제 오디오 스트림과 유한한 재생 시간이 있는지 확인한다."""
        raw = run_media([self.ffprobe,"-v","error","-show_format","-show_streams","-of","json",str(path)])
        payload = json.loads(raw)
        seconds = float(payload.get("format",{}).get("duration",0))
        if not any(stream.get("codec_type")=="audio" for stream in payload.get("streams",[])) or not 0<seconds<86400:
            raise ValueError("재생 시간이 있는 하루 미만의 오디오 파일이 필요합니다.")
        return seconds

    async def attachment(self, attachment):
        """MP3 첨부를 임의 파일명으로 저장하고 실제 오디오인지 검사한다."""
        if not attachment.filename.lower().endswith(".mp3") or attachment.size>100*1024*1024:
            raise ValueError("100MB 이하 MP3 파일을 첨부하세요.")
        path = self.root / f"{uuid.uuid4().hex}.mp3"
        try:
            await attachment.save(path)
            return {"title":attachment.filename[:200],"path":str(path),"duration":await asyncio.to_thread(self.duration,path)}
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    async def youtube(self, url):
        """단일 YouTube 영상만 추출하고 MP3로 변환한다."""
        parsed = urlparse(url)
        if parsed.scheme!="https" or parsed.hostname not in {"youtube.com","www.youtube.com","m.youtube.com","youtu.be","music.youtube.com"}:
            raise ValueError("https 형식의 YouTube 영상 링크를 입력하세요.")
        return await asyncio.to_thread(self.download_youtube,url)

    def download_youtube(self, url):
        """yt-dlp의 재생목록·실시간 영상 다운로드를 제한하고 로컬 MP3를 반환한다."""
        import yt_dlp
        prefix = self.root / uuid.uuid4().hex
        options = {"format":"bestaudio/best","outtmpl":str(prefix)+".%(ext)s","noplaylist":True,
                   "quiet":True,"no_warnings":True,"socket_timeout":30,"retries":2,"max_filesize":100*1024*1024,
                   "js_runtimes":{"node":{}},
                   "ffmpeg_location":str(Path(self.ffmpeg).parent) if Path(self.ffmpeg).is_absolute() else None,
                   "postprocessors":[{"key":"FFmpegExtractAudio","preferredcodec":"mp3","preferredquality":"192"}]}
        try:
            with yt_dlp.YoutubeDL(options) as client:
                info = client.extract_info(url,download=False)
                if not info or info.get("is_live") or not 0<float(info.get("duration") or 0)<86400:
                    raise ValueError("실시간 방송과 재생 시간 없는 영상은 추가할 수 없습니다.")
                client.extract_info(url,download=True)
            path = prefix.with_suffix(".mp3")
            return {"title":str(info.get("title") or "YouTube 음악")[:200],"path":str(path),"duration":self.duration(path)}
        except Exception as error:
            for path in self.root.glob(prefix.name+".*"):
                path.unlink(missing_ok=True)
            raise ValueError("YouTube 음원을 가져오지 못했습니다. 링크·공개 상태·접근 제한을 확인하세요.") from error

    async def voices(self):
        """외부 제공자의 현재 지원 음성 목록을 조회한다."""
        import edge_tts
        return await edge_tts.list_voices()

    async def validate_tts(self, settings):
        """음성 이름·성별·언어의 일치와 속도·피치 지원 범위를 검사한다."""
        if settings["model"]!="edge":
            raise ValueError("현재 지원하는 음성 모델은 edge입니다.")
        if not re.fullmatch(r"[+-]\d{1,3}%",settings["rate"]) or not -90<=int(settings["rate"][:-1])<=100:
            raise ValueError("말하기 속도는 -90%부터 +100% 사이로 입력하세요.")
        if not re.fullmatch(r"[+-]\d{1,3}Hz",settings["pitch"]) or not -100<=int(settings["pitch"][:-2])<=100:
            raise ValueError("높낮이는 -100Hz부터 +100Hz 사이로 입력하세요.")
        voices = await self.voices()
        if not any(v["ShortName"]==settings["voice"] and v["Gender"].lower()==settings["gender"].lower() and v["Locale"].lower()==settings["language"].lower() for v in voices):
            raise ValueError("음성 이름·성별·언어가 지원 목록과 일치하지 않습니다. 예: ko-KR-SunHiNeural / Female / ko-KR")

    async def speech(self, text, settings):
        """사용자별 음성 설정으로 TTS를 생성하고 같은 입력은 캐시를 재사용한다."""
        import edge_tts
        if not text.strip() or len(text)>12000:
            raise ValueError("음성으로 읽을 메시지는 1~12000자여야 합니다.")
        key = hashlib.sha256(json.dumps([text,settings],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        path = self.root / f"tts-{key}.mp3"
        if not path.exists():
            temporary = self.root / f"{uuid.uuid4().hex}.mp3"
            try:
                await edge_tts.Communicate(text,settings["voice"],rate=settings["rate"],pitch=settings["pitch"]).save(str(temporary))
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        return {"title":"TTS","path":str(path),"duration":await asyncio.to_thread(self.duration,path)}

    def combine(self, tracks, output, limit):
        """대기열 순서대로 MP3를 합치고 Discord 업로드 한도를 초과하면 파일을 지운다."""
        if not tracks:
            raise ValueError("대기열이 비어 있습니다.")
        output = Path(output)
        listing = output.with_suffix(".txt")
        try:
            listing.write_text("\n".join("file '"+str(Path(row["path"]).resolve()).replace("\\","/").replace("'","'\\''")+"'" for row in tracks),encoding="utf-8")
            run_media([self.ffmpeg,"-v","error","-y","-f","concat","-safe","0","-i",str(listing),"-vn","-c:a","libmp3lame","-b:a","128k",str(output)])
            if output.stat().st_size>limit:
                raise ValueError("합친 MP3가 이 서버의 파일 업로드 용량 제한을 초과합니다.")
            return output
        except BaseException:
            output.unlink(missing_ok=True)
            raise
        finally:
            listing.unlink(missing_ok=True)
