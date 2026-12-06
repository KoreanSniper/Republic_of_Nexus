"""가상 제재 확정 후 역할을 격리하고 한국 시간 22시에 예약 BAN을 집행한다."""

import json
import logging
import time

import discord
from discord.ext import commands, tasks

from util.db_setup import db
from util.db_utils import select_one, update_data
from util.civic_runtime import next_execution_time
from util.moderation import audit_change, finish_action, log_result, transaction
from util.punishment import claim_manual, clean_reason, protect_target, require_authority

LOGGER = logging.getLogger(__name__)


class Executions(commands.Cog):
    """예약과 역할 변경 의도를 먼저 저장하고 재시작 후 같은 예약을 복구한다."""

    def __init__(self, bot):
        """기존 수동 제재와 잠금·로그를 공유한다."""
        self.bot = bot
        self.punishments = bot.get_cog("Punishments")
        self.lock = self.punishments.lock

    def cog_unload(self):
        """예약을 삭제하지 않고 집행 작업만 종료한다."""
        self.worker.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        """재접속 시 예약 집행 작업을 하나만 실행한다."""
        if not self.worker.is_running():
            self.worker.start()

    async def schedule(self, interaction, target_id, reason, request_id):
        """확정된 대상의 원래 역할을 기록하고 다음 22시 예약을 생성한다."""
        self.punishments.require_guild(interaction)
        reason = clean_reason(reason, allow_empty=True)
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            actor_level = require_authority(db.cursor(), interaction, self.bot.target_guild.id, "ban")
            target = await interaction.guild.fetch_member(target_id)
            target_level = protect_target(db.cursor(), interaction.user, target, "ban")
            self.bot.get_cog("Prison").configured_role(interaction.guild)
            existing = db.execute("SELECT action_id FROM scheduled_executions WHERE user_id=? AND status IN ('preparing','scheduled')", (target_id,)).fetchone()
            if existing:
                await interaction.followup.send(f"이미 예약된 제재 #{existing['action_id']}가 있습니다.", ephemeral=True)
                return
            try:
                await interaction.guild.fetch_ban(discord.Object(id=target_id))
            except discord.NotFound:
                pass
            else:
                raise ValueError("이미 차단된 대상입니다.")
            stamp = int(time.time())
            due = next_execution_time(stamp)
            reservation = {"user_id": target_id, "due_at": due,
                           "original_roles": json.dumps([role.id for role in target.roles if not role.is_default()])}
            action_id, claimed = claim_manual(db, request_id, interaction, target, "ban", reason, 0, actor_level, target_level, reservation=reservation)
            if not claimed:
                await interaction.followup.send(f"이미 접수한 제재 #{action_id}입니다.", ephemeral=True)
                return
            with transaction(db) as cursor:
                audit_change(cursor, interaction.user.id, "처형 예약", f"#{action_id} / 한국 시간 22시 / due={due}", target_id)
                log_result(cursor, "처형 예약", "scheduled", f"예약 집행 시각={due}; 역할 격리 준비", action_id, interaction.user.id)
            try:
                await self.isolate(interaction.guild, action_id)
            except Exception as error:
                self.save_error(action_id, error)
                interaction.extras["audit_result"] = "partial"
                await interaction.followup.send(f"제재 #{action_id}를 예약했으나 역할 변경이 완료되지 않았습니다. 자동 재시도합니다.\n집행 예정: <t:{due}:F>", ephemeral=True)
            else:
                await interaction.followup.send(f"제재 #{action_id} 확정. 제거 가능한 역할을 제거하고 감옥 역할을 부여했습니다.\n서버 차단 예정: <t:{due}:F> · 한국 시간 22시", ephemeral=True)
        await self.punishments.flush_logs()

    async def isolate(self, guild, action_id):
        """관리 역할·상위 역할을 보존하고 제거 가능한 역할 대신 감옥 역할만 부여한다."""
        row = select_one(db.cursor(), "scheduled_executions", {"action_id": action_id})
        member = await guild.fetch_member(row["user_id"])
        if member.id == guild.owner_id or member.bot:
            raise ValueError("서버 소유자 또는 봇으로 변경된 대상은 자동 제재하지 않습니다.")
        prison = self.bot.get_cog("Prison").configured_role(guild)
        retained = [role for role in member.roles if not role.is_default() and (role.managed or role >= guild.me.top_role)]
        if prison not in retained:
            retained.append(prison)
        if {role.id for role in retained} != {role.id for role in member.roles if not role.is_default()}:
            await member.edit(roles=retained, reason=f"Nexus 예약 제재 #{action_id} 역할 격리")
        with transaction(db) as cursor:
            update_data(cursor, "scheduled_executions", {"status": "scheduled", "next_run": min(row["due_at"], int(time.time()) + 60), "error": None}, {"action_id": action_id})

    def save_error(self, action_id, error):
        """실패한 예약을 보존하여 재시도하고 같은 오류 로그의 반복을 제한한다."""
        text = str(error)[:400] if isinstance(error, ValueError) else type(error).__name__
        with transaction(db) as cursor:
            row = select_one(cursor, "scheduled_executions", {"action_id": action_id})
            update_data(cursor, "scheduled_executions", {"next_run": int(time.time()) + 60, "error": text}, {"action_id": action_id})
            if row and row["error"] != text:
                log_result(cursor, "예약 제재 실패", "failed", text, action_id, self.bot.user.id)

    async def execute(self, guild, row):
        """기한이 지난 예약의 실제 차단 상태를 확인한 뒤 한 번만 완료로 기록한다."""
        action = select_one(db.cursor(), "moderation_actions", {"id": row["action_id"]})
        if action["is_revoked"] or action["is_false_positive"]:
            with transaction(db) as cursor:
                update_data(cursor, "scheduled_executions", {"status": "cancelled"}, {"action_id": row["action_id"]})
            return
        if row["user_id"] == guild.owner_id or row["user_id"] == self.bot.user.id:
            raise ValueError("현재 서버 소유자 또는 봇은 차단하지 않습니다.")
        if not guild.me.guild_permissions.ban_members:
            raise ValueError("봇의 멤버 차단 권한이 없습니다.")
        try:
            await guild.fetch_ban(discord.Object(id=row["user_id"]))
        except discord.NotFound:
            await guild.ban(discord.Object(id=row["user_id"]), reason=f"[Nexus#{row['action_id']}] 예약 제재: {action['reason']}"[:500], delete_message_seconds=0)
        with transaction(db) as cursor:
            update_data(cursor, "scheduled_executions", {"status": "executed", "completed_at": int(time.time()), "error": None}, {"action_id": row["action_id"]})
            cursor.execute("UPDATE economy_account_periods SET ends_at=? WHERE user_id=? AND ends_at IS NULL", (int(time.time()), row["user_id"]))
            cursor.execute("UPDATE citizens SET is_active=0 WHERE user_id=?", (row["user_id"],))
        if action["sanction_status"] != "success":
            finish_action(db, action["id"], {"status": "success", "sanction_status": "success", "notice_status": "not_requested",
                          "delete_status": "not_requested", "finished_at": int(time.time())}, self.bot.user.id)

    @tasks.loop(seconds=15)
    async def worker(self):
        """역할 격리와 22시 집행을 복구하며 오프라인 중 지난 예약은 즉시 처리한다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        rows = db.execute("SELECT * FROM scheduled_executions WHERE status IN ('preparing','scheduled') AND next_run<=? ORDER BY due_at,action_id", (int(time.time()),)).fetchall()
        for row in rows:
            try:
                async with self.lock:
                    if row["due_at"] <= int(time.time()):
                        await self.execute(guild, row)
                    else:
                        await self.isolate(guild, row["action_id"])
            except Exception as error:
                self.save_error(row["action_id"], error)
        # BAN 요청 후 재시작한 경우에도 완료 제재와 뉴스 대기열을 복구합니다.
        for row in db.execute("SELECT e.* FROM scheduled_executions e JOIN moderation_actions a ON a.id=e.action_id WHERE e.status='executed' AND a.sanction_status!='success' AND e.next_run<=?", (int(time.time()),)).fetchall():
            try:
                async with self.lock:
                    await self.execute(guild, row)
            except Exception as error:
                self.save_error(row["action_id"], error)
        await self.punishments.flush_logs()


async def setup(bot):
    """기존 처벌 처리기에 예약 BAN 작업을 연결한다."""
    await bot.add_cog(Executions(bot))
