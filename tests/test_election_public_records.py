"""실제 전송 없이 공용 목록·최소 운영 로그·중복/유실 복구를 검사한다."""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,MagicMock,patch

import discord
import test_election_law as fixture
import test_election_law_ui as ui_fixture
from util.election_public_records import migrate_public_records,prepare_directory,directory_payloads,collect_operations
from util.moderation import audit_change


def tearDownModule():
    """임시 검사 템플릿과 폴더만 정리한다."""
    fixture.tearDownModule()


class PublicRecordTests(unittest.TestCase):
    """공개 자료의 범위·지문과 운영 로그의 개인정보 최소화를 검사한다."""

    def setUp(self):
        """기존 선거 원장의 독립 메모리 복제본을 준비한다."""
        self.base=fixture.ElectionLawTests()
        self.base.setUp()
        self.db,self.now=self.base.db,self.base.now
        migrate_public_records(self.db)

    def tearDown(self):
        """검사 원장만 닫는다."""
        self.base.tearDown()

    def test_unaffiliated_candidate_ticket_is_public_but_ballot_is_not(self):
        """후보 신원·기호는 표시하되 투표 원장은 읽거나 복사하지 않는다."""
        self.base.base.base.register()
        data=json.dumps(directory_payloads(self.db,self.now),ensure_ascii=False)
        self.assertIn('<@101>',data)
        self.assertIn('<@102>',data)
        self.assertNotIn('voter_id',data)
        self.assertNotIn('valid_votes',data)

    def test_unchanged_directory_has_stable_fingerprint(self):
        """실제 자료가 같으면 매 조회 시각마다 지문이 바뀌지 않는다."""
        prepare_directory(self.db,self.now)
        original=[tuple(row) for row in self.db.execute('SELECT id,desired_hash,payload FROM election_directory_panels')]
        prepare_directory(self.db,self.now+30)
        self.assertEqual([tuple(row) for row in self.db.execute('SELECT id,desired_hash,payload FROM election_directory_panels')],original)

    def test_void_contest_candidates_are_not_current_candidates(self):
        """무효 선거의 과거 후보를 현재 공용 목록에 재게시하지 않는다."""
        self.base.base.base.register()
        with self.db:
            self.db.execute("UPDATE elections SET status='void'")
        data=json.dumps(directory_payloads(self.db,self.now),ensure_ascii=False)
        self.assertNotIn('<@101>',data)

    def test_operation_log_omits_private_details(self):
        """운영 로그의 상세 원문·증거·선택 내용은 새 채널 로그에 복사하지 않는다."""
        with self.db:
            audit_change(self.db.cursor(),999,'선거 심사','비공개 선택 원문 SECRET-BALLOT-TEST',101)
            audit_change(self.db.cursor(),999,'교통 이동','다른 기능')
        collect_operations(self.db)
        payloads=[json.loads(row[0]) for row in self.db.execute('SELECT payload FROM election_operation_outbox')]
        self.assertEqual(len(payloads),1)
        self.assertNotIn('SECRET-BALLOT-TEST',str(payloads))
        self.assertNotIn('details',payloads[0])

    def test_recollect_operations_does_not_duplicate(self):
        """마지막 수집 ID와 원본 ID 고유 제약으로 같은 작업을 다시 예약하지 않는다."""
        with self.db:
            audit_change(self.db.cursor(),999,'정당 수정','표시 변경')
        collect_operations(self.db)
        collect_operations(self.db)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM election_operation_outbox').fetchone()[0],1)

    def test_installation_preserves_old_logs_without_reposting_all_history(self):
        """새 연결 이전 감사 원장은 삭제하지 않고 자동 일괄 재게시하지 않는다."""
        with self.db:
            audit_change(self.db.cursor(),999,'선거 이전 기록','기존 이력')
            self.db.execute("DELETE FROM settings WHERE key='election.operations.last_id'")
        count=self.db.execute('SELECT COUNT(*) FROM admin_logs').fetchone()[0]
        migrate_public_records(self.db)
        collect_operations(self.db)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM admin_logs').fetchone()[0],count)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM election_operation_outbox').fetchone()[0],0)


