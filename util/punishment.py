"""재산 변경 없이 수동 처벌 권한과 처리 기록을 관리한다."""

import time

import discord
from discord import app_commands

from util.db_utils import insert_data, select_data, select_one, update_data
from util.local_news import resolve_department
from util.moderation import audit_change, log_result, transaction

FLAGS = {"warn": "can_warn", "timeout": "can_timeout", "ban": "can_ban", "revoke": "can_revoke", "fine": "can_fine", "confiscate":"can_confiscate"}
KINDS = {"warn": "경고", "timeout": "타임아웃", "ban": "처형(BAN)", "fine": "벌금", "confiscate":"재산몰수"}
MAX_TIMEOUT = 28 * 86400


def clean_reason(reason, allow_empty=False):
    """처벌과 취소 사유의 공백 및 길이를 검사한다."""
    reason = reason.strip()
    if (not reason and not allow_empty) or len(reason) > 1000:
        raise ValueError("사유는 1~1000자로 입력하세요.")
    return reason


def member_policies(cursor, member):
    """해당 멤버가 가진 Discord 역할에 연결된 기존 관리자 정책을 읽는다."""
    roles = {role.id for role in member.roles}
    return [row for row in select_data(cursor, "admin_permissions") if row["role_id"] in roles]


def member_level(cursor, member):
    """서버 소유자는 0, 관리자는 등록 직급, 일반 구성원은 4로 구분한다."""
    if member.id == member.guild.owner_id:
        return 0
    return min((row["level"] for row in member_policies(cursor, member)), default=4)


def require_authority(cursor, interaction, guild_id, kind, seconds=0, amount=0):
    """실제 서버 소유자 또는 명시적으로 허용된 국가 관리자 권한을 검사한다."""
    if interaction.guild_id != guild_id or not isinstance(interaction.user, discord.Member):
        raise app_commands.CheckFailure("지정된 서버 안에서만 사용할 수 있습니다.")
    actor = interaction.user
    if actor.id == interaction.guild.owner_id:
        return 0
    if kind in ('ban', 'confiscate'):
        raise app_commands.CheckFailure('재산몰수와 영구 차단은 국왕이 확인해야 합니다.')
    rows = member_policies(cursor, actor)
    allowed = [row for row in rows if row[FLAGS[kind]]]
    if not allowed:
        raise app_commands.CheckFailure("해당 처벌 권한이 없습니다. 서버 소유자에게 관리자 권한 설정을 문의하세요.")
    if kind == "timeout" and not any(row["max_timeout"] >= seconds > 0 for row in allowed):
        raise app_commands.CheckFailure("허용된 타임아웃 상한을 초과했습니다.")
    if kind == "fine" and not any(row["max_fine"] >= amount > 0 for row in allowed):
        raise app_commands.CheckFailure("허용된 벌금 금액 상한을 초과했습니다.")
    return min(row["level"] for row in rows)


def protect_target(cursor, actor, target, kind):
    """국왕·봇·본인·동급 이상 관리자를 보호하고 Discord 역할 계층을 검사한다."""
    guild = target.guild
    if target.id in (guild.owner_id, actor.id) or target.bot:
        raise ValueError("서버 소유자, 본인 또는 봇은 처벌할 수 없습니다.")
    actor_level = member_level(cursor, actor)
    target_level = member_level(cursor, target)
    if actor.id != guild.owner_id:
        if target_level <= actor_level or target.guild_permissions.administrator or target.top_role >= actor.top_role:
            raise app_commands.CheckFailure("동급·상급 관리자 또는 Discord 상위 역할을 처벌할 수 없습니다.")
    me = guild.me
    if me is None:
        raise ValueError("봇의 서버 멤버 정보를 찾을 수 없습니다.")
    if kind == "timeout":
        if target.guild_permissions.administrator:
            raise ValueError("Discord 관리자에게는 타임아웃을 적용할 수 없습니다.")
        if not me.guild_permissions.moderate_members or me.top_role <= target.top_role:
            raise ValueError("봇의 타임아웃 권한 또는 역할 순서가 부족합니다.")
    if kind == "ban" and (not me.guild_permissions.ban_members or me.top_role <= target.top_role):
        raise ValueError("봇의 멤버 차단 권한 또는 역할 순서가 부족합니다.")
    return target_level


