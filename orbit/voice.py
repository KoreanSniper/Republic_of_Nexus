"""discord.py 2.7.1의 음성 연결을 davey 0.2 키 전환 규약에 연결한다."""

import asyncio
import logging
import struct
import time

import discord
from discord.gateway import DiscordVoiceWebSocket
from discord.utils import MISSING
from discord.voice_state import ConnectionFlowState, VoiceConnectionState

LOGGER = logging.getLogger(__name__)


class OrbitVoiceWebSocket(DiscordVoiceWebSocket):
    """ORBIT 연결에만 최신 DAVE 키 준비·실행 절차를 적용한다."""

    async def received_message(self, msg):
        """전환 준비를 실제 세션에 반영한 뒤 서버에 준비 완료를 알린다."""
        state = self._connection
        if msg["op"]!=self.DAVE_PREPARE_TRANSITION or state.dave_session is None:
            return await super().received_message(msg)
        self.seq_ack = msg.get("seq",self.seq_ack)
        data = msg["d"]
        ident,version = data["transition_id"],data["protocol_version"]
        state.dave_session.prepare_transition(ident,version)
        state.dave_pending_transitions[ident] = version
        if ident==0:
            await state._execute_transition(ident)
        else:
            await self.send_transition_ready(ident)
        await self._hook(self,msg)

    async def received_binary_message(self, msg):
        """커밋·웰컴 처리 후 키 전환을 준비하고 무시된 커밋은 승인하지 않는다."""
        state = self._connection
        if len(msg)<3 or msg[2] not in (self.MLS_ANNOUNCE_COMMIT_TRANSITION,self.MLS_WELCOME):
            return await super().received_binary_message(msg)
        self.seq_ack = struct.unpack_from(">H",msg,0)[0]
        if state.dave_session is None:
            return
        if len(msg)<5:
            raise ValueError("잘못된 DAVE 음성 제어 프레임입니다.")
        ident = struct.unpack_from(">H",msg,3)[0]
        step = "커밋 처리" if msg[2]==self.MLS_ANNOUNCE_COMMIT_TRANSITION else "웰컴 참가자 확인"
        try:
            if msg[2]==self.MLS_ANNOUNCE_COMMIT_TRANSITION:
                if not state.dave_session.process_commit(msg[5:]):
                    LOGGER.info("DAVE에서 무시한 커밋은 전환 승인 없이 건너뜁니다.")
                    return
            else:
                recognized = {state.user.id}
                recognized.update(state.voice_client.channel.voice_states)
                step = "웰컴 처리"
                state.dave_session.process_welcome(msg[5:],list(recognized))
            step = "키 전환 준비"
            state.dave_session.prepare_transition(ident,state.dave_protocol_version)
            if ident!=0:
                state.dave_pending_transitions[ident] = state.dave_protocol_version
                await self.send_transition_ready(ident)
            LOGGER.info("DAVE 키 전환 준비 완료 · 전환 %s",ident)
        except Exception as error:
            LOGGER.warning("DAVE 준비 실패 · 전환 %s · 단계 %s · 예외 %s",ident,step,type(error).__name__)
            await state._recover_from_invalid_commit(ident)


class OrbitVoiceState(VoiceConnectionState):
    """새 DAVE 세션의 실제 암호화 가능 상태를 사용한다."""

    @property
    def can_encrypt(self):
        """그룹 참가 여부가 아닌 현재 송신 키 준비 상태로 암호화를 허용한다."""
        return bool(self.dave_protocol_version and self.dave_session and self.dave_session.can_encrypt)

    async def _recover_from_invalid_commit(self, transition_id):
        """재협상 폭주를 막고 연결당 연속 세 번까지만 간격을 두고 복구를 시도한다."""
        now = time.monotonic()
        attempts = getattr(self,"_orbit_recovery_attempts",0)
        if attempts>=3 or now<getattr(self,"_orbit_recovery_next",0):
            return
        self._orbit_recovery_attempts = attempts+1
        self._orbit_recovery_next = now+2
        self.dave_pending_transitions.clear()
        LOGGER.warning("DAVE 세션 재협상 시도 %s/3",self._orbit_recovery_attempts)
        await super()._recover_from_invalid_commit(transition_id)

    async def _connect_websocket(self, resume):
        """공유 라이브러리를 패치하지 않고 ORBIT 전용 웹소켓을 만든다."""
        seq_ack = self.ws.seq_ack if self.ws is not MISSING else -1
        ws = await OrbitVoiceWebSocket.from_connection_state(self,resume=resume,hook=self.hook,seq_ack=seq_ack)
        self.state = ConnectionFlowState.websocket_connected
        return ws

    async def _execute_transition(self, transition_id):
        """실제 DAVE 송신·수신 키를 전환한 뒤 협상 버전을 갱신한다."""
        if transition_id not in self.dave_pending_transitions:
            LOGGER.debug("준비되지 않은 이전 DAVE 전환 건너뜀: %s",transition_id)
            return False
        version = self.dave_pending_transitions[transition_id]
        if self.dave_session and transition_id!=0:
            if not self.dave_session.execute_transition(transition_id):
                LOGGER.warning("DAVE 전환이 실행되지 않았습니다: %s",transition_id)
                return False
        self.dave_pending_transitions.pop(transition_id)
        old_version = self.dave_protocol_version
        self.dave_protocol_version = version
        if old_version!=version and version==0:
            self.dave_downgraded = True
        elif version>0:
            self.dave_downgraded = False
        if self.can_encrypt:
            self._orbit_recovery_attempts = 0
            self._orbit_recovery_next = 0
            LOGGER.info("DAVE 키 전환 실행 완료 · 버전 %s · 암호화 가능 True",version)
        else:
            LOGGER.info("DAVE 전환 처리 · 버전 %s · 송신 키 준비 대기",version)
        return True

    async def reinit_dave_session(self):
        """공식 재협상을 재사용하고 프로토콜 업그레이드 시 세션의 전환 상태를 맞춘다."""
        await super().reinit_dave_session()
        if self.dave_downgraded and self.dave_protocol_version>0 and self.dave_session:
            self.dave_session.set_passthrough_mode(True)


class OrbitVoiceClient(discord.VoiceClient):
    """준비되지 않은 DAVE 음성을 평문으로 보내지 않는 ORBIT 음성 연결이다."""

    def create_connection_state(self):
        """이 봇 연결에만 호환 상태 관리자를 부착한다."""
        return OrbitVoiceState(self)

    async def wait_security_ready(self, timeout=15):
        """암호화 키가 준비된 뒤에만 믹서를 시작하고 시간 초과는 명시적으로 실패시킨다."""
        async with asyncio.timeout(timeout):
            while self._connection.dave_protocol_version>0 and not self._connection.can_encrypt:
                if not self.is_connected():
                    raise ValueError("음성 연결이 종료되어 DAVE 키 교환을 완료하지 못했습니다.")
                await asyncio.sleep(0.05)
        LOGGER.info("DAVE 음성 송신 준비 완료 · 협상 버전 %s",self._connection.dave_protocol_version)

    def send_audio_packet(self, data, *, encode=True):
        """협상된 암호화 키가 없는 동안 오디오를 송신하지 않는다."""
        if self._connection.dave_protocol_version>0 and not self._connection.can_encrypt:
            return
        return super().send_audio_packet(data,encode=encode)
