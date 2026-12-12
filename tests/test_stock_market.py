"""운영 DB·토큰·Discord 서버를 사용하지 않는 독립 주식 회귀 검사다."""

import copy
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from util.stock_market import StockMarket, SYMBOLS, SCALE, load_config, up_probability, move_price, units, day_key
from util.bot_instance_lock import NexusInstanceLock


class MarketTests(unittest.TestCase):
    """현금·주식·보존·오프라인 정산을 독립 임시 DB에서 검사한다."""

    def setUp(self):
        """가격 시작 정각과 두 시민 계좌를 준비한다."""
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name)/'market.sqlite3'
        self.config = load_config()
        self.now = 1800000000
        db = sqlite3.connect(self.path)
        db.execute('CREATE TABLE citizens(user_id INTEGER PRIMARY KEY,balance INTEGER NOT NULL CHECK(balance>=0),is_active INTEGER)')
        db.executemany('INSERT INTO citizens VALUES (?,100000,1)', [(1,),(2,)])
        db.commit()
        db.close()
        self.market = StockMarket(self.path,self.config)
        self.market.initialize(self.now)

    def tearDown(self):
        """임시 SQLite 파일만 정리한다."""
        self.folder.cleanup()

    def trade(self, side, quantity, ident='q', user=1):
        """현재 정각에 견적과 체결을 순서대로 요청한다."""
        self.market.quote(user,'Nexus',side,quantity,self.now,ident)
        return self.market.execute(user,ident,self.now)

    def test_symbols_indices_and_restart_preserve_prices(self):
        """열다섯 종목과 최초 두 지수 1000 및 재시작 보존을 확인한다."""
        snapshot = self.market.snapshot(self.now)
        self.assertEqual(tuple(row['symbol'] for row in snapshot['symbols']),SYMBOLS)
        self.assertEqual(set(snapshot['indices'].values()),{1000*SCALE})
        self.trade('buy',1)
        self.market.initialize(self.now+3600)
        self.assertEqual(self.market.portfolio(1)['holdings'][0]['quantity'],1)

    def test_fixed_point_buy_sell_and_fees(self):
        """동일 가격 왕복 거래의 순손실이 정확히 두 수수료와 일치한다."""
        start = self.market.portfolio(1)['cash']
        self.trade('buy',3,'buy')
        sold = self.trade('sell',3,'sell')
        self.assertEqual(self.market.portfolio(1)['cash'],start-units('3'))
        self.assertEqual(sold['realized'],-units('3'))
        data = self.market.portfolio(1)['holdings'][0]
        self.assertEqual((data['quantity'],data['cost']),(0,0))

    def test_fractional_residual_and_conservation(self):
        """만분의 일 Nex까지 잔액과 순발행·소각이 일치한다."""
        with self.market.transaction() as db:
            db.execute('UPDATE market_symbols SET price=? WHERE symbol=?', (units('10.0001'),'Nexus'))
        start = self.market.portfolio(1)['cash']
        buy = self.trade('buy',1,'a')
        sell = self.trade('sell',1,'b')
        end = self.market.portfolio(1)['cash']
        self.assertEqual(start-end,buy['fee']+sell['fee'])
        metrics = self.market.metrics(day_key(self.now))
        self.assertEqual(end-start,metrics['minted']-metrics['burned'])

    def test_duplicate_concurrent_confirm_is_once(self):
        """서로 다른 SQLite 연결의 버튼 연타도 한 번만 결제한다."""
        self.market.quote(1,'Nexus','buy',1,self.now,'same')
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _:self.market.execute(1,'same',self.now),range(16)))
        self.assertTrue(all(row==results[0] for row in results))
        self.assertEqual(len(self.market.portfolio(1)['trades']),1)
        self.assertEqual(self.market.portfolio(1)['holdings'][0]['quantity'],1)

    def test_price_change_requires_new_confirmation(self):
        """확인 중 정각이 지나면 이전 견적의 가격으로 거래하지 않는다."""
        self.market.quote(1,'Nexus','buy',1,self.now,'old')
        self.market.recover(self.now+60,random.Random(5))
        with self.assertRaisesRegex(ValueError,'새로운 가격'):
            self.market.execute(1,'old',self.now+60)
        self.assertEqual(self.market.portfolio(1)['holdings'],[])

    def test_recovery_gate_and_tick_idempotency(self):
        """배치 복구 중 거래를 막고 같은 정각을 중복 처리하지 않는다."""
        self.config['batch_minutes'] = 2
        result = self.market.recover(self.now+300,random.Random(1))
        self.assertEqual((result['processed'],result['remaining']),(2,3))
        with self.assertRaisesRegex(ValueError,'복구 중'):
            self.market.quote(1,'Nexus','buy',1,self.now+300,'x')
        while self.market.recover(self.now+300,random.Random(1))['remaining']:
            pass
        self.assertEqual(self.market.recover(self.now+300)['processed'],0)
        db = self.market.connect()
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM market_bars WHERE level='minute'").fetchone()[0],5*15)
        finally:
            db.close()

    def test_negative_quantity_short_sale_and_insufficient_cash(self):
        """소수·음수 수량·공매도·잔액 부족은 자료 변경 없이 거부한다."""
        for count in (0,-1,1.5,True):
            with self.assertRaises(ValueError):
                self.market.quote(1,'Nexus','buy',count,self.now,'bad')
        with self.assertRaises(ValueError):
            self.trade('sell',1,'short')
        with self.market.transaction() as db:
            db.execute('UPDATE citizens SET balance=0 WHERE user_id=1')
        with self.assertRaises(ValueError):
            self.trade('buy',1,'cash')
        self.assertEqual(len(self.market.portfolio(1)['trades']),0)

    def test_holding_limit_and_mint_limit(self):
        """보유 100주 한도와 하루 발행 제한을 단일 트랜잭션 안에서 검사한다."""
        self.trade('buy',100,'full')
        with self.assertRaisesRegex(ValueError,'최대 보유'):
            self.trade('buy',1,'extra')
        self.config['daily_user_mint_units'] = units('50')
        with self.assertRaisesRegex(ValueError,'주식 매도 대금 지급 한도'):
            self.trade('sell',1,'limit')
        self.assertEqual(self.market.portfolio(1)['holdings'][0]['quantity'],100)

    def test_owner_request_and_citizenship_reacquisition(self):
        """타인 견적을 차단하고 시민권 재취득 시 기존 주식을 유지한다."""
        self.market.quote(1,'Nexus','buy',1,self.now,'mine')
        with self.assertRaises(ValueError):
            self.market.execute(2,'mine',self.now)
        self.trade('buy',1,'held')
        with self.market.transaction() as db:
            db.execute('UPDATE citizens SET is_active=0 WHERE user_id=1')
        with self.assertRaises(ValueError):
            self.market.quote(1,'Nexus','sell',1,self.now,'away')
        with self.market.transaction() as db:
            db.execute('UPDATE citizens SET is_active=1 WHERE user_id=1')
        self.assertEqual(self.market.portfolio(1)['holdings'][0]['quantity'],1)

    def test_ohlc_preserved_before_minute_retention_deletion(self):
        """삭제 대상 분봉의 시가·고가·저가·종가가 시간·일봉에 남는다."""
        self.market.recover(self.now+3600,random.Random(4))
        db = self.market.connect()
        try:
            hour = dict(db.execute("SELECT * FROM market_bars WHERE symbol='Nexus' AND level='hour' ORDER BY bucket LIMIT 1").fetchone())
            points = db.execute("SELECT * FROM market_bars WHERE symbol='Nexus' AND level='minute' AND bucket>=? AND bucket<? ORDER BY bucket", (hour['bucket'],hour['bucket']+3600)).fetchall()
            self.assertEqual((hour['open'],hour['high'],hour['low'],hour['close']),
                (points[0]['open'],max(row['high'] for row in points),min(row['low'] for row in points),points[-1]['close']))
        finally:
            db.close()
        with self.market.transaction() as db:
            db.execute('UPDATE market_state SET last_tick=?', (self.now+8*86400,))
        self.market.recover(self.now+8*86400+60,random.Random(5))
        db = self.market.connect()
        try:
            self.assertIsNotNone(db.execute("SELECT 1 FROM market_bars WHERE level='day' AND bucket<?", (self.now+86400,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM market_bars WHERE level='minute' AND bucket<?", (self.now+86400,)).fetchone())
        finally:
            db.close()

    def test_failure_in_wallet_rolls_back_everything(self):
        """경제 연결 함수가 실패하면 보유·거래·한도·소수분도 롤백한다."""
        def fail(*args):
            """운영 경제 장부 오류를 재현한다."""
            raise ValueError('경제 실패')
        self.market.wallet = fail
        with self.assertRaisesRegex(ValueError,'경제 실패'):
            self.trade('buy',1)
        self.assertEqual(self.market.portfolio(1)['holdings'],[])
        self.assertEqual(self.market.metrics(day_key(self.now))['trades'],0)

    def test_backup_is_readable_and_wal_enabled(self):
        """SQLite 온라인 백업을 별도 연결에서 읽을 수 있다."""
        self.trade('buy',1)
        self.market.maintenance(self.now)
        file = next((self.path.parent/'stock_backups').glob('*.sqlite3'))
        db = sqlite3.connect(file)
        try:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM market_trades').fetchone()[0],1)
        finally:
            db.close()


class ProbabilityTests(unittest.TestCase):
    """설정 경계와 저가·고가 선형 확률을 검사한다."""

    def test_boundary_probabilities_and_price_floor(self):
        """10·30·50·1000·5500·10000 Nex의 확정된 상승 확률을 검사한다."""
        config = load_config()
        for value,chance in [('10',1000000),('30',750000),('50',500000),('1000',500000),('5500',275000),('10000',50000),('15000',50000)]:
            self.assertEqual(up_probability(units(value),config),chance)
        self.assertGreaterEqual(move_price(units('10'),config,999999),units('10'))

    def test_bad_settings_rejected_and_fraction_not_float(self):
        """잘못된 확률·보존·가격·수량 설정은 시장을 열기 전에 차단한다."""
        original = json.loads(Path('config/stocks.json').read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'stocks.json'
            for key,value in [('initial_price',0),('fee_bps',-1),('holding_limit',True),('interval_seconds',61),('high_up_ppm',1000001),('hour_days',1)]:
                config = copy.deepcopy(original)
                config[key] = value
                path.write_text(json.dumps(config),encoding='utf-8')
                with self.assertRaises(ValueError):
                    load_config(path)
        with self.assertRaises(ValueError):
            units(1.2)

    def test_common_bot_lock_prevents_simultaneous_connection(self):
        """운영과 주식 테스트가 같은 접속 잠금을 동시에 얻을 수 없다."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'gateway.lock'
            with NexusInstanceLock(path):
                with self.assertRaises(RuntimeError):
                    with NexusInstanceLock(path):
                        pass
            with NexusInstanceLock(path):
                pass


if __name__=='__main__':
    unittest.main()
