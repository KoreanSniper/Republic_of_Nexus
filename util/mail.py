"""시민 간 우편 발송과 배송 중 첨부물을 관리한다."""

import time
import logging
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

from util.config_values import read_config, nex_value
from util.content import ContentService
from util.economy import active_account, move_money, validate_amount
from util.moderation import transaction
from util.transport_rates import prepare_rates

ROOT = Path(__file__).resolve().parents[1]
LOGGER = logging.getLogger(__name__)


def migrate(db):
    """기존 우편을 삭제하지 않고 일반 우편 원장을 추가한다."""
    with transaction(db) as cursor:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS citizen_mail (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_key TEXT NOT NULL UNIQUE,
                sender_id INTEGER NOT NULL,
                recipient_id INTEGER NOT NULL,
                departure INTEGER NOT NULL,
                destination INTEGER NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                nex INTEGER NOT NULL DEFAULT 0 CHECK(nex >= 0),
                item_id TEXT,
                quantity INTEGER NOT NULL DEFAULT 0 CHECK(quantity >= 0),
                sent_at INTEGER NOT NULL,
                arrival_at INTEGER NOT NULL,
                delivered_at INTEGER,
                read_at INTEGER,
                last_error TEXT
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS mail_sender
            ON citizen_mail(sender_id, id)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS mail_recipient
            ON citizen_mail(recipient_id, id)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS mail_pending
            ON citizen_mail(arrival_at)
            WHERE delivered_at IS NULL
        """)


def duration(departure, destination):
    """지역 거리와 중앙 설정을 이용하여 배송 시간을 계산한다."""
    if departure == destination:
        return 0

    rates = prepare_rates(
        read_config(ROOT / 'config/transport_rates.json')
    )
    ids = rates['region_ids']
    distance = rates['distances_km'][
        ids.index(departure)
    ][ids.index(destination)]

    speed = nex_value('mail.seconds_per_100km')
    if speed <= 0:
        raise ValueError('우편 배송 속도 설정을 확인하세요.')

    seconds = distance * Decimal(speed) / 100
    return int(seconds.to_integral_value(
        rounding=ROUND_CEILING
    ))


def send(db, sender, recipient, title, body,
         amount, item_id, quantity, key):
    """발송 조건을 검사하고 첨부물 차감과 우편 등록을 확정한다."""
    stamp = int(time.time())
    validate_amount(amount, allow_zero=True)
    validate_amount(quantity, allow_zero=True)

    title = title.strip()
    body = body.strip()
    item_id = item_id.strip() if item_id else None

    if sender == recipient:
        raise ValueError('자신에게 우편을 보낼 수 없습니다.')

    if not 1 <= len(title) <= 100:
        raise ValueError('제목은 1~100자여야 합니다.')

    if len(body) > 2000:
        raise ValueError('본문은 최대 2000자입니다.')

    if bool(item_id) != bool(quantity):
        raise ValueError('아이템과 수량을 함께 지정하세요.')

    if not body and not amount and not quantity:
        raise ValueError('본문 또는 첨부물이 필요합니다.')

    content = ContentService(db) if item_id else None

    with transaction(db) as cursor:
        old = cursor.execute(
            'SELECT * FROM citizen_mail WHERE request_key=?',
            (key,)
        ).fetchone()

        if old:
            expected = (
                sender, recipient, title, body,
                amount, item_id, quantity
            )
            actual = tuple(old[k] for k in (
                'sender_id', 'recipient_id', 'title', 'body',
                'nex', 'item_id', 'quantity'
            ))
            if actual != expected:
                raise ValueError('이미 사용된 우편 요청입니다.')
            return old['id']

        source = active_account(cursor, sender)
        target = active_account(cursor, recipient)

        last = cursor.execute(
            'SELECT MAX(sent_at) FROM citizen_mail WHERE sender_id=?',
            (sender,)
        ).fetchone()[0]

        cooldown = nex_value('mail.cooldown_seconds')

        if last is not None and stamp - last < cooldown:
            raise ValueError(
                f'{cooldown - (stamp - last)}초 후 다시 발송하세요.'
            )

        departure = source['department']
        destination = target['department']
        arrival = stamp + duration(departure, destination)

        if amount:
            move_money(
                cursor, f'user:{sender}', 'sink',
                amount, 'mail_escrow_out',
                key + ':nex:out', stamp, '우편 첨부금 보관'
            )

        if item_id:
            item = content.item(cursor, item_id)

            if not item.get('tradable') or item['type'] == 'quest':
                raise ValueError('첨부할 수 없는 아이템입니다.')

            if not item.get('stackable') and quantity != 1:
                raise ValueError('해당 아이템은 한 개만 첨부할 수 있습니다.')

            owned = cursor.execute(
                'SELECT quantity FROM citizen_items '
                'WHERE user_id=? AND item_id=?',
                (recipient, item_id)
            ).fetchone()

            if not item.get('stackable') and owned and owned[0]:
                raise ValueError('수신자가 이미 보유한 아이템입니다.')

            content.change(
                cursor, sender, item_id, -quantity,
                key + ':item:out', '우편 발송', stamp, sender
            )

        cursor.execute("""
            INSERT INTO citizen_mail (
                request_key, sender_id, recipient_id,
                departure, destination, title, body,
                nex, item_id, quantity, sent_at, arrival_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            key, sender, recipient, departure, destination,
            title, body, amount, item_id, quantity,
            stamp, arrival
        ))

        mail_id = cursor.lastrowid

        if arrival <= stamp:
            deliver_one(cursor, db, mail_id, stamp)

        return mail_id


