"""실제 봇 접속 없이 세 봇의 회전 동기화와 공개 통계 집계를 확인한다."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock,patch
from aiohttp import ClientConnectionError
from zoneinfo import ZoneInfo

from util.presence_ticker import TickerStore,PresenceTicker,ROOT
from util.presence_metrics import database_metrics,lines,number,readonly,guild_snapshot


class TickerStoreTests(unittest.TestCase):
    """세 독립 객체가 공유하는 슬롯 원장만 검사한다."""

    def setUp(self):
        """원장 경로를 운영 자료와 분리한다."""
        self.folder=tempfile.TemporaryDirectory()
        self.path=Path(self.folder.name)/'presence.db'
        self.store=TickerStore(self.path,15)

    def tearDown(self):
        """시험 원장과 임시 폴더를 정리한다."""
        self.folder.cleanup()

    def build(self,snapshots):
        """서버 정보를 사용하지 않는 순환 문구를 반환한다."""
        return ['국가','인구','국민','봇','계좌']

    def test_upward_scroll_and_restart(self):
        """ORBIT의 문구가 다음 슬롯의 Nexus·다다음 슬롯의 DECOY로 그대로 이동한다."""
        orbit=self.store.frame('ORBIT',1500,self.build)
        self.assertEqual(orbit,'국가')
        nexus=TickerStore(self.path,15).frame('Nexus',1515,self.build)
        decoy=TickerStore(self.path,15).frame('DECOY',1530,self.build)
        self.assertEqual((nexus,decoy),(orbit,orbit))
        self.assertEqual(self.store.frame('ORBIT',1575,self.build),'국가')

    def test_same_frame_is_immutable(self):
        """같은 슬롯에서는 집계 수치가 달라져도 기존 문구를 덮어쓰지 않는다."""
        self.store.frame('ORBIT',1500,lambda rows:['인구 10명'])
        self.assertEqual(self.store.frame('Nexus',1515,lambda rows:['인구 99명']),'인구 10명')

    def test_availability_change_preserves_order(self):
        """표시 불가능한 항목을 빼더라도 직전 통계의 다음 항목부터 진행한다."""
        self.assertEqual(self.store.frame('ORBIT',1500,lambda rows:['A','B','C','D']),'A')
        self.assertEqual(self.store.frame('ORBIT',1515,lambda rows:['A','B','C','D']),'B')
        self.assertEqual(self.store.frame('ORBIT',1530,lambda rows:['B','C','D']),'C')

    def test_removed_previous_metric_skips_to_next(self):
        """직전 통계까지 관측 불가로 사라졌다면 공식 순서상 다음 통계를 고른다."""
        items=['🏳️ Nexus 제1공화국','👥 총인구 10명','👤 국민 7명','🤖 봇 3개']
        self.store.frame('ORBIT',1500,lambda rows:items)
        self.store.frame('ORBIT',1515,lambda rows:items)
        self.assertEqual(self.store.frame('ORBIT',1530,lambda rows:[items[0],items[2],items[3]]),items[2])

    def test_parallel_process_style_writers(self):
        """동시 갱신 요청도 같은 슬롯에 하나의 문구만 확정한다."""
        with ThreadPoolExecutor(max_workers=3) as pool:
            results=list(pool.map(self.request_frame,range(6)))
        self.assertEqual(len(set(results)),1)

    def request_frame(self,index):
        """독립 연결에서 같은 슬롯을 요청한다."""
        return TickerStore(self.path,15).frame('ORBIT',1500,lambda rows:[f'집계 {index}'])

    def test_long_disconnect_uses_absolute_slot(self):
        """프로세스가 오래 중단되어도 누적 슬립 없이 절대 슬롯에 재합류한다."""
        self.store.frame('ORBIT',1500,self.build)
        later=1500+86400
        self.assertEqual(TickerStore(self.path,15).frame('ORBIT',later,self.build),self.build({})[(later-1500)//15%5])


class MetricsTests(unittest.TestCase):
    """읽기 전용 경제 집계·KST 날짜·생략 규칙을 확인한다."""

    def setUp(self):
        """통계 조회에 필요한 최소 테이블만 임시 파일에 준비한다."""
        self.folder=tempfile.TemporaryDirectory();self.root=Path(self.folder.name)
        self.path=self.root/'nexus.db'
        self.now=int(datetime(2026,12,17,12,tzinfo=ZoneInfo('Asia/Seoul')).timestamp())
        self.start=self.now-12*3600
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript('''CREATE TABLE citizens(balance INTEGER);
                INSERT INTO citizens VALUES(1234567);
                CREATE TABLE market_state(id INTEGER PRIMARY KEY,scale INTEGER);
                INSERT INTO market_state VALUES(1,10000);
                CREATE TABLE market_cash_fractions(units INTEGER);
                INSERT INTO market_cash_fractions VALUES(5000);
                CREATE TABLE market_symbols(price INTEGER);
                INSERT INTO market_symbols VALUES(1000000);
                CREATE TABLE attendance_records(user_id,day,kind);
                CREATE TABLE system_log_entries(title,occurred_at);
                CREATE TABLE transactions(amount,source_account,transaction_type,created_at);
                CREATE TABLE market_trades(gross,created_at);''')
            db.executemany('INSERT INTO attendance_records VALUES (?,?,?)',[(1,self.start,'normal'),(2,self.start-86400,'normal'),(3,self.start,'recovered')])
            db.executemany('INSERT INTO system_log_entries VALUES (?,?)',[('메시지 전송',self.start),('메시지 수정',self.now),('메시지 전송',self.start-1)])
            db.execute("INSERT INTO transactions VALUES(100,'user:1','transfer',?)",(self.now,))
            db.execute('INSERT INTO market_trades VALUES(12345,?)',(self.now,))
            db.commit()

    def tearDown(self):
        """운영 DB와 무관한 임시 폴더를 정리한다."""
        self.folder.cleanup()

    def test_exact_numbers_and_kst(self):
        """쉼표·소수분·KST 당일 기록을 정확하게 표시한다."""
        data=database_metrics(self.path,self.now,1,{})
        self.assertEqual(number(data['money_units'],data['money_scale']),'1,234,567.5')
        self.assertEqual(number(data['turnover_units'],data['money_scale']),'101.2345')
        self.assertEqual((data['attendance'],data['messages']),(1,1))
        self.assertEqual(data['listed'],1)
        self.assertNotIn('market_cap',data)
        self.assertNotIn('events',data)

    def test_readonly_does_not_create_or_change_business_data(self):
        """통계 연결에서 업무 DB 쓰기를 거부하고 없는 파일도 생성하지 않는다."""
        db=readonly(self.path)
        try:
            with self.assertRaises(sqlite3.OperationalError):db.execute('UPDATE citizens SET balance=0')
        finally:db.close()
        database_metrics(self.root/'missing.db',self.now,1,{})
        self.assertFalse((self.root/'missing.db').exists())
        with closing(sqlite3.connect(self.path)) as db:self.assertEqual(db.execute('SELECT balance FROM citizens').fetchone()[0],1234567)

    def test_unavailable_and_stale_metrics_skipped(self):
        """오래된 봇 관측값과 계산 불가능한 지표를 가짜 0으로 표시하지 않는다."""
        public=dict(NEXUS_GUILD_ID='1',NATION_NAME='Nexus',REPUBLIC_NUMBER='2',ORBIT_NEXUS_DATABASE_PATH='nexus.db')
        old={'Nexus':dict(seen=self.now-60,data=dict(ready=True,humans=777,total=777))}
        with patch('util.presence_metrics.product_count',side_effect=ValueError('미설정')):
            values=lines(self.root,public,dict(founded_on='2026-12-02'),old,self.now)
        self.assertEqual(values[0],'🏳️ Nexus 제2공화국')
        self.assertIn('📆 건국 16일차',values)
        self.assertFalse(any('777' in text or '시가총액' in text or '모든 시스템' in text for text in values))


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    """가짜 봇으로 상태 전송과 종료만 검사한다."""

    def fake_ticker(self):
        """실제 서버·파일 없이 연결 전환 시험용 전광판을 만든다."""
        guild=NS(id=1,member_count=0,categories=[],channels=[],roles=[],members=[],chunked=True,
                 voice_channels=[],stage_channels=[],get_role=lambda ident:None)
        bot=NS(is_ready=lambda:True,is_closed=lambda:False,get_guild=lambda ident:guild,latency=0.123,
               intents=NS(presences=False),cogs={},change_presence=AsyncMock(),_startup_done=True)
        ticker=PresenceTicker(bot,'Nexus')
        ticker.store=NS(observe=lambda *args:None,frame=lambda *args:'👥 총인구 1,000명')
        return ticker,bot

    async def test_closing_transport_waits_then_recovers_same_slot(self):
        """닫히는 소켓 오류는 대기 처리하고 성공한 재시도만 슬롯 완료로 표시한다."""
        ticker,bot=self.fake_ticker()
        bot.change_presence.side_effect=[ClientConnectionError('Cannot write to closing transport'),None]
        ticker.disconnected=AsyncMock()
        with patch('util.presence_ticker.load_public_config',return_value={'NEXUS_GUILD_ID':'1'}),patch('util.presence_ticker.time.time',return_value=1500),patch('util.presence_ticker.LOGGER') as logger:
            await ticker.refresh(1500)
            self.assertIsNone(ticker.last_slot)
            self.assertTrue(ticker.connection_waiting)
            ticker.disconnected.assert_awaited_once()
            await ticker.refresh(1500)
            self.assertEqual(ticker.last_slot,100)
            self.assertFalse(ticker.connection_waiting)
            logger.exception.assert_not_called()

    async def test_disconnect_during_collection_skips_send(self):
        """조회 중 연결이 닫혔다면 상태 전송 자체를 생략한다."""
        ticker,bot=self.fake_ticker()
        ready={'value':True}
        bot.is_ready=lambda:ready['value']
        def disconnect_frame(*args):
            """문구 조회가 끝나는 순간 가짜 연결을 끊는다."""
            ready['value']=False
            return '👥 총인구 1,000명'
        ticker.store.frame=disconnect_frame
        with patch('util.presence_ticker.load_public_config',return_value={'NEXUS_GUILD_ID':'1'}),patch('util.presence_ticker.time.time',return_value=1500):
            await ticker.refresh(1500)
        bot.change_presence.assert_not_awaited()

    async def test_resume_wakes_existing_worker_and_keeps_unknown_errors(self):
        """세션 복구는 기존 작업을 깨우며 연결 외 오류는 숨기지 않는다."""
        ticker,bot=self.fake_ticker()
        existing=NS(done=lambda:False)
        ticker.task=existing;ticker.last_slot=99
        ticker.start()
        self.assertIs(ticker.task,existing)
        self.assertTrue(ticker.wakeup.is_set())
        self.assertIsNone(ticker.last_slot)
        ticker.task=None
        bot.change_presence.side_effect=ValueError('잘못된 활동 데이터')
        with patch('util.presence_ticker.load_public_config',return_value={'NEXUS_GUILD_ID':'1'}),patch('util.presence_ticker.time.time',return_value=1500):
            with self.assertRaises(ValueError):await ticker.refresh(1500)

    async def test_ready_snapshot_and_presence(self):
        """정각 슬롯 문구를 activity로 보내며 재접속 시 같은 인덱스를 사용한다."""
        guild=NS(id=1,member_count=0,categories=[],channels=[],roles=[],members=[],chunked=True,
                 voice_channels=[],stage_channels=[],get_role=lambda ident:None)
        bot=NS(is_ready=lambda:True,is_closed=lambda:False,get_guild=lambda ident:guild,latency=0.123,
               intents=NS(presences=False),cogs={},change_presence=AsyncMock(),_startup_done=True)
        ticker=PresenceTicker(bot,'Nexus')
        ticker.store=NS(observe=lambda *args:None,frame=lambda *args:'👥 총인구 1,000명')
        with patch('util.presence_ticker.load_public_config',return_value={'NEXUS_GUILD_ID':'1'}),patch('util.presence_ticker.time.time',return_value=1500):
            await ticker.refresh(1500)
        self.assertEqual(bot.change_presence.call_args.kwargs['activity'].name,'👥 총인구 1,000명')
        self.assertEqual(ticker.last_slot,100)
        await ticker.close()

    async def test_incomplete_members_skip_online(self):
        """불완전한 멤버 캐시와 인텐트 부재에는 접속 인원을 게시하지 않는다."""
        bot=NS(is_ready=lambda:True,latency=float('nan'),intents=NS(presences=False))
        guild=NS(member_count=100,categories=[],channels=[],roles=[],members=[],chunked=False,voice_channels=[],stage_channels=[])
        data=guild_snapshot(bot,guild,{},1500,1400)
        self.assertNotIn('humans',data)
        self.assertNotIn('online',data)
        self.assertNotIn('latency',data)
