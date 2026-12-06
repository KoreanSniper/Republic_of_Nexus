"""독립 음성 레인을 48kHz 스테레오 PCM으로 합성한다."""

import array
import logging
import subprocess
import tempfile
import threading
from collections import deque

import discord

FRAME = 3840
SILENCE = bytes(FRAME)
LOGGER = logging.getLogger(__name__)


class DiagnosticPCM(discord.FFmpegPCMAudio):
    """강제 정리와 실제 디코딩 실패를 구분하고 FFmpeg 오류 출력을 보관한다."""

    def __init__(self, path, executable, offset=0):
        """파이프 막힘 없이 오류를 수집하고 디코딩 종료 상태를 초기화한다."""
        self.decode_error = None
        self.process = None
        self.error_file = tempfile.TemporaryFile(mode="w+b")
        self.reported = False
        self.signal_reported = False
        try:
            super().__init__(path,executable=executable,stderr=self.error_file,
                             before_options=f"-ss {max(0,float(offset)):.3f}",options="-vn -loglevel error")
        except BaseException:
            self.error_file.close()
            raise

    def _spawn_process(self, args, **kwargs):
        """상위 구현의 숨김 프로세스를 사용하며 정리 전 종료 코드를 관측한다."""
        self.process = super()._spawn_process(args,**kwargs)
        return self.process

    def read(self):
        """자연스러운 EOF에서만 종료 코드를 확인하고 정상 재생 종료와 실패를 구분한다."""
        data = super().read()
        if data and not self.signal_reported:
            peak = max(map(abs,array.array("h",data)))
            if peak:
                self.signal_reported = True
                LOGGER.info("FFmpeg PCM 음성 신호 확인 · 최대 진폭 %s",peak)
        if not data and not self.reported:
            self.reported = True
            try:
                code = self.process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                code = self.process.poll()
            if code not in (0,None):
                self.error_file.seek(0)
                detail = self.error_file.read(4000).decode("utf-8",errors="replace").strip()
                self.decode_error = f"FFmpeg 디코딩 종료 코드 {code}: {detail[-600:] or '오류 출력 없음'}"
                LOGGER.error("%s",self.decode_error)
        return data

    def cleanup(self):
        """수동 정리의 강제 종료 코드를 디코딩 오류로 오인하지 않고 자원을 닫는다."""
        if self.process is not None:
            super().cleanup()
            if self.process.stdout is not None and not self.process.stdout.closed:
                self.process.stdout.close()
        if not self.error_file.closed:
            self.error_file.close()


class StartedPCM(discord.AudioSource):
    """첫 PCM 프레임을 실제로 읽은 경우에만 재생 시작 콜백을 실행한다."""

    def __init__(self, source, started):
        """원본 소스와 한 번 실행할 콜백을 보관한다."""
        self.source, self.started = source, started
        self.reported = False

    @property
    def decode_error(self):
        """원본 소스의 디코딩 오류를 믹서에 그대로 전달한다."""
        return getattr(self.source, "decode_error", None)

    def read(self):
        """실제 데이터가 없는 실패·EOF는 재생 시작으로 간주하지 않는다."""
        data = self.source.read()
        if data and not self.reported:
            self.reported = True
            self.started()
        return data

    def cleanup(self):
        """믹서 정리 시 원본 프로세스를 정리한다."""
        self.source.cleanup()

    def is_opus(self):
        """원본의 PCM 출력을 그대로 사용한다."""
        return False


class Mixer(discord.AudioSource):
    """음악·TTS·효과음·라디오·국가를 하나의 연결에서 독립 재생한다."""

    def __init__(self):
        """오디오 스레드와 이벤트 루프 사이의 레인 잠금과 재생 프레임 수를 만든다."""
        self.lock = threading.RLock()
        self.lanes = {}
        self.paused = set()
        self.frames = {}
        self.volumes = {}
        self.closed = False

    def set_volume(self, lane, percent):
        """다른 레인이나 재생 위치를 변경하지 않고 해당 레인의 음량만 조정한다."""
        if type(percent) is not int or not 0<=percent<=100:
            raise ValueError("음악 볼륨은 0~100 사이의 정수로 입력하세요.")
        with self.lock:
            self.volumes[lane] = percent/100

    def put(self, lane, source, done=None, failed=None):
        """레인 끝에 음성을 추가하며 다른 레인을 정지시키지 않는다."""
        with self.lock:
            self.lanes.setdefault(lane,deque()).append((source,done,failed))
            self.frames.setdefault(lane,0)

    def clear(self, lane):
        """지정 레인만 종료하고 콜백을 실행하지 않는다."""
        with self.lock:
            for source,_,_ in self.lanes.pop(lane,()):
                source.cleanup()
            self.paused.discard(lane)
            self.frames[lane] = 0

    def skip(self, lane):
        """지정 레인의 현재 음성 하나만 건너뛴다."""
        with self.lock:
            queue = self.lanes.get(lane)
            if not queue:
                return False
            source,done,_ = queue.popleft()
            source.cleanup()
            if done:
                done()
            return True

    def pause(self, lane, paused):
        """한 레인의 디코딩만 정지하거나 재개한다."""
        with self.lock:
            if paused:
                self.paused.add(lane)
            else:
                self.paused.discard(lane)

    def seconds(self, lane):
        """실제로 전송한 PCM 프레임에서 레인의 재생 시간을 계산한다."""
        with self.lock:
            return self.frames.get(lane,0)*0.02

    def active(self, lane):
        """현재 레인에 재생 또는 대기 음성이 있는지 확인한다."""
        with self.lock:
            return bool(self.lanes.get(lane))

    def read(self):
        """20ms 오디오 프레임을 합산하고 범위를 제한하며 빈 경우 무음을 보낸다."""
        with self.lock:
            if self.closed:
                return b""
            chunks = []
            gains = []
            for lane,queue in list(self.lanes.items()):
                if lane in self.paused or not queue:
                    continue
                source,done,failed = queue[0]
                error = None
                try:
                    data = source.read()
                except Exception as exception:
                    error = f"오디오 읽기 실패: {type(exception).__name__}"
                    data = b""
                if not data:
                    error = error or getattr(source,"decode_error",None)
                    queue.popleft()
                    source.cleanup()
                    if error:
                        LOGGER.error("레인 %s 재생 실패: %s",lane,error)
                        if failed:
                            failed(error)
                    elif done:
                        done()
                    continue
                self.frames[lane] = self.frames.get(lane,0)+1
                chunks.append(array.array("h",data[:FRAME].ljust(FRAME,b"\0")))
                gains.append(self.volumes.get(lane,1))
            if not chunks:
                return SILENCE
            return array.array("h", (max(-32768,min(32767,int(sum(sample*gain for sample,gain in zip(values,gains))*0.65))) for values in zip(*chunks))).tobytes()

    def is_opus(self):
        """디스코드가 최종 PCM만 Opus로 인코딩하도록 알린다."""
        return False

    def cleanup(self):
        """연결 종료 시 모든 하위 FFmpeg 프로세스를 정리한다."""
        with self.lock:
            self.closed = True
            for lane in list(self.lanes):
                self.clear(lane)