def deliver_one(cursor, db, mail_id, stamp):
    """도착한 우편의 첨부물을 한 트랜잭션에서 지급한다."""
    row = cursor.execute(
        'SELECT * FROM citizen_mail WHERE id=?',
        (mail_id,)
    ).fetchone()

    if not row or row['delivered_at'] is not None:
        return False

    if row['arrival_at'] > stamp:
        return False

    target = row['recipient_id']
    active_account(cursor, target)

    key = row['request_key']

    if row['item_id']:
        content = ContentService(db)
        item = content.item(cursor, row['item_id'])

        owned = cursor.execute(
            'SELECT quantity FROM citizen_items '
            'WHERE user_id=? AND item_id=?',
            (target, row['item_id'])
        ).fetchone()

        if not item.get('stackable') and owned and owned[0]:
            raise ValueError('수신자의 중복 보유로 배송 대기 중입니다.')

        content.change(
            cursor, target, row['item_id'], row['quantity'],
            key + ':item:in', '우편 수령', stamp
        )

    if row['nex']:
        move_money(
            cursor, 'mint', f'user:{target}',
            row['nex'], 'mail_escrow_in',
            key + ':nex:in', stamp, '우편 첨부금 지급'
        )

    cursor.execute(
        'UPDATE citizen_mail SET delivered_at=?, last_error=NULL '
        'WHERE id=? AND delivered_at IS NULL',
        (stamp, mail_id)
    )
    return True


def process_due(db):
    """도착 예정 시각이 지난 우편을 재시작 후에도 처리한다."""
    stamp = int(time.time())

    rows = db.execute(
        'SELECT id FROM citizen_mail '
        'WHERE delivered_at IS NULL AND arrival_at<=? '
        'ORDER BY arrival_at, id',
        (stamp,)
    ).fetchall()

    delivered = []

    for row in rows:
        try:
            with transaction(db) as cursor:
                if deliver_one(cursor, db, row['id'], stamp):
                    delivered.append(row['id'])
        except Exception as error:
            LOGGER.warning(
                '우편 배송 대기: %s (%s)',
                row['id'], type(error).__name__
            )
            with transaction(db) as cursor:
                cursor.execute(
                    'UPDATE citizen_mail SET last_error=? '
                    'WHERE id=? AND delivered_at IS NULL',
                    ('수령 조건 확인 중', row['id'])
                )

    return delivered


def progress(row):
    """별도의 DB 갱신 없이 현재 배송 진행률을 계산한다."""
    if row['delivered_at'] is not None:
        return 100

    total = row['arrival_at'] - row['sent_at']
    if total <= 0:
        return 99

    elapsed = int(time.time()) - row['sent_at']
    return max(0, min(99, elapsed * 100 // total))


def mark_read(db, user, mail_id):
    """배송 완료된 본인의 우편만 읽음으로 처리한다."""
    with transaction(db) as cursor:
        cursor.execute(
            'UPDATE citizen_mail SET read_at=COALESCE(read_at,?) '
            'WHERE id=? AND recipient_id=? '
            'AND delivered_at IS NOT NULL',
            (int(time.time()), mail_id, user)
        )
