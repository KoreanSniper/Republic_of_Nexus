"""임시 SQLite로 상품 가격의 날짜별 변동·확률·재실행을 검증한다."""

import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from util.economy import KST, DAY
from util.state_shops import default_catalog
from util.state_shop_prices import DEFAULT_POLICY, migrate_prices, move_price, priced_catalog, up_probability, price_policy


class PriceTests(unittest.TestCase):
    """운영 데이터 없이 기본가 보존과 당일 가격의 원자성을 확인한다."""

    def setUp(self):
        """독립된 가격 원장과 기본가 100의 고정 상품을 준비한다."""
        self.db = sqlite3.connect(':memory:')
        migrate_prices(self.db)
        self.config = default_catalog('2026-12')
        self.config['price_fluctuation'] = {'interval_days': 1}
        self.config['fixed_products'][0].update(role_id='123', price=100)
        self.stamp = int(datetime(2026, 12, 7, tzinfo=KST).timestamp())

    def tearDown(self):
        """테스트 메모리 연결만 닫는다."""
        self.db.close()

    def test_boundary_probabilities(self):
        """낮은 가격의 하락 확률과 높은 가격의 상승 확률이 각각 줄어든다."""
        self.assertEqual(up_probability(100, 100, DEFAULT_POLICY), 50)
        self.assertEqual(up_probability(10, 100, DEFAULT_POLICY), 75)
        self.assertEqual(up_probability(9, 100, DEFAULT_POLICY), 75)
        self.assertEqual(up_probability(1000, 100, DEFAULT_POLICY), 25)
        self.assertEqual(up_probability(1001, 100, DEFAULT_POLICY), 25)
        self.assertEqual(move_price(10, 100, DEFAULT_POLICY, lambda maximum: 74)[2], 'up')
        self.assertEqual(move_price(10, 100, DEFAULT_POLICY, lambda maximum: 75)[2], 'down')
        self.assertEqual(move_price(1000, 100, DEFAULT_POLICY, lambda maximum: 25)[2], 'down')

    def test_ten_percent_integer_rounding_and_valid_limits(self):
        """전일가 ±10%를 올림하며 0 Nex·최대 허용 금액 초과를 막는다."""
        self.assertEqual(move_price(100, 100, DEFAULT_POLICY, lambda maximum: 0)[0], 110)
        self.assertEqual(move_price(100, 100, DEFAULT_POLICY, lambda maximum: 99)[0], 90)
        self.assertEqual(move_price(101, 100, DEFAULT_POLICY, lambda maximum: 99)[0], 91)
        self.assertEqual(move_price(1, 10, DEFAULT_POLICY, lambda maximum: 99)[0], 1)
        self.assertEqual(move_price(10**12, 10**12, DEFAULT_POLICY, lambda maximum: 0)[0], 10**12)

    def test_midnight_rollover_and_same_day_no_reroll(self):
        """첫날 기본가·자정 변동·당일 재조회 결과가 동일하다."""
        original = copy.deepcopy(self.config)
        first = priced_catalog(self.db, self.config, self.stamp, lambda maximum: 0)
        second = priced_catalog(self.db, self.config, self.stamp + DAY, lambda maximum: 0)
        third = priced_catalog(self.db, self.config, self.stamp + DAY + 100, lambda maximum: 99)
        self.assertEqual(first['fixed_products'][0]['price'], 100)
        self.assertEqual(second['fixed_products'][0]['price'], 110)
        self.assertEqual(second, third)
        self.assertEqual(self.config, original)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM state_shop_price_history').fetchone()[0], 1)

    def test_offline_catchup_in_daily_order(self):
        """오프라인 삼 일의 변동이 날짜순으로 한 번씩 누적된다."""
        priced_catalog(self.db, self.config, self.stamp)
        result = priced_catalog(self.db, self.config, self.stamp + 3 * DAY, lambda maximum: 0)
        self.assertEqual(result['fixed_products'][0]['price'], 134)
        rows = self.db.execute('SELECT processed_at,price FROM state_shop_price_history ORDER BY processed_at').fetchall()
        self.assertEqual(rows, [(self.stamp + DAY, 110), (self.stamp + 2 * DAY, 121), (self.stamp + 3 * DAY, 134)])

    def test_failed_catchup_rolls_back_all_days(self):
        """추첨 도중 오류가 나면 일부 날짜만 저장되지 않는다."""
        priced_catalog(self.db, self.config, self.stamp)
        calls = []
        def draw(maximum):
            """두 번째 날짜 추첨에서 실패하는 가짜 난수다."""
            calls.append(maximum)
            if len(calls) == 2:
                raise ValueError('검사 실패')
            return 0
        with self.assertRaises(ValueError):
            priced_catalog(self.db, self.config, self.stamp + 3 * DAY, draw)
        self.assertEqual(self.db.execute('SELECT price FROM state_shop_prices').fetchone()[0], 100)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM state_shop_price_history').fetchone()[0], 0)

    def test_missing_prices_are_not_invented(self):
        """미설정 상품에 가격을 만들거나 가격 이력을 생성하지 않는다."""
        config = default_catalog('2026-12')
        self.assertEqual(priced_catalog(self.db, config, self.stamp), config)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM state_shop_prices').fetchone()[0], 0)

    def test_base_price_change_creates_new_series(self):
        """관리자의 기본가 변경은 새 계열을 시작하고 과거 가격 이력을 보존한다."""
        priced_catalog(self.db, self.config, self.stamp)
        priced_catalog(self.db, self.config, self.stamp + DAY, lambda maximum: 0)
        self.config['fixed_products'][0]['price'] = 200
        result = priced_catalog(self.db, self.config, self.stamp + DAY)
        self.assertEqual(result['fixed_products'][0]['price'], 200)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM state_shop_prices').fetchone()[0], 2)

    def test_limited_prices_stop_after_three_month_period(self):
        """판매 기간 종료 후 과거 한정 상품의 가격을 계속 추첨하지 않는다."""
        self.config['fixed_products'][0]['price'] = None
        self.config['monthly_products']['2026-12']['1'][0].update(role_id='124', price=100)
        before = int(datetime(2027, 2, 27, tzinfo=KST).timestamp())
        ending = int(datetime(2027, 3, 1, tzinfo=KST).timestamp())
        priced_catalog(self.db, self.config, before)
        result = priced_catalog(self.db, self.config, ending + 5 * DAY, lambda maximum: 0)
        self.assertEqual(result['monthly_products']['2026-12']['1'][0]['price'], 110)
        self.assertEqual(self.db.execute('SELECT MAX(processed_at) FROM state_shop_price_history').fetchone()[0], ending - DAY)

    def test_persistent_and_concurrent_connections_do_not_reroll(self):
        """재접속과 두 연결의 동시 조회에서도 날짜당 가격은 한 번만 변한다."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'prices.db'
            db = sqlite3.connect(path)
            try:
                migrate_prices(db)
                priced_catalog(db, self.config, self.stamp)
            finally:
                db.close()
            def load():
                """각 스레드의 별도 연결로 같은 날짜 가격을 읽는다."""
                connection = sqlite3.connect(path, timeout=5)
                try:
                    return priced_catalog(connection, self.config, self.stamp + DAY, lambda maximum: 0)['fixed_products'][0]['price']
                finally:
                    connection.close()
            with ThreadPoolExecutor(max_workers=2) as executor:
                self.assertEqual(list(executor.map(lambda index: load(), range(2))), [110, 110])
            db = sqlite3.connect(path)
            try:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM state_shop_price_history').fetchone()[0], 1)
            finally:
                db.close()

    def test_invalid_policy_rejected(self):
        """확률 범위와 저가·고가 보정 방향이 잘못된 설정을 거부한다."""
        for change in ({'interval_days': 0}, {'interval_days': True}, {'daily_change_percent': 100}, {'normal_up_probability_percent': True},
                       {'low_up_probability_percent': 50}, {'high_up_probability_percent': 60}):
            with self.assertRaises(ValueError):
                price_policy({'price_fluctuation': change})

    def test_three_day_interval_and_offline_recovery(self):
        """삼 일 전에 추첨하지 않고 누락된 삼 일 주기를 순서대로 처리한다."""
        self.config['price_fluctuation']['interval_days'] = 3
        priced_catalog(self.db, self.config, self.stamp, lambda maximum: 0)
        early = priced_catalog(self.db, self.config, self.stamp + 2 * DAY, lambda maximum: 0)
        self.assertEqual(early['fixed_products'][0]['price'], 100)
        result = priced_catalog(self.db, self.config, self.stamp + 9 * DAY, lambda maximum: 0)
        self.assertEqual(result['fixed_products'][0]['price'], 134)
        dates = [row[0] for row in self.db.execute('SELECT processed_at FROM state_shop_price_history ORDER BY processed_at')]
        self.assertEqual(dates, [self.stamp + days * DAY for days in (3, 6, 9)])

    def test_interval_change_preserves_price_and_rebases_next_due(self):
        """일일 변동에서 삼 일로 바꿔도 현재가·과거 이력을 보존한다."""
        priced_catalog(self.db, self.config, self.stamp)
        priced_catalog(self.db, self.config, self.stamp + DAY, lambda maximum: 0)
        self.config['price_fluctuation']['interval_days'] = 3
        early = priced_catalog(self.db, self.config, self.stamp + 2 * DAY, lambda maximum: 0)
        self.assertEqual(early['fixed_products'][0]['price'], 110)
        due = self.db.execute('SELECT next_due_at FROM state_shop_prices').fetchone()[0]
        self.assertEqual(due, self.stamp + 4 * DAY)
        later = priced_catalog(self.db, self.config, due, lambda maximum: 0)
        self.assertEqual(later['fixed_products'][0]['price'], 121)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM state_shop_price_history').fetchone()[0], 2)


if __name__ == '__main__':
    unittest.main()
