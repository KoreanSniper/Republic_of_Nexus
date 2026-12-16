"""광고 일일 이용료와 게시 상태를 경제 원장과 같은 거래로 보존한다."""

from pathlib import Path

from util.config_values import read_config
from util.database_runtime import migrate_namespace
from util.economy import active_account, move_money, next_midnight, validate_amount
from util.moderation import transaction, audit_change

ROOT = Path(__file__).resolve().parents[1]


def daily_price():
    """일일 광고 요금을 중앙 Nex 설정에서 읽는다."""
    value = read_config(ROOT/'config/advertising.json')['daily_price']
    return validate_amount(value)


def migrate_advertising(db):
    """기존 선거 광고 기록을 보존하고 일반 일일 광고 계약을 추가한다."""
    migrate_namespace(db, 'advertising.subscriptions', [(1, '일일 텍스트 광고 계약과 결제 기록', (
        '''CREATE TABLE advertising_subscriptions(
            id TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES citizens(user_id),
            content TEXT NOT NULL,daily_price INTEGER NOT NULL CHECK(daily_price>0),
            created_at INTEGER NOT NULL,activated_at INTEGER,next_due INTEGER,
            channel_id INTEGER UNIQUE,message_id INTEGER,
            state TEXT NOT NULL CHECK(state IN ('PENDING','ACTIVE','STOPPED')),
            renew INTEGER NOT NULL DEFAULT 1 CHECK(renew IN (0,1)),reason TEXT NOT NULL DEFAULT '')''',
        '''CREATE TABLE advertising_payments(
            subscription_id TEXT NOT NULL REFERENCES advertising_subscriptions(id),
            due_at INTEGER NOT NULL,amount INTEGER NOT NULL CHECK(amount>0),paid_at INTEGER NOT NULL,
            PRIMARY KEY(subscription_id,due_at))''',
        'CREATE INDEX advertising_due ON advertising_subscriptions(state,next_due)',
    ))])


class AdSubscriptions:
    """Discord API와 분리하여 결제·자동 갱신·종료 예약을 처리한다."""

    def __init__(self, db):
        """주입받은 원장만 사용하여 실제 서버와 분리해서 검사할 수 있게 한다."""
        self.db = db

    def get(self, ident):
        """광고 계약의 현재 상태를 사전으로 반환한다."""
        row = self.db.execute('SELECT * FROM advertising_subscriptions WHERE id=?', (ident,)).fetchone()
        return dict(row) if row else None

    def purchase(self, ident, user, content, quoted_price, now):
        """가격 재확인·잔액 차감·계약 생성을 한 번의 거래로 확정한다."""
        content = content.strip()
        if not 1 <= len(content) <= 2000:
            raise ValueError('광고 내용은 1~2,000자로 입력하세요.')
        if quoted_price != daily_price():
            raise ValueError('광고 요금이 변경되었습니다. 새 요금을 확인한 뒤 다시 신청하세요.')
        with transaction(self.db) as cursor:
            previous = cursor.execute('SELECT * FROM advertising_subscriptions WHERE id=?', (ident,)).fetchone()
            if previous:
                if (previous['user_id'], previous['content'], previous['daily_price']) != (user, content, quoted_price):
                    raise ValueError('이미 다른 내용으로 처리한 신청입니다.')
                return dict(previous)
            active_account(cursor, user)
            cursor.execute('''INSERT INTO advertising_subscriptions
                (id,user_id,content,daily_price,created_at,state) VALUES (?,?,?,?,?,'PENDING')''',
                (ident, user, content, quoted_price, now))
            move_money(cursor, f'user:{user}', 'sink', quoted_price, 'advertising_subscription',
                       f'advertising:{ident}:initial', now, '일일 광고 첫 이용료')
            cursor.execute('INSERT INTO advertising_payments VALUES (?,?,?,?)', (ident, now, quoted_price, now))
            audit_change(cursor, user, '광고 신청', f'광고 {ident} · 일일 요금 {quoted_price} Nex', user)
        return self.get(ident)

    def activate(self, ident, channel, message, now):
        """게시 완료 후에만 자동 결제 예정 시각을 설정한다."""
        with transaction(self.db) as cursor:
            cursor.execute('''UPDATE advertising_subscriptions SET channel_id=?,message_id=?,
                activated_at=?,next_due=?,state='ACTIVE' WHERE id=? AND state='PENDING' ''',
                (channel, message, now, next_midnight(now), ident))
        return self.get(ident)

    def cancel(self, ident, user, now, admin=False):
        """신청자 또는 확인된 관리자의 삭제 요청과 자동 결제 종료를 함께 저장한다."""
        with transaction(self.db) as cursor:
            row = cursor.execute('SELECT * FROM advertising_subscriptions WHERE id=?', (ident,)).fetchone()
            if not row or (row['user_id'] != user and not admin):
                raise ValueError('신청자 본인 또는 관리자만 광고를 삭제할 수 있습니다.')
            if row['state'] != 'STOPPED':
                cursor.execute("UPDATE advertising_subscriptions SET renew=0,state='STOPPED',reason='삭제 요청' WHERE id=?", (ident,))
                audit_change(cursor, user, '광고 삭제 요청', f'광고 {ident}', row['user_id'])
        return self.get(ident)

    def settle(self, now, limit=100):
        """누락된 일일 결제를 예정 시각순으로 처리하고 잔액 부족 시 즉시 중지한다."""
        count = 0
        with transaction(self.db) as cursor:
            while count < limit:
                row = cursor.execute("SELECT * FROM advertising_subscriptions WHERE state='ACTIVE' AND next_due<=? ORDER BY next_due,id LIMIT 1", (now,)).fetchone()
                if not row:
                    break
                due, user = row['next_due'], row['user_id']
                account = cursor.execute('SELECT balance,is_active FROM citizens WHERE user_id=?', (user,)).fetchone()
                reason = '자동 결제 해지' if not row['renew'] else '시민 계좌 비활성' if not account or not account['is_active'] else '잔액 부족' if account['balance'] < row['daily_price'] else None
                if reason:
                    cursor.execute("UPDATE advertising_subscriptions SET state='STOPPED',reason=? WHERE id=?", (reason, row['id']))
                    audit_change(cursor, user, '광고 게시 중지', f'광고 {row["id"]} · {reason}', user)
                else:
                    paid = cursor.execute('SELECT 1 FROM advertising_payments WHERE subscription_id=? AND due_at=?', (row['id'], due)).fetchone()
                    if not paid:
                        move_money(cursor, f'user:{user}', 'sink', row['daily_price'], 'advertising_subscription',
                                   f'advertising:{row["id"]}:{due}', now, '일일 광고 갱신 이용료', effective_at=due)
                        cursor.execute('INSERT INTO advertising_payments VALUES (?,?,?,?)', (row['id'], due, row['daily_price'], now))
                    cursor.execute('UPDATE advertising_subscriptions SET next_due=? WHERE id=?', (next_midnight(due), row['id']))
                count += 1
        return count
