"""실제 Discord 키·연결 없이 DAVE 0.2 전환 순서를 검사한다."""

import struct
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
import davey

from orbit.voice import OrbitVoiceClient, OrbitVoiceState, OrbitVoiceWebSocket
from discord.voice_state import VoiceConnectionState


class DaveTests(unittest.IsolatedAsyncioTestCase):
    """준비→승인→실행의 순서와 준비 전 오디오 송신 금지를 검증한다."""

    def setUp(self):
        """비밀키 없이 전환 메서드 호출을 기록하는 가짜 세션을 준비한다."""
        self.order = []
        self.session = SimpleNamespace(can_encrypt=False,ready=True,
            prepare_transition=Mock(side_effect=lambda *args:self.order.append("prepare")),
            execute_transition=Mock(side_effect=lambda *args:self.order.append("execute") or True),
            process_commit=Mock(return_value=True),process_welcome=Mock())
        self.state = OrbitVoiceState.__new__(OrbitVoiceState)
        guild = SimpleNamespace(_voice_states={22:SimpleNamespace(channel=SimpleNamespace(id=88)),33:SimpleNamespace(channel=SimpleNamespace(id=99))})
        channel = discord.VoiceChannel.__new__(discord.VoiceChannel)
        channel.id,channel.guild = 88,guild
        self.state.voice_client = SimpleNamespace(user=SimpleNamespace(id=11),channel=channel,guild=guild)
        self.state.dave_session = self.session
        self.state.dave_protocol_version = 1
        self.state.dave_pending_transitions = {}
        self.state.dave_downgraded = False
        self.state._recover_from_invalid_commit = AsyncMock()
        self.ws = OrbitVoiceWebSocket.__new__(OrbitVoiceWebSocket)
        self.ws._connection = self.state
        self.ws.seq_ack = -1
        self.ws._hook = AsyncMock()
        self.ws.send_transition_ready = AsyncMock(side_effect=lambda *args:self.order.append("ready"))

    async def test_commit_prepared_before_ready_and_executed(self):
        """실제로 무시되지 않은 커밋은 준비 뒤 승인하고 실행 신호에서 키를 바꾼다."""
        packet = struct.pack(">HBH",1,self.ws.MLS_ANNOUNCE_COMMIT_TRANSITION,7)+b"commit"
        await self.ws.received_binary_message(packet)
        self.assertEqual(self.order,["prepare","ready"])
        self.session.prepare_transition.assert_called_once_with(7,1)
        self.assertFalse(self.state.can_encrypt)
        await self.state._execute_transition(7)
        self.assertEqual(self.order,["prepare","ready","execute"])
        self.session.execute_transition.assert_called_once_with(7)

    async def test_ignored_commit_not_approved(self):
        """davey가 무시한 커밋은 준비·승인을 보내거나 잘못된 재협상을 하지 않는다."""
        self.session.process_commit.return_value = False
        await self.ws.received_binary_message(struct.pack(">HBH",1,self.ws.MLS_ANNOUNCE_COMMIT_TRANSITION,7)+b"ignored")
        self.session.prepare_transition.assert_not_called()
        self.ws.send_transition_ready.assert_not_awaited()
        self.state._recover_from_invalid_commit.assert_not_awaited()

    async def test_welcome_recognizes_current_members_and_self(self):
        """웰컴 검증에는 같은 채널의 참가자와 봇 자신만 포함한다."""
        await self.ws.received_binary_message(struct.pack(">HBH",1,self.ws.MLS_WELCOME,8)+b"welcome")
        arguments = self.session.process_welcome.call_args.args
        self.assertEqual(set(arguments[1]),{11,22})
        self.assertEqual(self.order,["prepare","ready"])

    async def test_json_transition_prepares_before_acknowledgement(self):
        """서버의 전환 준비 요청도 실제 세션에 반영한 뒤 승인한다."""
        await self.ws.received_message({"op":self.ws.DAVE_PREPARE_TRANSITION,"seq":5,
                                       "d":{"transition_id":9,"protocol_version":1}})
        self.assertEqual(self.order,["prepare","ready"])
        self.assertEqual(self.ws.seq_ack,5)

    async def test_zero_transition_is_not_executed_twice(self):
        """davey가 자동 처리하는 0번 전환에 실행 명령을 중복하지 않는다."""
        await self.ws.received_message({"op":self.ws.DAVE_PREPARE_TRANSITION,
                                       "d":{"transition_id":0,"protocol_version":1}})
        self.session.prepare_transition.assert_called_once_with(0,1)
        self.session.execute_transition.assert_not_called()
        self.ws.send_transition_ready.assert_not_awaited()

    async def test_invalid_welcome_requests_recovery(self):
        """잘못된 웰컴은 승인하지 않고 공식 세션 재협상을 요청한다."""
        self.session.process_welcome.side_effect = ValueError("invalid")
        with self.assertLogs("orbit.voice",level="WARNING"):
            await self.ws.received_binary_message(struct.pack(">HBH",1,self.ws.MLS_WELCOME,8)+b"invalid")
        self.ws.send_transition_ready.assert_not_awaited()
        self.state._recover_from_invalid_commit.assert_awaited_once_with(8)

    async def test_group_ready_is_not_encryption_ready(self):
        """기존 ready 값이 참이어도 송신 키가 없으면 암호화 가능으로 취급하지 않는다."""
        self.assertTrue(self.session.ready)
        self.assertFalse(self.state.can_encrypt)
        self.session.can_encrypt = True
        self.assertTrue(self.state.can_encrypt)

    async def test_no_plaintext_fallback_before_keys(self):
        """DAVE 협상 중 키가 없으면 기본 구현의 평문 대체 경로를 호출하지 않는다."""
        voice = OrbitVoiceClient.__new__(OrbitVoiceClient)
        voice._connection = self.state
        with patch.object(discord.VoiceClient,"send_audio_packet") as send:
            voice.send_audio_packet(b"audio",encode=False)
            send.assert_not_called()
            self.session.can_encrypt = True
            voice.send_audio_packet(b"audio",encode=False)
            send.assert_called_once_with(b"audio",encode=False)

    async def test_waiting_for_keys_times_out_without_downgrading(self):
        """키 교환 시간 초과 때 암호화 버전이나 평문 허용 상태를 변경하지 않는다."""
        voice = OrbitVoiceClient.__new__(OrbitVoiceClient)
        voice._connection = self.state
        voice.is_connected = Mock(return_value=True)
        with self.assertRaises(TimeoutError):
            await voice.wait_security_ready(timeout=0.01)
        self.assertEqual(self.state.dave_protocol_version,1)
        self.assertFalse(self.state.can_encrypt)

    async def test_real_dave_commit_prepares_and_enables_encryption(self):
        """공개 벡터와 실제 Rust DAVE 세션으로 커밋·준비·실행·암호화를 검사한다."""
        vectors = json.loads((Path(__file__).parent/"fixtures/dave_public_vectors.json").read_text(encoding="utf-8"))
        user_id,other_id,channel_id = 158049329150427136,158533742254751744,927310423890473011
        session = davey.DaveSession(1,user_id,channel_id)
        session.set_external_sender(bytes.fromhex(vectors["EXTERNAL_SENDER"]))
        session.get_serialized_key_package()
        result = session.process_proposals(davey.ProposalsOperationType.append,
                                          bytes.fromhex(vectors["APPENDING_PROPOSALS"]),[other_id])
        self.assertIsNotNone(result)
        self.state.dave_session = session
        self.assertFalse(session.can_encrypt)
        await self.ws.received_binary_message(struct.pack(">HBH",1,self.ws.MLS_ANNOUNCE_COMMIT_TRANSITION,7)+result.commit)
        self.state._recover_from_invalid_commit.assert_not_awaited()
        self.assertFalse(session.can_encrypt)
        self.assertTrue(await self.state._execute_transition(7))
        self.assertTrue(session.can_encrypt)
        self.assertNotEqual(session.encrypt_opus(b"\xf8\xff\xfd"),b"\xf8\xff\xfd")

    async def test_recovery_is_throttled_and_bounded(self):
        """빠른 오류 폭주에는 즉시 반복하지 않고 총 세 번까지만 재협상한다."""
        with patch.object(VoiceConnectionState,"_recover_from_invalid_commit",new=AsyncMock()) as recover:
            for stamp in (0,0.01,0.02,2.1,2.2,4.2,7,10):
                with patch("orbit.voice.time.monotonic",return_value=stamp):
                    await OrbitVoiceState._recover_from_invalid_commit(self.state,7)
            self.assertEqual(recover.await_count,3)

    async def test_false_transition_result_not_marked_completed(self):
        """실제 세션이 실행하지 못한 전환을 완료로 기록하지 않는다."""
        self.state.dave_pending_transitions[7] = 1
        self.session.execute_transition.side_effect = None
        self.session.execute_transition.return_value = False
        with self.assertLogs("orbit.voice",level="WARNING"):
            self.assertFalse(await self.state._execute_transition(7))
        self.assertIn(7,self.state.dave_pending_transitions)

    async def test_unknown_stale_transition_is_not_a_warning_loop(self):
        """이미 폐기된 이전 전환 요청은 경고나 새 재협상을 발생시키지 않는다."""
        for ident in range(112,132):
            self.assertFalse(await self.state._execute_transition(ident))
        self.session.execute_transition.assert_not_called()
        self.state._recover_from_invalid_commit.assert_not_awaited()
