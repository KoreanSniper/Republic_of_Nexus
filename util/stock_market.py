"""기업 원장과 독립된 고정소수점 주가·거래·보존 엔진이다."""

from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
from util.config_values import read_config
from pathlib import Path
import random
import sqlite3
import time
from zoneinfo import ZoneInfo

SCALE = 10000
KST = ZoneInfo('Asia/Seoul')
SYMBOLS = ('Nexus','Ardex','Velos','Lumèr','Motèr','Serin','Valis','Nosel','Solis','Eiter',
           'Orbit','Synex','Apex','Onyx','Zenix')
CONFIG = Path(__file__).resolve().parents[1] / 'config/stocks.json'


def units(value):
    """십진 문자열·정수를 부동소수점 없이 만분의 일 Nex 정수로 변환한다."""
    if isinstance(value, (float, bool)):
        raise ValueError('소수 설정은 JSON 숫자 대신 십진 문자열로 입력하세요.')
    try:
        number = Decimal(str(value)) * SCALE
        if not number.is_finite() or number != number.to_integral_value():
            raise ValueError('금액은 소수 넷째 자리까지만 지원합니다.')
        return int(number)
    except (InvalidOperation, TypeError):
        raise ValueError('유효한 십진 금액을 입력하세요.') from None


def money(value):
    """고정소수점 정수를 손실 없는 Nex 표시 문자열로 바꾼다."""
    sign = '-' if value < 0 else ''
    whole, fraction = divmod(abs(value), SCALE)
    return sign + f'{whole:,}' + (f'.{fraction:04d}'.rstrip('0') if fraction else '')


def load_config(path=CONFIG):
    """경제와 성능에 영향을 주는 모든 주식 설정의 범위·순서를 검사한다."""
    config = read_config(path)
    bounds = dict(interval_seconds=(60,3600),change_bps=(1,5000),fee_bps=(0,1000),
        holding_limit=(1,10000),batch_minutes=(1,1440),minute_days=(1,365),hour_days=(1,3650),
        daily_user_shares=(1,100000),backup_hours=(1,168),backup_keep=(1,100),checkpoint_minutes=(1,1440))
    for key, (low, high) in bounds.items():
        value = config.get(key)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f'주식 {key}는 {low}~{high} 정수여야 합니다.')
    if config['interval_seconds'] % 60:
        raise ValueError('변동 주기는 정각 처리를 위해 60초의 배수여야 합니다.')
    for key in ('initial_price','floor_price','low_threshold','high_threshold','high_limit',
                'daily_user_turnover','daily_user_mint','daily_global_mint'):
        config[key + '_units'] = units(config[key])
        if not 0 < config[key + '_units'] <= 10**15:
            raise ValueError(f'{key}는 양수이며 안전한 SQLite 금액 범위 안이어야 합니다.')
    if not config['floor_price_units'] < config['low_threshold_units'] < config['high_threshold_units'] < config['high_limit_units']:
        raise ValueError('최저가·저가 보정·고가 보정 시작·고가 보정 상한의 순서를 확인하세요.')
    if not config['floor_price_units'] <= config['initial_price_units'] <= config['high_limit_units']:
        raise ValueError('초기 주가는 최저가와 고가 보정 상한 사이여야 합니다.')
    if type(config.get('high_up_ppm')) is not int or not 1 <= config['high_up_ppm'] <= 500000:
        raise ValueError('최고가 구간 상승 확률은 1~500000 ppm이어야 합니다.')
    if config['hour_days'] < config['minute_days']:
        raise ValueError('시간봉 보존 기간은 분봉 보존 기간 이상이어야 합니다.')
    for key in ('channel_id','test_channel_id'):
        value = str(config.get(key, ''))
        if value and (not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**63):
            raise ValueError(f'{key}에는 Discord 채널 ID를 입력하세요.')
    return config


