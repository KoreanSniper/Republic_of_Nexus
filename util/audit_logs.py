"""메시지·슬래시 명령 로그를 비밀값 없이 저장하고 전송 대기열로 관리한다."""

import json
import logging
import re
import time

from discord import app_commands

from util.db_utils import create_table, add_column

LOGGER = logging.getLogger(__name__)
SECRET_ASSIGNMENT = re.compile(
    r"\b(?P<key>[A-Z0-9_-]+)[\"']?\s*[:=]\s*", re.IGNORECASE | re.ASCII
)
DISCORD_TOKEN = re.compile(r"(?<![A-Za-z0-9_-])(?:mfa\.[A-Za-z0-9_-]{20,}|[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{20,})(?![A-Za-z0-9_-])")
AUTHORIZATION = re.compile(r"(?i)\b(?:Bearer|Bot)\s+[A-Za-z0-9_.-]{16,}")
SENSITIVE_KEYS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "API_KEY", "PRIVATE_KEY", "CREDENTIAL", "AUTHORIZATION", "COOKIE")


def redact_content(content, bot_token=None):
    """로그에 쓰기 전에 알려진 토큰과 비밀값 할당 표현을 가린다."""
    text = str(content or "")
    if bot_token:
        text = text.replace(bot_token, "[토큰 비공개]")
    text = DISCORD_TOKEN.sub("[토큰 비공개]", text)
    text = AUTHORIZATION.sub("[인증 정보 비공개]", text)
    text = re.sub(r'(비밀번호|비밀키|인증정보|인증키)\s*[:=]\s*[^\r\n]+',r'\1: [비공개]',text)
    parts, end = [], 0
    for match in SECRET_ASSIGNMENT.finditer(text):
        if match.start() < end or not any(key in match["key"].upper().replace('-','_') for key in SENSITIVE_KEYS):
            continue
        parts.append(text[end:match.end()])
        parts.append("[비공개]")
        ends = [index for char in ("\r", "\n") if (index := text.find(char, match.end())) >= 0]
        end = min(ends) if ends else len(text)
    parts.append(text[end:])
    return "".join(parts)