class PublicRecordDeliveryTests(unittest.IsolatedAsyncioTestCase):
    """가짜 채널에서 반복 GET 억제·전송 유실·관리자 로그 비공개를 검사한다."""

    async def asyncSetUp(self):
        """실제 서버가 아닌 채널·메시지 이력 객체를 준비한다."""
        from cogs.election_public_records import ElectionPublicRecords
        self.base=ui_fixture.LawCallbackTests()
        await self.base.asyncSetUp()
        self.db,self.now,self.bot,self.guild=self.base.db,self.base.now,self.base.bot,self.base.guild
        self.base.runtime.report=MagicMock()
        self.bot.public_config={'ELECTION_PARTY_CANDIDATES_CHANNEL_ID':'501','ELECTION_LOG_CHANNEL_ID':'502'}
        self.bot.user=SimpleNamespace(id=888)
        self.bot.target_guild=discord.Object(id=self.guild.id)
        self.bot.get_guild=lambda ident:self.guild if ident==self.guild.id else None
        self.guild.default_role=SimpleNamespace(id=0)
        self.messages={501:[],502:[]}
        self.history_calls=0
        self.edits=0
        self.fail_next=False
        self.channels={}
        for ident in (501,502):
            channel=MagicMock(spec=discord.TextChannel)
            channel.id,channel.guild=ident,self.guild
            channel.permissions_for=MagicMock(return_value=SimpleNamespace(view_channel=False))
            channel.send=AsyncMock(side_effect=self.sender(ident))
            channel.history=self.history(ident)
            channel.get_partial_message=self.partial(ident)
            self.channels[ident]=channel
        self.guild.get_channel=lambda ident:self.channels.get(ident)
        self.guild.fetch_channel=AsyncMock()
        with patch('cogs.election_public_records.db',self.db):
            self.cog=ElectionPublicRecords(self.bot)
        migrate_public_records(self.db)

    async def asyncTearDown(self):
        """가짜 메시지와 독립 원장만 정리한다."""
        self.cog.cog_unload()
        await self.base.asyncTearDown()

    def sender(self,channel):
        """전송은 기록하되 선택적으로 응답만 유실시키는 함수를 만든다."""
        async def send(**kwargs):
            """가짜 서버 메시지를 만든다."""
            message=SimpleNamespace(id=10000+len(self.messages[channel]),channel=self.channels[channel],author=self.bot.user,embeds=[kwargs['embed']])
            self.messages[channel].append(message)
            if self.fail_next:
                self.fail_next=False
                raise OSError('응답 유실')
            return message
        return send

    def history(self,channel):
        """가짜 전송 이력만 반환하는 비동기 반복 함수를 만든다."""
        async def values(**kwargs):
            """실제 Discord 조회 대신 저장한 메시지를 반환한다."""
            self.history_calls+=1
            for message in self.messages[channel]:
                yield message
        return values

    def partial(self,channel):
        """알려진 메시지 편집을 별도 GET 없이 수행하는 함수를 만든다."""
        def get(ident):
            """가짜 부분 메시지를 반환한다."""
            async def edit(**kwargs):
                """기존 메시지의 Embed만 바꾼다."""
                self.edits+=1
                message=next(message for message in self.messages[channel] if message.id==ident)
                message.embeds=[kwargs['embed']]
                return message
            return SimpleNamespace(edit=edit)
        return get

    async def test_directory_without_change_has_no_repeat_send_get_or_edit(self):
        """변화 없는 주기 작업은 Discord REST 호출을 반복하지 않는다."""
        prepare_directory(self.db,self.now)
        await self.cog.flush_directory()
        prepare_directory(self.db,self.now+30)
        await self.cog.flush_directory()
        self.channels[501].send.assert_awaited_once()
        self.assertEqual(self.edits,0)
        self.assertEqual(self.history_calls,0)
        self.guild.fetch_channel.assert_not_awaited()

    async def test_lost_directory_response_recovers_existing_message(self):
        """목록 전송 응답이 없어도 footer로 기존 메시지를 찾아 중복 생성하지 않는다."""
        prepare_directory(self.db,self.now)
        self.fail_next=True
        with patch('cogs.election_public_records.time.time',return_value=self.now):
            await self.cog.flush_directory()
        with patch('cogs.election_public_records.time.time',return_value=self.now+130):
            await self.cog.flush_directory()
        self.channels[501].send.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT status FROM election_directory_panels').fetchone()[0],'ready')

    async def test_public_operation_channel_is_rejected(self):
        """관리자 로그 ID가 일반 공개 채널이면 전송하지 않는다."""
        self.channels[502].permissions_for.return_value=SimpleNamespace(view_channel=True)
        with self.assertRaises(ValueError):
            await self.cog.flush_operations()
        self.channels[502].send.assert_not_awaited()

    async def test_operation_send_is_once_and_has_no_private_details(self):
        """제한된 관리자 채널에는 최소 작업 메타데이터만 한 번 전송한다."""
        with self.db:
            audit_change(self.db.cursor(),999,'선거 검토','PRIVATE-DETAILS',101)
        collect_operations(self.db)
        await self.cog.flush_operations()
        await self.cog.flush_operations()
        self.channels[502].send.assert_awaited_once()
        data=str(self.channels[502].send.call_args.kwargs['embed'].to_dict())
        self.assertNotIn('PRIVATE-DETAILS',data)

    async def test_operation_response_loss_does_not_duplicate(self):
        """운영 로그도 응답 유실 이력을 확인한 뒤 완료한다."""
        with self.db:
            audit_change(self.db.cursor(),999,'정당 가입','상세')
        collect_operations(self.db)
        self.fail_next=True
        with patch('cogs.election_public_records.time.time',return_value=self.now):
            await self.cog.flush_operations()
        with patch('cogs.election_public_records.time.time',return_value=self.now+130):
            await self.cog.flush_operations()
        self.channels[502].send.assert_awaited_once()
        self.assertEqual(self.db.execute('SELECT status FROM election_operation_outbox').fetchone()[0],'delivered')
