"""재시작 가능한 시민 서비스·예약 제재·교통 스키마와 공통 처리를 제공한다."""

import asyncio
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord

from util.db_utils import add_column, select_one
from util.moderation import transaction

KST = ZoneInfo("Asia/Seoul")
PANEL_LOCKS = {}


def migrate_civic(db):
    """원래 시민·거래·이동 데이터를 유지하며 예약과 공개 패널 추적 구조를 추가한다."""
    with transaction(db) as cursor:
        cursor.execute("CREATE TABLE IF NOT EXISTS scheduled_executions (action_id INTEGER PRIMARY KEY REFERENCES moderation_actions(id),user_id INTEGER NOT NULL,due_at INTEGER NOT NULL,original_roles TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'preparing',next_run INTEGER NOT NULL DEFAULT 0,error TEXT,completed_at INTEGER)")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_scheduled_execution ON scheduled_executions(user_id) WHERE status IN ('preparing','scheduled')")
        cursor.execute("CREATE TABLE IF NOT EXISTS citizenship_grants (user_id INTEGER PRIMARY KEY,requested_at INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',error TEXT)")
        cursor.execute("CREATE TABLE IF NOT EXISTS law_threads (group_key TEXT PRIMARY KEY,name TEXT NOT NULL,thread_id INTEGER)")
        cursor.execute("CREATE TABLE IF NOT EXISTS transport_services (id INTEGER PRIMARY KEY,departure INTEGER NOT NULL REFERENCES departments(id),destination INTEGER NOT NULL REFERENCES departments(id),transport_id INTEGER NOT NULL REFERENCES transport_types(id),price INTEGER NOT NULL CHECK(price>=0),duration_seconds INTEGER NOT NULL CHECK(duration_seconds>0),is_active INTEGER NOT NULL DEFAULT 1,CHECK(departure!=destination))")
        for name, definition in {"request_key": "TEXT", "history_id": "INTEGER REFERENCES travel_history(id)",
                                 "next_run": "INTEGER NOT NULL DEFAULT 0", "error": "TEXT", "travel_role_id": "INTEGER"}.items():
            add_column(cursor, "travel", name, definition)
        add_column(cursor, "travel_history", "request_key", "TEXT")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS travel_request_once ON travel_history(request_key) WHERE request_key IS NOT NULL")


def expand_departments(db):
    """기존 외래 키와 지역 데이터를 보존하면서 10개 지역 제한만 제거한다."""
    sql = db.execute("SELECT sql FROM sqlite_master WHERE name='departments'").fetchone()[0]
    if "BETWEEN 1 AND 10" not in sql:
        return
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        with transaction(db) as cursor:
            cursor.execute(sql.replace("departments", "departments_expanded", 1).replace("CHECK(id BETWEEN 1 AND 10)", "CHECK(id>0)"))
            cursor.execute("INSERT INTO departments_expanded SELECT * FROM departments")
            cursor.execute("DROP TABLE departments")
            cursor.execute("ALTER TABLE departments_expanded RENAME TO departments")
            if cursor.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("지역 확장 중 외래 키 검증에 실패하여 변경을 취소합니다.")
    finally:
        db.execute("PRAGMA foreign_keys=ON")


def next_execution_time(stamp):
    """현재 시각 이후 처음 도달하는 한국 시간 오후 10시를 반환한다."""
    now = datetime.fromtimestamp(stamp, KST)
    due = now.replace(hour=22, minute=0, second=0, microsecond=0)
    if due.timestamp() <= stamp:
        due += timedelta(days=1)
    return int(due.timestamp())


def execution_pending(cursor, user_id):
    """예약 BAN 대기 중인 사용자의 역할 재획득이나 이동을 막기 위한 상태를 반환한다."""
    return cursor.execute("SELECT 1 FROM scheduled_executions WHERE user_id=? AND status IN ('preparing','scheduled')", (user_id,)).fetchone() is not None


def has_active_prison_sentence(db, user_id, stamp):
    """감옥 기능이 등록된 경우에만 현재 유효한 형기가 있는지 확인한다."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prison_sentences'").fetchone() is None:
        return False
    return db.execute("""SELECT 1 FROM prison_sentences p JOIN moderation_actions a ON a.id=p.action_id
        WHERE p.user_id=? AND p.active=1 AND (p.ends_at IS NULL OR p.ends_at>?)
        AND a.is_revoked=0 AND a.is_false_positive=0 LIMIT 1""", (user_id, stamp)).fetchone() is not None


def require_service_member(bot, interaction, db):
    """지정 서버의 실제 사용자만 시민 서비스 버튼을 사용하게 한다."""
    if interaction.guild_id != bot.target_guild.id or not isinstance(interaction.user, discord.Member) or interaction.user.bot:
        raise ValueError("지정된 서버의 사용자만 이용할 수 있습니다.")
    if execution_pending(db.cursor(), interaction.user.id):
        raise ValueError("예약 제재 대기 중에는 시민권 신청과 이동을 이용할 수 없습니다.")


async def ensure_panel(bot, db, channel, key, embed, view, page_builder=None, legacy_custom_ids=()):
    """저장 ID와 기존 패널의 고유 버튼을 확인하여 중복 없이 메시지를 갱신한다."""
    lock = PANEL_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        row = select_one(db.cursor(), "settings", {"key": key})
        message = None
        if row:
            try:
                message = await channel.fetch_message(int(row["value"]))
            except discord.NotFound:
                pass
        if message is None:
            marker = next((item.custom_id for item in view.children if getattr(item, "custom_id", None)), None)
            markers = tuple(item for item in (marker, *legacy_custom_ids) if item)
            async for candidate in channel.history(limit=None):
                if candidate.author.id == bot.user.id and any(item in str([component.to_dict() for component in candidate.components]) for item in markers):
                    message = candidate
                    break
        if message is None:
            message = await channel.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        else:
            if message.author.id != bot.user.id:
                raise ValueError("저장된 패널 메시지가 봇 소유가 아닙니다.")
            if page_builder is not None:
                page = 0
                if message.embeds:
                    try:
                        page = max(0, int((message.embeds[0].footer.text or "").rsplit("|", 1)[-1].split("/")[0].strip()) - 1)
                    except ValueError:
                        pass
                embed, view = page_builder(page)
            await message.edit(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        with transaction(db) as cursor:
            cursor.execute("INSERT INTO settings(key,value,description) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (key, str(message.id), "공개 서비스 패널 메시지 ID"))
        return message


def load_config(path, field):
    """비밀 설정과 분리된 공개 기능 설정 JSON을 읽고 최상위 목록을 검증한다."""
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict) or not isinstance(payload.get(field), list):
        raise ValueError(f"{path.name}: {field} 목록이 필요합니다.")
    return payload
