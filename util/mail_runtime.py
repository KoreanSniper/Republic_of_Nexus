"""우편 배송 정산과 도착 알림을 관리한다."""

import time
import logging

import discord

from util import mail
from util.db_setup import db
from util.economy import nex
from util.moderation import transaction

LOGGER = logging.getLogger(__name__)


def migrate_runtime():
    """배송 원장과 알림 기록을 보존형으로 생성한다."""
    mail.migrate(db)

    with transaction(db) as cursor:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS mail_notifications (
                mail_id INTEGER PRIMARY KEY
                    REFERENCES citizen_mail(id),
                attempted_at INTEGER NOT NULL,
                status TEXT NOT NULL,
                error TEXT
            )
        """)


async def notify(cog):
    """도착한 우편의 수신자에게 한 번씩 알림을 시도한다."""
    rows = db.execute("""
        SELECT m.*
        FROM citizen_mail m
        LEFT JOIN mail_notifications n ON n.mail_id=m.id
        WHERE m.delivered_at IS NOT NULL
        AND n.mail_id IS NULL
        ORDER BY m.delivered_at,m.id
        LIMIT 20
    """).fetchall()

    for row in rows:
        status = 'sent'
        error_name = None

        try:
            user = await cog.bot.fetch_user(row['recipient_id'])

            embed = discord.Embed(
                title='📬 새 우편이 도착했습니다!',
                description=(
                    f"보낸 사람: <@{row['sender_id']}>\n"
                    f"우편 번호: #{row['id']}\n\n"
                    "`/우편함 확인`에서 확인할 수 있습니다."
                ),
                color=0x3498DB
            )

            if row['nex']:
                embed.add_field(
                    name='받은 Nex',
                    value=nex(row['nex'])
                )

            if row['item_id']:
                embed.add_field(
                    name='첨부 아이템',
                    value=f"{row['quantity']}개"
                )

            await user.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none()
            )

        except discord.HTTPException as error:
            status = 'failed'
            error_name = type(error).__name__

        async with cog.lock:
            with transaction(db) as cursor:
                cursor.execute("""
                    INSERT OR IGNORE INTO mail_notifications
                    VALUES (?, ?, ?, ?)
                """, (
                    row['id'],
                    int(time.time()),
                    status,
                    error_name
                ))


async def process(cog):
    """배송 정산 후 Discord 알림을 별도로 처리한다."""
    async with cog.lock:
        mail.process_due(db)

    await notify(cog)
