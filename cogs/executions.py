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
        if not row or row['status'] not in ('preparing','scheduled'):return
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

    async def cancel_selected(self,interaction,ident):
        """선택한 예약만 취소하고 재시작 후에도 격리 역할 복구를 이어간다."""
        from util.sanction_cancel import require_cancel
        if not interaction.response.is_done():await interaction.response.defer(ephemeral=True)
        async with self.lock:
            action=select_one(db.cursor(),'moderation_actions',{'id':ident})
            require_cancel(db.cursor(),interaction,self.bot.target_guild.id,action)
            stamp=int(time.time())
            with transaction(db) as cursor:
                update_data(cursor,'moderation_actions',dict(is_revoked=1,revoked_by=interaction.user.id,revoked_at=stamp,revoke_reason='/제재 감형 · 예약 취소'),{'id':ident})
                update_data(cursor,'scheduled_executions',{'status':'restoring','next_run':0},{'action_id':ident})
                log_result(cursor,'처벌 취소','success','예약 처형 취소 · 격리 역할 복구 대기',ident,interaction.user.id)
                audit_change(cursor,interaction.user.id,'예약 처형 취소',f'#{ident}',action['user_id'])
            try:await self.restore_cancelled(interaction.guild,ident)
            except Exception as error:
                self.save_error(ident,error)
                text='역할 복구는 자동 재시도합니다.'
            else:text='격리 이전 역할을 복구했습니다.'
        await interaction.followup.send(f'처벌 #{ident} 예약을 취소했습니다. {text}',ephemeral=True)

    async def restore_cancelled(self,guild,ident):
        """예약 당시 역할을 복원하되 다른 감옥 제재나 이후 지역 역할을 보호한다."""
        row=select_one(db.cursor(),'scheduled_executions',{'action_id':ident})
        if not row or row['status']!='restoring':return
        if db.execute("SELECT 1 FROM scheduled_executions WHERE user_id=? AND action_id<>? AND status IN ('preparing','scheduled')",(row['user_id'],ident)).fetchone():
            raise ValueError('다른 예약 제재가 진행 중이므로 역할 복구를 보류합니다.')
        jail=db.execute('SELECT 1 FROM prison_sentences WHERE user_id=? AND active=1 AND (ends_at IS NULL OR ends_at>?)',(row['user_id'],int(time.time()))).fetchone()
        if jail:raise ValueError('다른 감옥 제재가 끝난 후 역할을 복구합니다.')
        try:member=await guild.fetch_member(row['user_id'])
        except discord.NotFound:raise ValueError('재입장 후 역할 복구를 재시도합니다.') from None
        if not guild.me or not guild.me.guild_permissions.manage_roles:raise ValueError('역할 관리 권한이 필요합니다.')
        region_ids={r[0] for r in db.execute('SELECT role_id FROM departments WHERE role_id IS NOT NULL')}
        current_regions={r.id for r in member.roles if r.id in region_ids}
        wanted=[]
        for role_id in json.loads(row['original_roles']):
            role=guild.get_role(role_id)
            if role is None or role.is_default() or role.managed or role in member.roles:continue
            if role_id in region_ids and current_regions and role_id not in current_regions:continue
            if role>=guild.me.top_role:raise ValueError('복구할 역할보다 봇 역할을 높여주세요.')
            wanted.append(role)
        if wanted:await member.add_roles(*wanted,reason=f'Nexus 예약 제재 #{ident} 취소 역할 복구')
        prison=self.bot.get_cog('Prison').configured_role(guild)
        if prison in member.roles and prison.id not in json.loads(row['original_roles']):
            await member.remove_roles(prison,reason=f'Nexus 예약 제재 #{ident} 취소')
        with transaction(db) as cursor:update_data(cursor,'scheduled_executions',{'status':'cancelled','error':None},{'action_id':ident})

    async def execute(self, guild, row):
        """기한이 지난 예약의 실제 차단 상태를 확인한 뒤 한 번만 완료로 기록한다."""
        action = select_one(db.cursor(), "moderation_actions", {"id": row["action_id"]})
        if action["is_revoked"] or action["is_false_positive"]:
            with transaction(db) as cursor:
                cursor.execute("UPDATE scheduled_executions SET status='cancelled' WHERE action_id=? AND status IN ('preparing','scheduled')",(row['action_id'],))
            return
        from util.legal_policy import enabled
        legal = db.execute('SELECT finalized_at,appealed_at,review_outcome FROM legal_assessments WHERE action_id=?',(row['action_id'],)).fetchone() if enabled(db.cursor()) else None
        if legal and (not legal['finalized_at'] or (legal['appealed_at'] and legal['review_outcome']!='uphold')):
            with db:
                db.execute('UPDATE scheduled_executions SET next_run=? WHERE action_id=?',(int(time.time())+60,row['action_id']))
            return
        if legal:
            due = next_execution_time(legal['finalized_at'])
            if int(time.time()) < due:
                with db:
                    db.execute('UPDATE scheduled_executions SET due_at=?,next_run=? WHERE action_id=?',(due,min(due,int(time.time())+60),row['action_id']))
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
        for restoring in db.execute("SELECT action_id FROM scheduled_executions WHERE status='restoring' AND next_run<=?",(int(time.time()),)).fetchall():
            try:
                async with self.lock:await self.restore_cancelled(guild,restoring['action_id'])
            except Exception as error:self.save_error(restoring['action_id'],error)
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