def migrate_audit_logs(db):
    """기존 데이터를 보존하며 로그 대기열과 가려진 메시지 상태 테이블을 추가한다."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        cursor = db.cursor()
        create_table(cursor, "audit_log_outbox", {
            "event_key": "TEXT PRIMARY KEY",
            "kind": "TEXT NOT NULL CHECK(kind IN ('message','command'))",
            "payload": "TEXT NOT NULL",
            "created_at": "INTEGER NOT NULL",
            "delivered_at": "INTEGER",
            "message_id": "INTEGER",
            "attempts": "INTEGER NOT NULL DEFAULT 0",
            "error": "TEXT",
        })
        create_table(cursor, "audit_message_cache", {
            "message_id": "INTEGER PRIMARY KEY",
            "guild_id": "INTEGER NOT NULL",
            "channel_id": "INTEGER NOT NULL",
            "user_id": "INTEGER NOT NULL",
            "content": "TEXT NOT NULL",
            "attachment_count": "INTEGER NOT NULL DEFAULT 0",
            "source_created_at": "INTEGER NOT NULL",
            "updated_at": "INTEGER NOT NULL",
            "revision": "INTEGER NOT NULL DEFAULT 0",
        })
        cursor.execute("CREATE INDEX IF NOT EXISTS audit_outbox_pending ON audit_log_outbox(delivered_at,created_at)")
        for name, definition in {"author_name": "TEXT", "avatar_url": "TEXT", "attachments": "TEXT NOT NULL DEFAULT '[]'"}.items():
            add_column(cursor, "audit_message_cache", name, definition)


def enqueue_audit(cursor, key, kind, payload):
    """같은 이벤트 키를 중복 저장하지 않고 채널 전송용 로그를 예약한다."""
    from util.log_store import clean,from_audit
    payload=clean(payload)
    if kind=='command' and payload.get('command')=='선거 투표':
        payload['arguments']='비밀투표 인자는 기록하지 않습니다.'
    if kind=='message':
        from util.log_store import settings
        limit=settings()['message_content_max_chars']
        for field in ('content','before_content','after_content'):
            if isinstance(payload.get(field),str):payload[field]=payload[field][:limit]
    changed=cursor.execute(
        "INSERT OR IGNORE INTO audit_log_outbox(event_key,kind,payload,created_at) VALUES (?,?,?,?)",
        (key, kind, json.dumps(payload, ensure_ascii=False), int(time.time())),
    ).rowcount
    from_audit(cursor,key,kind,payload)
    return changed


def command_name(interaction):
    """명령 인자 값은 읽지 않고 그룹과 하위 명령 이름만 조합한다."""
    data = interaction.data or {}
    names = [str(data.get("name", "알 수 없는 명령"))]
    options = data.get("options") or []
    while options:
        option = next((item for item in options if item.get("type") in (1, 2)), None)
        if option is None:
            break
        names.append(str(option.get("name", "")))
        options = option.get("options") or []
    return " ".join(names)[:100]


def command_arguments(interaction, bot_token=None):
    """명령의 일반 인자는 표시하되 비밀 이름과 토큰 값은 가린다."""
    if command_name(interaction)=='선거 투표':
        return '비밀투표 인자는 기록하지 않습니다.'
    options = (interaction.data or {}).get('options') or []
    while any(item.get('type') in (1, 2) for item in options):
        options = next(item for item in options if item.get('type') in (1, 2)).get('options') or []
    parts = []
    for item in options:
        name = str(item.get('name', '인자'))
        value = str(item.get('value', '없음'))
        if any(key in name.upper() for key in SENSITIVE_KEYS):
            value = '[비공개]'
        elif item.get('type') in (6, 7, 8):
            prefix = {6: '@', 7: '#', 8: '@&'}[item['type']]
            value = f'<{prefix}{value}>'
        parts.append(f'{name}: {redact_content(value, bot_token)[:300]}')
    return '\n'.join(parts)[:900] or '없음'


def mark_command_failure(interaction,error):
    """기존 오류 안내기가 처리한 명령 실패도 완료 이벤트에서 성공으로 오인하지 않게 한다."""
    kind=getattr(getattr(interaction,'type',None),'value',getattr(interaction,'type',None))
    extras=getattr(interaction,'extras',None)
    if kind==2 and isinstance(extras,dict):
        extras['audit_result']='failed'
        extras['audit_error_type']=type(getattr(error,'original',error)).__name__


class AuditCommandTree(app_commands.CommandTree):
    """기존 Cog 오류 처리와 함께 슬래시 명령 시작·실패를 기록한다."""

    async def interaction_check(self, interaction):
        """지정 서버만 허용하고 명령 실행 전에 인자를 제외한 메타데이터를 기록한다."""
        if interaction.guild_id != self.client.target_guild.id:
            return False
        from util.system_runtime import allow_interaction
        if not await allow_interaction(self.client,interaction):return False
        audit = self.client.get_cog("AuditLogs")
        if audit:
            try:
                audit.record_command(interaction, "started")
            except Exception:
                LOGGER.exception("명령 시작 로그 저장 실패")
        return True

    async def on_error(self, interaction, error):
        """Cog가 처리한 오류도 한 번 기록하고 기존 Discord 오류 처리로 전달한다."""
        audit = self.client.get_cog("AuditLogs")
        if audit and interaction.guild_id == self.client.target_guild.id:
            try:
                audit.record_command(interaction, "failed", type(getattr(error, "original", error)).__name__)
            except Exception:
                LOGGER.exception("명령 실패 로그 저장 실패")
        await super().on_error(interaction, error)
        if not interaction.response.is_done():
            system=self.client.get_cog('System')
            if system:await system.explain(interaction,getattr(error,'original',error))