def claim_manual(db, request_id, interaction, target, kind, reason, seconds, actor_level, target_level, warning_message=None, reservation=None):
    """슬래시 요청 고유 ID로 수동 처벌을 예약하여 확인 버튼 중복 실행을 막는다."""
    with transaction(db) as cursor:
        existing = select_one(cursor, "moderation_actions", {"message_id": request_id})
        if existing:
            return existing["id"], False
        from util.legal_policy import require_legal_basis, bind_action
        require_legal_basis(cursor, interaction, target.id, kind, seconds if kind == 'timeout' else 0, reason)
        action_id = insert_data(cursor, "moderation_actions", {
            # 수동 건의 message_id에는 실제 메시지 대신 전역 고유 interaction ID를 보관한다.
            "message_id": request_id, "guild_id": interaction.guild_id,
            "channel_id": interaction.channel_id, "user_id": target.id, "rule_ids": "[]",
            "punishment_type": kind, "reason": reason, "timeout_seconds": seconds,
            "created_at": int(time.time()), "source": "manual", "executor_id": interaction.user.id,
            "executor_level": actor_level, "target_level": target_level,
            "department_id": resolve_department(cursor, target.id, [role.id for role in target.roles]),
            "warning_message": warning_message,
        })
        if reservation is not None:
            insert_data(cursor, "scheduled_executions", {"action_id": action_id, **reservation})
        bind_action(cursor, reason, action_id)
        audit_change(cursor, interaction.user.id, "수동 처벌 예약", f"처리 #{action_id} / {KINDS[kind]} / {reason}", target.id)
        return action_id, True


def claim_operation(db, request_id, action_id, kind, actor_id, reason):
    """취소·감형 요청을 외부 API 호출 전에 저장하여 재전송에 따른 이중 실행을 막는다."""
    with transaction(db) as cursor:
        if select_one(cursor, "punishment_operations", {"request_id": request_id}):
            return False
        insert_data(cursor, "punishment_operations", {
            "request_id": request_id, "action_id": action_id, "kind": kind,
            "actor_id": actor_id, "reason": reason, "created_at": int(time.time()),
        })
        return True


def finish_operation(db, request_id, action_id, event, actor_id, reason, changes=None, error=None):
    """처벌 변경의 실제 성공·실패와 감사 기록을 동일 트랜잭션에 반영한다."""
    with transaction(db) as cursor:
        status = "failed" if error else "success"
        if changes:
            update_data(cursor, "moderation_actions", changes, {"id": action_id})
        update_data(cursor, "punishment_operations", {
            "status": status, "finished_at": int(time.time()), "error": error,
        }, {"request_id": request_id})
        action = select_one(cursor, "moderation_actions", {"id": action_id})
        if not error and action["punishment_id"]:
            if changes and changes.get("is_revoked"):
                update_data(cursor, "punishments", {
                    "is_revoked": 1, "revoked_by": actor_id, "revoked_at": changes["revoked_at"],
                    "revoke_reason": reason,
                }, {"id": action["punishment_id"]})
            elif changes and "timeout_applied_until" in changes:
                update_data(cursor, "punishments", {
                    "duration": changes["timeout_seconds"], "expires_at": changes["timeout_applied_until"],
                }, {"id": action["punishment_id"]})
        if not error and changes and "timeout_applied_until" in changes:
            cursor.execute("INSERT OR IGNORE INTO punishment_timeout_history VALUES (?,?,?)",
                           (action_id, changes["timeout_applied_until"], int(time.time())))
        detail = f"{reason} / {error}" if error else reason
        log_result(cursor, "처벌 변경 실패" if error else event, status, detail, action_id, actor_id)
        audit_change(cursor, actor_id, event, f"처리 #{action_id}: {detail}", action["user_id"])