def up_probability(price, config):
    """저가 하락 확률과 고가 상승 확률을 선형 보정한 백만분율을 반환한다."""
    floor, low = config['floor_price_units'], config['low_threshold_units']
    high, limit = config['high_threshold_units'], config['high_limit_units']
    if price < low:
        return 1000000 - max(0, price-floor) * 500000 // (low-floor)
    if price > high:
        return max(config['high_up_ppm'], 500000 - (price-high)*(500000-config['high_up_ppm'])//(limit-high))
    return 500000


def move_price(price, config, draw):
    """한 번의 독립 확률 추첨으로 가격을 반올림하고 최저가를 적용한다."""
    change = config['change_bps'] if draw < up_probability(price, config) else -config['change_bps']
    return max(config['floor_price_units'], (price * (10000+change) + 5000)//10000)


def day_key(stamp):
    """거래 한도의 날짜를 한국 시간 자정 기준으로 계산한다."""
    return datetime.fromtimestamp(stamp, KST).strftime('%Y-%m-%d')


class StockMarket:
    """연결별 WAL·잠금·트랜잭션으로 운영 경제와 주식 변경을 원자적으로 처리한다."""

    def __init__(self, path, config, wallet=None):
        """운영 DB 경로 또는 테스트 DB 경로와 정수 Nex 연결 함수를 주입받는다."""
        self.path, self.config, self.wallet = Path(path), config, wallet

    def connect(self):
        """호출 스레드 전용 SQLite 연결을 생성하여 기존 봇 연결과 섞지 않는다."""
        from util.database_runtime import open_database
        return open_database(self.path)

    @contextmanager
    def transaction(self):
        """독립 연결의 쓰기 트랜잭션을 시작하고 실패 시 모두 롤백한다."""
        connection = self.connect()
        if not connection.write_lock.acquire(timeout=3):
            connection.close()
            raise sqlite3.OperationalError('DB가 사용 중입니다. 잠시 후 다시 시도하세요.')
        try:
            connection.execute('BEGIN IMMEDIATE')
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.write_lock.release()
            connection.close()

    def initialize(self, stamp):
        """별도 시장 테이블만 추가하고 기존 기업·주식·시민 자료는 초기화하지 않는다."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS market_state(id INTEGER PRIMARY KEY CHECK(id=1),
                scale INTEGER NOT NULL,last_tick INTEGER NOT NULL,created_at INTEGER NOT NULL,
                last_backup INTEGER NOT NULL DEFAULT 0,last_checkpoint INTEGER NOT NULL DEFAULT 0)''')
            db.execute('''CREATE TABLE IF NOT EXISTS market_symbols(symbol TEXT PRIMARY KEY,ordinal INTEGER NOT NULL UNIQUE,
                region_id INTEGER,base_price INTEGER NOT NULL,price INTEGER NOT NULL CHECK(price>0),
                previous_price INTEGER NOT NULL,updated_at INTEGER NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS market_bars(symbol TEXT NOT NULL REFERENCES market_symbols(symbol),
                level TEXT NOT NULL,bucket INTEGER NOT NULL,open INTEGER NOT NULL,high INTEGER NOT NULL,
                low INTEGER NOT NULL,close INTEGER NOT NULL,samples INTEGER NOT NULL,
                PRIMARY KEY(symbol,level,bucket)) WITHOUT ROWID''')
            db.execute('CREATE INDEX IF NOT EXISTS market_bar_retention ON market_bars(level,bucket)')
            db.execute('''CREATE TABLE IF NOT EXISTS market_holdings(user_id INTEGER NOT NULL,symbol TEXT NOT NULL REFERENCES market_symbols(symbol),
                quantity INTEGER NOT NULL CHECK(quantity>=0),cost INTEGER NOT NULL CHECK(cost>=0),
                realized INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(user_id,symbol))''')
            db.execute('''CREATE TABLE IF NOT EXISTS market_cash_fractions(user_id INTEGER PRIMARY KEY,
                units INTEGER NOT NULL CHECK(units>=0 AND units<10000))''')
            db.execute('''CREATE TABLE IF NOT EXISTS market_quotes(id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,symbol TEXT NOT NULL,
                side TEXT NOT NULL,quantity INTEGER NOT NULL,price INTEGER NOT NULL,tick INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',result TEXT,fee_bps INTEGER NOT NULL DEFAULT -1)''')
            if 'fee_bps' not in {row['name'] for row in db.execute('PRAGMA table_info(market_quotes)')}:
                db.execute('ALTER TABLE market_quotes ADD COLUMN fee_bps INTEGER NOT NULL DEFAULT -1')
            db.execute('''CREATE TABLE IF NOT EXISTS market_trades(id INTEGER PRIMARY KEY AUTOINCREMENT,
                quote_id TEXT NOT NULL UNIQUE,user_id INTEGER NOT NULL,symbol TEXT NOT NULL,side TEXT NOT NULL,
                quantity INTEGER NOT NULL,price INTEGER NOT NULL,gross INTEGER NOT NULL,fee INTEGER NOT NULL,
                realized INTEGER NOT NULL,created_at INTEGER NOT NULL,day TEXT NOT NULL)''')
            db.execute('CREATE INDEX IF NOT EXISTS market_trades_user_time ON market_trades(user_id,created_at)')
            db.execute('CREATE INDEX IF NOT EXISTS market_trades_day ON market_trades(day,user_id)')
            db.execute('''CREATE TABLE IF NOT EXISTS market_daily(day TEXT NOT NULL,user_id INTEGER NOT NULL,
                shares INTEGER NOT NULL DEFAULT 0,turnover INTEGER NOT NULL DEFAULT 0,minted INTEGER NOT NULL DEFAULT 0,
                burned INTEGER NOT NULL DEFAULT 0,fees INTEGER NOT NULL DEFAULT 0,trades INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(day,user_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS market_panel(channel_id INTEGER PRIMARY KEY,message_id INTEGER,
                rendered_tick INTEGER,status TEXT NOT NULL DEFAULT 'pending',attempt_at INTEGER)''')
            tick = stamp//self.config['interval_seconds']*self.config['interval_seconds']
            db.execute('INSERT OR IGNORE INTO market_state(id,scale,last_tick,created_at) VALUES (1,?,?,?)', (SCALE,tick,stamp))
            if db.execute('SELECT scale FROM market_state').fetchone()[0] != SCALE:
                raise ValueError('기존 시장의 고정소수점 단위를 변경할 수 없습니다.')
            for ordinal, symbol in enumerate(SYMBOLS, 1):
                price = self.config['initial_price_units']
                db.execute('INSERT OR IGNORE INTO market_symbols VALUES (?,?,?,?,?,?,?)',
                    (symbol,ordinal,ordinal if ordinal <= 10 else None,price,price,price,tick))
            actual = tuple(row[0] for row in db.execute('SELECT symbol FROM market_symbols ORDER BY ordinal'))
            if actual != SYMBOLS:
                raise ValueError('종목 구성은 확정된 15개 종목이어야 합니다. 기존 자료는 변경하지 않았습니다.')

    def recover(self, until, rng=None):
        """누락된 정각을 제한된 배치로 처리하고 중복 분 갱신을 한 트랜잭션으로 막는다."""
        rng = rng or random.SystemRandom()
        config = self.config
        probe = self.connect()
        try:
            current = probe.execute('SELECT last_tick FROM market_state WHERE id=1').fetchone()[0]
            if current+config['interval_seconds'] > until:
                return dict(processed=0,last_tick=current,remaining=0)
        finally:
            probe.close()
        with self.transaction() as db:
            state = db.execute('SELECT * FROM market_state').fetchone()
            prices = {row['symbol']: row['price'] for row in db.execute('SELECT * FROM market_symbols ORDER BY ordinal')}
            last, count = state['last_tick'], 0
            while last+config['interval_seconds'] <= until and count < config['batch_minutes']:
                tick = last+config['interval_seconds']
                for symbol, previous in prices.items():
                    price = move_price(previous,config,rng.randrange(1000000))
                    prices[symbol] = price
                    db.execute('UPDATE market_symbols SET previous_price=?,price=?,updated_at=? WHERE symbol=?', (previous,price,tick,symbol))
                    for level, bucket in [('minute',tick),('hour',tick//3600*3600),('day',(tick+32400)//86400*86400-32400)]:
                        db.execute('''INSERT INTO market_bars VALUES (?,?,?,?,?,?,?,1)
                            ON CONFLICT(symbol,level,bucket) DO UPDATE SET high=MAX(high,excluded.high),
                            low=MIN(low,excluded.low),close=excluded.close,samples=samples+1''',
                            (symbol,level,bucket,previous,max(price,previous),min(price,previous),price))
                last, count = tick, count+1
            db.execute('UPDATE market_state SET last_tick=? WHERE id=1', (last,))
            db.execute("DELETE FROM market_bars WHERE level='minute' AND bucket<?", (last-config['minute_days']*86400,))
            db.execute("DELETE FROM market_bars WHERE level='hour' AND bucket<?", (last-config['hour_days']*86400,))
            return dict(processed=count,last_tick=last,remaining=max(0,(until-last)//config['interval_seconds']))

    def ready(self, db, stamp):
        """현재 정각까지 복구되지 않은 시장에서는 거래를 열지 않는다."""
        row = db.execute('SELECT last_tick FROM market_state WHERE id=1').fetchone()
        if row is None or row[0]+self.config['interval_seconds'] <= stamp:
            raise ValueError('주가 갱신·오프라인 복구 중입니다. 완료 후 다시 거래하세요.')
        return row[0]

    def citizen(self, db, user):
        """기존 시민의 활성 계좌만 사용하고 신규 계좌나 현금을 임의 생성하지 않는다."""
        row = db.execute('SELECT balance,is_active FROM citizens WHERE user_id=?', (user,)).fetchone()
        if row is None or not row['is_active']:
            raise ValueError('활성 시민 계좌가 필요합니다.')
        return row

    def quote(self, user, symbol, side, quantity, stamp, ident):
        """현재 정각 가격과 수량을 고정한 확인 요청을 생성하고 아직 결제하지 않는다."""
        if side not in ('buy','sell') or type(quantity) is not int or not 1 <= quantity <= self.config['holding_limit']:
            raise ValueError('거래 수량은 1주 이상이며 종목별 보유 한도 이하여야 합니다.')
        with self.transaction() as db:
            self.citizen(db,user)
            tick = self.ready(db,stamp)
            stock = db.execute('SELECT * FROM market_symbols WHERE symbol=?', (symbol,)).fetchone()
            if stock is None:
                raise ValueError('등록된 15개 종목 중에서 선택하세요.')
            old = db.execute('SELECT * FROM market_quotes WHERE id=?', (ident,)).fetchone()
            if old and (old['user_id'],old['symbol'],old['side'],old['quantity']) != (user,symbol,side,quantity):
                raise ValueError('요청 번호를 다른 거래에 재사용할 수 없습니다.')
            if not old:
                db.execute('INSERT INTO market_quotes(id,user_id,symbol,side,quantity,price,tick,expires_at,fee_bps) VALUES (?,?,?,?,?,?,?,?,?)',
                    (ident,user,symbol,side,quantity,stock['price'],tick,stamp+180,self.config['fee_bps']))
            return dict(db.execute('SELECT * FROM market_quotes WHERE id=?', (ident,)).fetchone())

    def wallet_change(self, db, user, delta, stamp, ident):
        """소수 잔액을 보존하며 기존 정수 Nex 계좌와 같은 트랜잭션에서 정산한다."""
        account = self.citizen(db,user)
        db.execute('INSERT OR IGNORE INTO market_cash_fractions VALUES (?,0)', (user,))
        fraction = db.execute('SELECT units FROM market_cash_fractions WHERE user_id=?', (user,)).fetchone()[0]
        total = account['balance']*SCALE+fraction+delta
        if not 0 <= total <= 10**15*SCALE:
            raise ValueError('잔액이 부족하거나 계좌 최대 잔액을 초과했습니다.')
        balance, remainder = divmod(total,SCALE)
        change = balance-account['balance']
        if self.wallet:
            self.wallet(db.cursor(),user,change,stamp,ident)
        else:
            db.execute('UPDATE citizens SET balance=? WHERE user_id=?', (balance,user))
        db.execute('UPDATE market_cash_fractions SET units=? WHERE user_id=?', (remainder,user))

    def execute(self, user, ident, stamp):
        """가격·한도·자격·재고·현금·체결 이력을 재검사하고 한 번만 함께 변경한다."""
        with self.transaction() as db:
            row = db.execute('SELECT * FROM market_quotes WHERE id=? AND user_id=?', (ident,user)).fetchone()
            if row is None:
                old = db.execute('SELECT * FROM market_trades WHERE quote_id=? AND user_id=?', (ident,user)).fetchone()
                if old:
                    return {key:old[key] for key in ('symbol','side','quantity','price','gross','fee','realized')}
                raise ValueError('본인의 거래 확인 요청이 아닙니다.')
            if row['status'] == 'done':
                return json.loads(row['result'])
            self.citizen(db,user)
            tick = self.ready(db,stamp)
            stock = db.execute('SELECT price FROM market_symbols WHERE symbol=?', (row['symbol'],)).fetchone()
            if stamp >= row['expires_at'] or stock['price'] != row['price'] or tick != row['tick'] or row['fee_bps'] != self.config['fee_bps']:
                raise ValueError('주가 또는 확인 시간이 변경되었습니다. 새로운 가격으로 다시 확인하세요.')
            db.execute('INSERT OR IGNORE INTO market_holdings VALUES (?,?,0,0,0)', (user,row['symbol']))
            holding = db.execute('SELECT * FROM market_holdings WHERE user_id=? AND symbol=?', (user,row['symbol'])).fetchone()
            quantity, buying = row['quantity'], row['side']=='buy'
            if buying and holding['quantity']+quantity > self.config['holding_limit']:
                raise ValueError('종목별 최대 보유 수량을 초과합니다.')
            if not buying and holding['quantity'] < quantity:
                raise ValueError('보유 주식이 부족합니다. 공매도는 지원하지 않습니다.')
            gross = row['price']*quantity
            fee = (gross*self.config['fee_bps']+9999)//10000
            day = day_key(stamp)
            db.execute('INSERT OR IGNORE INTO market_daily(day,user_id) VALUES (?,?)', (day,user))
            usage = db.execute('SELECT * FROM market_daily WHERE day=? AND user_id=?', (day,user)).fetchone()
            if usage['shares']+quantity > self.config['daily_user_shares'] or usage['turnover']+gross > self.config['daily_user_turnover_units']:
                raise ValueError('오늘의 개인 주식 거래 한도를 초과합니다.')
            minted, burned = (0,gross+fee) if buying else (gross,fee)
            issued = db.execute('SELECT COALESCE(SUM(minted),0) FROM market_daily WHERE day=?', (day,)).fetchone()[0]
            if usage['minted']+minted > self.config['daily_user_mint_units'] or issued+minted > self.config['daily_global_mint_units']:
                raise ValueError('오늘의 주식 매도 대금 지급 한도에 도달했습니다.')
            removed = 0 if buying else holding['cost']*quantity//holding['quantity']
            realized = 0 if buying else gross-fee-removed
            self.wallet_change(db,user,-gross-fee if buying else gross-fee,stamp,ident)
            db.execute('UPDATE market_holdings SET quantity=quantity+?,cost=cost+?,realized=realized+? WHERE user_id=? AND symbol=?',
                (quantity if buying else -quantity,gross+fee if buying else -removed,realized,user,row['symbol']))
            db.execute('''UPDATE market_daily SET shares=shares+?,turnover=turnover+?,minted=minted+?,
                burned=burned+?,fees=fees+?,trades=trades+1 WHERE day=? AND user_id=?''',
                (quantity,gross,minted,burned,fee,day,user))
            db.execute('''INSERT INTO market_trades(quote_id,user_id,symbol,side,quantity,price,gross,fee,realized,created_at,day)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)''', (ident,user,row['symbol'],row['side'],quantity,row['price'],gross,fee,realized,stamp,day))
            result = dict(symbol=row['symbol'],side=row['side'],quantity=quantity,price=row['price'],gross=gross,fee=fee,realized=realized)
            db.execute("UPDATE market_quotes SET status='done',result=? WHERE id=?", (json.dumps(result),ident))
            return result

    def snapshot(self, stamp):
        """현재가·직전가·24시간 기준가·두 지수와 복구 상태를 일관되게 읽는다."""
        db = self.connect()
        try:
            db.execute('BEGIN')
            state = dict(db.execute('SELECT * FROM market_state').fetchone())
            symbols = []
            for row in db.execute('SELECT * FROM market_symbols ORDER BY ordinal').fetchall():
                value = dict(row)
                reference = db.execute("SELECT close FROM market_bars WHERE symbol=? AND level='minute' AND bucket<=? ORDER BY bucket DESC LIMIT 1", (row['symbol'],state['last_tick']-86400)).fetchone()
                value['day_reference'] = reference[0] if reference else None
                symbols.append(value)
            indices = {}
            for n in (10,15):
                indices[f'NEX{n}'] = sum(row['price'] for row in symbols[:n])*1000*SCALE//sum(row['base_price'] for row in symbols[:n])
            return dict(state=state,symbols=symbols,indices=indices,recovering=state['last_tick']+self.config['interval_seconds']<=stamp)
        finally:
            db.close()

    def portfolio(self, user):
        """다른 시민에게 공개하지 않을 보유·실현손익·소수 현금 자료를 읽는다."""
        db = self.connect()
        try:
            db.execute('BEGIN')
            account = self.citizen(db,user)
            fraction = db.execute('SELECT units FROM market_cash_fractions WHERE user_id=?', (user,)).fetchone()
            rows = [dict(row) for row in db.execute('''SELECT h.*,s.price FROM market_holdings h
                JOIN market_symbols s ON s.symbol=h.symbol WHERE user_id=? ORDER BY s.ordinal''', (user,))]
            trades = [dict(row) for row in db.execute('SELECT * FROM market_trades WHERE user_id=? ORDER BY id DESC LIMIT 100', (user,))]
            return dict(cash=account['balance']*SCALE+(fraction[0] if fraction else 0),holdings=rows,trades=trades)
        finally:
            db.close()

    def chart(self, symbol, stamp, level='hour'):
        """가격 차트용 OHLC를 제한된 크기로 읽고 지수는 동일 시점 종가로 계산한다."""
        if symbol not in SYMBOLS and symbol not in ('NEX10','NEX15'):
            raise ValueError('차트를 표시할 종목 또는 지수가 없습니다.')
        if level not in ('minute','hour','day'):
            raise ValueError('지원하지 않는 차트 주기입니다.')
        db = self.connect()
        try:
            if symbol in SYMBOLS:
                return [dict(row) for row in reversed(db.execute('SELECT bucket,open,high,low,close FROM market_bars WHERE symbol=? AND level=? ORDER BY bucket DESC LIMIT 240', (symbol,level)).fetchall())]
            n = 10 if symbol=='NEX10' else 15
            denominator = db.execute('SELECT SUM(base_price) FROM market_symbols WHERE ordinal<=?', (n,)).fetchone()[0]
            return [dict(bucket=row['bucket'],close=row['close']*1000*SCALE//denominator) for row in reversed(db.execute('''SELECT b.bucket,SUM(b.close) AS close FROM market_bars b
                JOIN market_symbols s ON s.symbol=b.symbol WHERE b.level=? AND s.ordinal<=?
                GROUP BY b.bucket HAVING COUNT(*)=? ORDER BY b.bucket DESC LIMIT 240''', (level,n,n)).fetchall())]
        finally:
            db.close()

    def metrics(self, day):
        """총 매도 발행·매수/수수료 소각·순발행과 거래량을 분리하여 집계한다."""
        db = self.connect()
        try:
            row = db.execute('''SELECT COALESCE(SUM(minted),0) minted,COALESCE(SUM(burned),0) burned,
                COALESCE(SUM(turnover),0) turnover,COALESCE(SUM(trades),0) trades FROM market_daily WHERE day=?''', (day,)).fetchone()
            return dict(row)
        finally:
            db.close()

    def maintenance(self, stamp):
        """체크포인트와 SQLite 온라인 백업을 주가 계산·Discord 전송과 분리한다."""
        db = self.connect()
        try:
            db.execute("DELETE FROM market_quotes WHERE (status='pending' AND expires_at<?) OR (status='done' AND expires_at<?)",
                       (stamp-7*86400,stamp-90*86400))
            db.commit()
            state = db.execute('SELECT * FROM market_state').fetchone()
            if stamp-state['last_checkpoint'] >= self.config['checkpoint_minutes']*60:
                db.execute('PRAGMA wal_checkpoint(PASSIVE)')
                db.execute('UPDATE market_state SET last_checkpoint=? WHERE id=1', (stamp,))
                db.commit()
            if stamp-state['last_backup'] >= self.config['backup_hours']*3600:
                folder = self.path.parent / 'stock_backups'
                folder.mkdir(parents=True,exist_ok=True)
                target = folder / f'{self.path.stem}-{stamp}.sqlite3'
                backup = sqlite3.connect(target)
                try:
                    db.backup(backup,pages=256)
                finally:
                    backup.close()
                db.execute('UPDATE market_state SET last_backup=? WHERE id=1', (stamp,))
                db.commit()
                for old in sorted(folder.glob(f'{self.path.stem}-*.sqlite3'),key=lambda p:p.stat().st_mtime,reverse=True)[self.config['backup_keep']:]:
                    old.unlink()
        finally:
            db.close()
