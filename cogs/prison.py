"""타임아웃 없이 감옥 역할과 형기를 유지하며 버튼으로 형기를 단축한다."""

import logging
import json
import time
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks

from util.db_setup import db
from util.db_utils import add_column, insert_data, select_one, update_data
from util.moderation import audit_change, finish_action, log_result, transaction
from util.punishment import claim_manual, clean_reason, protect_target, require_authority
from util.sentence_time import parse_sentence_time
from util.civic_runtime import execution_pending, ensure_panel
from util.prison import shorten_sentence

LOGGER = logging.getLogger(__name__)


class PrisonView(discord.ui.View):
    """재시작 이후에도 본인의 형기를 줄일 수 있는 공용 감옥 버튼이다."""

    def __init__(self, cog):
        """고정 버튼 ID에 감옥 처리기를 연결한다."""
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="형기 5초 줄이기", style=discord.ButtonStyle.primary, custom_id="nexus:prison:shorten:5")
    async def shorten(self, interaction, button):
        """누른 사용자 자신의 형기만 줄이고 결과를 비공개로 안내한다."""
        await self.cog.shorten(interaction)


class Prison(commands.Cog):
    """감옥 역할과 실제 형기를 영구 보관하고 석방과 버튼 감형을 처리한다."""

    def __init__(self, bot):
        """기존 제재 처리기와 같은 잠금으로 집행·갱신·감형을 직렬화한다."""
        self.bot = bot
        self.punishments = bot.get_cog("Punishments")
        self.lock = self.punishments.lock
        self.view = None
        self.panel_ready = False

    async def cog_load(self):
        """기존 처벌을 보존하면서 형기·역할 소유권·감형 요청 테이블을 추가한다."""
        with transaction(db) as cursor:
            cursor.execute("CREATE TABLE IF NOT EXISTS prison_sentences (action_id INTEGER PRIMARY KEY REFERENCES moderation_actions(id),user_id INTEGER NOT NULL,started_at INTEGER NOT NULL,ends_at INTEGER,active INTEGER NOT NULL DEFAULT 1)")
            cursor.execute("CREATE TABLE IF NOT EXISTS prison_states (user_id INTEGER PRIMARY KEY,role_id INTEGER NOT NULL,role_owned INTEGER NOT NULL DEFAULT 0,owned_until INTEGER,previous_until INTEGER,next_run INTEGER NOT NULL DEFAULT 0,error TEXT)")
            for name, definition in (("citizen_role_id", "INTEGER"), ("citizen_restore", "INTEGER NOT NULL DEFAULT 0"),
                                     ("citizen_snapshot_at", "INTEGER"), ("region_role_ids", "TEXT")):
                add_column(cursor, "prison_states", name, definition)
            cursor.execute("CREATE TABLE IF NOT EXISTS sanction_reductions (request_id INTEGER PRIMARY KEY,actor_id INTEGER NOT NULL,user_id INTEGER NOT NULL,kind TEXT NOT NULL,count_text TEXT,result TEXT NOT NULL,created_at INTEGER NOT NULL)")
            cursor.execute("CREATE INDEX IF NOT EXISTS prison_due ON prison_states(next_run)")
            cursor.execute("UPDATE prison_states SET next_run=0")
            cursor.execute('CREATE TABLE IF NOT EXISTS prison_button_requests(request_id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL,result TEXT NOT NULL,created_at INTEGER NOT NULL)')
        self.view = PrisonView(self)
        if hasattr(self.bot, 'add_view'):
            self.bot.add_view(self.view)

    def cog_unload(self):
        """확인되지 않은 형기를 삭제하지 않고 갱신 작업만 종료한다."""
        self.worker.cancel()
        if self.view:
            self.view.stop()

    @commands.Cog.listener()
    async def on_ready(self):
        """재접속 시 하나의 갱신 작업만 시작한다."""
        if not self.worker.is_running():
            self.worker.start()

    def configured_role(self, guild):
        """공개 설정으로 연결한 실제 감옥 역할과 봇의 역할 관리 권한을 확인한다."""
        role = guild.get_role(self.bot.prison_role_id) if self.bot.prison_role_id else None
        if role is None or role.is_default() or role.managed:
            raise ValueError("PRISON_ROLE_ID에 이 서버의 감옥 역할 ID를 설정한 뒤 재시작하세요.")
        if role.permissions.administrator or role.permissions.moderate_members or role.permissions.manage_roles:
            raise ValueError("감옥 역할에 관리자·멤버 타임아웃·역할 관리 권한이 있으면 사용할 수 없습니다.")
        if not guild.me.guild_permissions.manage_roles or role >= guild.me.top_role:
            raise ValueError("봇의 역할 관리 권한과 감옥 역할의 순서를 확인하세요.")
        return role

    async def sync_citizen_role(self, member, state, imprisoned):
        """수감 전 시민 역할을 먼저 기록하고 형기가 모두 끝나면 원래 보유자에게만 복구한다."""
        if imprisoned and state["citizen_snapshot_at"] is None:
            role_id = getattr(self.bot, "citizen_role_id", None)
            if role_id is None:
                return
            if role_id == state["role_id"]:
                raise ValueError("config.json의 CITIZEN_ROLE_ID와 PRISON_ROLE_ID는 달라야 합니다.")
            role = member.guild.get_role(role_id)
            had_role = role is not None and role in member.roles
            with transaction(db) as cursor:
                update_data(cursor, "prison_states", {"citizen_role_id":role_id,
                    "citizen_restore":int(had_role), "citizen_snapshot_at":int(time.time())}, {"user_id":member.id})
            state.update(citizen_role_id=role_id, citizen_restore=int(had_role), citizen_snapshot_at=int(time.time()))
        role_id = state["citizen_role_id"]
        if role_id is None:
            return
        if role_id == state["role_id"]:
            raise ValueError("기록된 시민 역할과 감옥 역할이 같아 자동 변경할 수 없습니다.")
        role = member.guild.get_role(role_id)
        needs_change = (imprisoned and role is not None and role in member.roles) or (not imprisoned and state["citizen_restore"] and (role is None or role not in member.roles))
        if needs_change:
            me = member.guild.me
            if role is None or role.is_default() or role.managed or not me.guild_permissions.manage_roles or role >= me.top_role:
                raise ValueError("시민 역할을 변경할 수 없습니다. 저장된 역할 ID·봇 역할 관리 권한·역할 순서를 확인하세요.")
            if imprisoned:
                await member.remove_roles(role, reason="Nexus 수감 중 시민 역할 임시 보관")
            else:
                await member.add_roles(role, reason="Nexus 석방 후 기존 시민 역할 복구")
        if not imprisoned:
            with transaction(db) as cursor:
                update_data(cursor, "prison_states", {"citizen_role_id":None, "citizen_restore":0,
                    "citizen_snapshot_at":None}, {"user_id":member.id})
            state.update(citizen_role_id=None, citizen_restore=0, citizen_snapshot_at=None)

    async def sync_region_roles(self, member, state, imprisoned):
        """입소 전 지역 역할을 DB에 보관하고 모든 형기가 끝나면 원래 역할만 복구한다."""
        configured = {row[0] for row in db.execute('SELECT role_id FROM departments WHERE role_id IS NOT NULL')}
        protected = {state['role_id'], getattr(self.bot, 'citizen_role_id', None)}
        if configured & protected:
            raise ValueError('지역 역할은 감옥·시민 역할과 별도로 설정해야 합니다.')
        snapshot = state['region_role_ids']
        if imprisoned and snapshot is None:
            original = sorted(role.id for role in member.roles if role.id in configured)
            snapshot = json.dumps(original)
            with transaction(db) as cursor:
                update_data(cursor, 'prison_states', {'region_role_ids': snapshot}, {'user_id': member.id})
            state['region_role_ids'] = snapshot
        if snapshot is None:
            return
        original = set(json.loads(snapshot))
        if original & protected:
            raise ValueError('보관된 지역 역할이 감옥·시민 역할과 겹쳐 자동 처리를 중단했습니다.')
        if imprisoned:
            roles = [role for role in member.roles if role.id in configured | original]
        else:
            roles = [member.guild.get_role(role_id) for role_id in original
                     if role_id not in {role.id for role in member.roles}]
        me = member.guild.me
        if roles:
            if not me.guild_permissions.manage_roles or any(role is None or role.is_default() or role.managed or role >= me.top_role for role in roles):
                raise ValueError('지역 역할을 변경할 수 없습니다. 저장된 역할 ID·봇 역할 관리 권한·역할 순서를 확인하세요.')
            if imprisoned:
                await member.remove_roles(*roles, reason='Nexus 수감 중 기존 지역 역할 임시 보관', atomic=True)
            else:
                await member.add_roles(*roles, reason='Nexus 석방 후 기존 지역 역할 복구', atomic=True)
        if not imprisoned:
            with transaction(db) as cursor:
                update_data(cursor, 'prison_states', {'region_role_ids': None}, {'user_id': member.id})
            state['region_role_ids'] = None

    async def imprison(self, interaction, user, time_text, reason):
        """전체 형기를 저장하고 타임아웃 없이 감옥 역할을 부여한다."""
        self.punishments.require_guild(interaction)
        duration = parse_sentence_time(time_text)
        seconds = duration.total_seconds()
        reason = clean_reason(reason, allow_empty=True)
        if seconds == -1 and interaction.user.id != interaction.guild.owner_id:
            raise ValueError("무기징역은 기간 상한이 없는 서버 소유자만 집행할 수 있습니다.")
        actor_level = require_authority(db.cursor(), interaction, self.bot.target_guild.id, "timeout", max(1, seconds))
        target_level = protect_target(db.cursor(), interaction.user, user, "warn")
        if user.guild_permissions.administrator or interaction.guild.me.top_role <= user.top_role:
            raise ValueError('관리자 또는 봇보다 상위 역할을 가진 대상은 수감할 수 없습니다.')
        role = self.configured_role(interaction.guild)
        stamp = int(time.time())
        if seconds > 2**63 - 1 - stamp:
            raise ValueError("DB에 저장할 수 있는 형기 범위를 초과했습니다.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            state = select_one(db.cursor(), "prison_states", {"user_id": user.id})
            if state and state["role_id"] != role.id:
                raise ValueError("기존 감옥 역할과 설정이 다릅니다. 기존 역할의 수동 정리가 필요합니다.")
            action_id, claimed = claim_manual(db, interaction.id, interaction, user, "timeout", reason, seconds, actor_level, target_level)
            if not claimed:
                await interaction.followup.send(f"이미 접수한 감옥 제재 #{action_id}입니다.", ephemeral=True)
                return
            with transaction(db) as cursor:
                insert_data(cursor, "prison_sentences", {"action_id": action_id, "user_id": user.id,
                            "started_at": stamp, "ends_at": None if seconds == -1 else stamp + seconds})
                state = select_one(cursor, "prison_states", {"user_id": user.id})
                if not state:
                    insert_data(cursor, "prison_states", {"user_id": user.id, "role_id": role.id,
                                "previous_until": int(user.timed_out_until.timestamp()) if user.timed_out_until else None})
            try:
                await self.apply_user(interaction.guild, user.id)
            except Exception as error:
                self.remember_error(user.id, error)
                await interaction.followup.send(f"감옥 제재 #{action_id}를 기록했으나 집행이 완료되지 않았습니다. 기록을 유지하며 자동 재시도합니다.", ephemeral=True)
                interaction.extras["audit_result"] = "partial"
            else:
                await interaction.followup.send(f"감옥 제재 #{action_id} 집행 · {'무기징역' if seconds == -1 else duration.normalized()}\n감옥 역할을 적용했습니다.", ephemeral=True)
        await self.punishments.flush_logs()

    def remember_error(self, user_id, error):
        """재시도 시각과 오류 종류를 저장하며 같은 오류의 반복 로그를 줄인다."""
        text = str(error) if isinstance(error, ValueError) else type(error).__name__
        with transaction(db) as cursor:
            state = select_one(cursor, "prison_states", {"user_id": user_id})
            if state:
                update_data(cursor, "prison_states", {"next_run": int(time.time()) + 60, "error": text[:500]}, {"user_id": user_id})
                if state["error"] != text[:500]:
                    for row in cursor.execute("SELECT action_id FROM prison_sentences WHERE user_id=? AND active=1", (user_id,)).fetchall():
                        log_result(cursor, "감옥 갱신 실패", "failed", text, row["action_id"], self.bot.user.id)

    async def apply_user(self, guild, user_id):
        """감옥 역할을 정산하고 식별 가능한 기존 감옥 타임아웃만 제거한다."""
        now = int(time.time())
        state = select_one(db.cursor(), "prison_states", {"user_id": user_id})
        if not state:
            return
        if execution_pending(db.cursor(), user_id):
            with transaction(db) as cursor:
                update_data(cursor, "prison_states", {"next_run": now + 60}, {"user_id": user_id})
            return
        member = await guild.fetch_member(user_id)
        role = guild.get_role(state["role_id"])
        if role is None:
            raise ValueError("기록된 감옥 역할이 삭제되어 자동 처리를 중단했습니다.")
        with transaction(db) as cursor:
            cursor.execute("UPDATE prison_sentences SET active=0 WHERE user_id=? AND active=1 AND ends_at IS NOT NULL AND ends_at<=?", (user_id, now))
            cursor.execute("UPDATE prison_sentences SET active=0 WHERE action_id IN (SELECT id FROM moderation_actions WHERE is_revoked=1 OR is_false_positive=1)")
        sentences = db.execute("SELECT * FROM prison_sentences WHERE user_id=? AND active=1 ORDER BY started_at,action_id", (user_id,)).fetchall()
        current = int(member.timed_out_until.timestamp()) if member.timed_out_until else 0
        others = db.execute(
            "SELECT MAX(timeout_applied_until) FROM moderation_actions WHERE user_id=? AND punishment_type='timeout' "
            "AND sanction_status='success' AND is_revoked=0 AND is_false_positive=0 "
            "AND id NOT IN (SELECT action_id FROM prison_sentences)", (user_id,),
        ).fetchone()[0] or 0
        desired = max(others, state["previous_until"] or 0)
        if sentences:
            if member.id == guild.owner_id or member.guild_permissions.administrator or guild.me.top_role <= member.top_role:
                raise ValueError("대상 권한·봇 역할 순서를 확인하세요.")
            await self.sync_region_roles(member, state, imprisoned=True)
            await self.sync_citizen_role(member, state, imprisoned=True)
            if role not in member.roles:
                with transaction(db) as cursor:
                    update_data(cursor, "prison_states", {"role_owned": 1}, {"user_id": user_id})
                await member.add_roles(role, reason="Nexus 감옥 형기 유지")
                state["role_owned"] = 1
        owned = state["owned_until"] is not None and abs(current - state["owned_until"]) <= 1
        if current > now and not owned:
            desired = max(desired, current)
        desired = desired if desired > now else 0
        if owned and current > max(now, desired):
            await member.timeout(datetime.fromtimestamp(desired, timezone.utc) if desired else None, reason="Nexus 감옥 형기 정산")
            current = desired
            with transaction(db) as cursor:
                update_data(cursor, "prison_states", {"owned_until": None}, {"user_id": user_id})
        with transaction(db) as cursor:
            cursor.execute('UPDATE moderation_actions SET timeout_applied_until=NULL WHERE id IN (SELECT action_id FROM prison_sentences WHERE user_id=?)', (user_id,))
        if not sentences and state["role_owned"] and role in member.roles:
            await member.remove_roles(role, reason="Nexus 감옥 형기 종료")
            with transaction(db) as cursor:
                row = cursor.execute("SELECT action_id FROM prison_sentences WHERE user_id=? ORDER BY started_at DESC,action_id DESC LIMIT 1", (user_id,)).fetchone()
                if row:
                    log_result(cursor, "감옥 형기 종료", "success", "남은 감옥 형기가 없어 봇이 부여한 역할을 제거함", row["action_id"], self.bot.user.id)
        if not sentences:
            await self.sync_region_roles(member, state, imprisoned=False)
            await self.sync_citizen_role(member, state, imprisoned=False)
        for sentence in sentences:
            action = select_one(db.cursor(), "moderation_actions", {"id": sentence["action_id"]})
            if action["sanction_status"] != "success":
                finish_action(db, action["id"], {"status": "success", "sanction_status": "success", "notice_status": "not_requested",
                              "delete_status": "not_requested", "timeout_applied_until": None, "finished_at": now}, self.bot.user.id)
                action = select_one(db.cursor(), "moderation_actions", {"id": action["id"]})
            if action["punishment_id"]:
                with transaction(db) as cursor:
                    update_data(cursor, "punishments", {"expires_at": sentence["ends_at"]}, {"id": action["punishment_id"]})
        with transaction(db) as cursor:
            update_data(cursor, "prison_states", {"next_run": now + 60 if sentences else 2**63 - 1, "error": None,
                        "role_owned": state["role_owned"] if sentences else 0}, {"user_id": user_id})

    async def reduce(self, interaction, user, kind, count):
        """오래된 제재부터 경고 횟수나 남은 형기를 차감하고 생략하면 해당 종류 전체를 해제한다."""
        self.punishments.require_guild(interaction)
        require_authority(db.cursor(), interaction, self.bot.target_guild.id, "revoke")
        protect_target(db.cursor(), interaction.user, user, "revoke")
        if kind == "fine":
            await self.bot.get_cog("Fines").reduce(interaction, user, count)
            return
        raw = count.strip() if count is not None else None
        amount = None
        if raw is not None:
            if kind == "warn":
                if not raw.isascii() or not raw.isdecimal() or int(raw) < 1:
                    raise ValueError("경고 Count는 취소할 경고 횟수를 양의 정수로 입력하세요.")
                amount = int(raw)
            else:
                amount = parse_sentence_time(raw).total_seconds()
                if amount <= 0:
                    raise ValueError("감옥 Count에는 차감할 양의 시간을 입력하세요. 전체 해제는 Count를 생략하세요.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            receipt = select_one(db.cursor(), "sanction_reductions", {"request_id": interaction.id})
            if receipt:
                await interaction.followup.send(receipt["result"], ephemeral=True)
                return
            now = int(time.time())
            if kind == "warn":
                rows = db.execute("SELECT * FROM moderation_actions WHERE user_id=? AND punishment_type='warn' "
                                  "AND sanction_status='success' AND is_revoked=0 AND is_false_positive=0 ORDER BY created_at,id", (user.id,)).fetchall()
                selected = [dict(row) for row in (rows[:amount] if amount is not None else rows)]
            else:
                rows = db.execute(
                    "SELECT a.*,p.ends_at AS sentence_end,p.active AS sentence_active FROM moderation_actions a "
                    "LEFT JOIN prison_sentences p ON p.action_id=a.id WHERE a.user_id=? AND a.punishment_type='timeout' "
                    "AND a.sanction_status='success' AND a.is_revoked=0 AND a.is_false_positive=0 "
                    "AND ((p.active=1 AND (p.ends_at IS NULL OR p.ends_at>?)) "
                    "OR (p.action_id IS NULL AND a.timeout_applied_until>?)) ORDER BY a.created_at,a.id", (user.id, now, now),
                ).fetchall()
                selected = []
                budget = amount
                for row in rows:
                    if budget is not None and budget <= 0:
                        break
                    row = dict(row)
                    end = row["sentence_end"] if row["sentence_active"] is not None else row["timeout_applied_until"]
                    if end is None and budget is not None:
                        raise ValueError("무기징역에서 유한 시간을 빼도 무기징역입니다. 전체 해제는 Count를 생략하세요.")
                    reduction = None if budget is None else min(budget, end - now)
                    row["new_end"] = now if budget is None else end - reduction
                    if budget is not None:
                        budget -= reduction
                    selected.append(row)
            if not selected:
                raise ValueError("감형할 해당 종류의 유효 제재가 없습니다.")
            for action in selected:
                self.punishments.require_change(interaction, action)
            role = self.configured_role(interaction.guild) if kind == "timeout" else None
            state = select_one(db.cursor(), "prison_states", {"user_id": user.id}) if role else None
            if state and state["role_id"] != role.id:
                raise ValueError("기존 감옥 역할과 설정이 다릅니다. 역할 기록의 수동 정리가 필요합니다.")
            result = f"{'경고' if kind == 'warn' else '감옥'} 제재 {len(selected)}건의 {'전체 해제' if raw is None else '감형'}를 기록했습니다."
            with transaction(db) as cursor:
                if role and not state:
                    current = int(user.timed_out_until.timestamp()) if user.timed_out_until else 0
                    tracked = cursor.execute("SELECT 1 FROM moderation_actions WHERE user_id=? AND ABS(timeout_applied_until-?)<=1", (user.id, current)).fetchone()
                    insert_data(cursor, "prison_states", {"user_id": user.id, "role_id": role.id,
                                "owned_until": current if tracked else None, "previous_until": current if not tracked else None})
                for action in selected:
                    revoked = kind == "warn" or action["new_end"] <= now
                    changes = {"is_revoked": 1, "revoked_by": interaction.user.id, "revoked_at": now,
                               "revoke_reason": f"/제재 감형 · {raw if raw is not None else '전체 해제'}"} if revoked else {}
                    if kind == "timeout":
                        cursor.execute("INSERT OR IGNORE INTO prison_sentences(action_id,user_id,started_at,ends_at) VALUES (?,?,?,?)",
                                       (action["id"], user.id, action["created_at"], action["timeout_applied_until"]))
                        update_data(cursor, "prison_sentences", {"ends_at": action["new_end"], "active": int(not revoked)}, {"action_id": action["id"]})
                        changes["timeout_seconds"] = max(0, action["new_end"] - now)
                        changes["timeout_applied_until"] = None
                    update_data(cursor, "moderation_actions", changes, {"id": action["id"]})
                    if action["punishment_id"]:
                        fields = {key: value for key, value in changes.items() if key in ("is_revoked", "revoked_by", "revoked_at", "revoke_reason")}
                        if kind == "timeout":
                            fields.update({"duration": changes["timeout_seconds"], "expires_at": action["new_end"]})
                        update_data(cursor, "punishments", fields, {"id": action["punishment_id"]})
                    detail = f"/제재 감형 · Count={raw if raw is not None else '생략(전체 해제)'} · 기존 형기={action['timeout_seconds']}초"
                    log_result(cursor, "처벌 감형", "success", detail, action["id"], interaction.user.id)
                    audit_change(cursor, interaction.user.id, "처벌 감형", f"#{action['id']} / {detail}", user.id)
                if role:
                    update_data(cursor, "prison_states", {"next_run": 0}, {"user_id": user.id})
                insert_data(cursor, "sanction_reductions", {"request_id": interaction.id, "actor_id": interaction.user.id,
                            "user_id": user.id, "kind": kind, "count_text": raw, "result": result, "created_at": now})
            if role:
                try:
                    await self.apply_user(interaction.guild, user.id)
                except Exception as error:
                    self.remember_error(user.id, error)
                    result += " 감옥 역할 반영은 실패하여 자동 재시도합니다."
                    interaction.extras["audit_result"] = "partial"
            await interaction.followup.send(result, ephemeral=True)
        await self.punishments.flush_logs()

    def panel_embed(self):
        """감옥의 역할 방식과 본인 형기 단축 버튼 사용법을 표시한다."""
        embed = discord.Embed(title='🔒 Nexus 감옥', description='수감 중에는 시민 역할이 보관되며, 형기가 끝나면 복구됩니다.\n\n아래 버튼을 누르면 **본인의 남은 형기가 5초** 줄어듭니다.\n남은 시간이 5초 이하면 석방됩니다.\n무기징역은 이 버튼으로 줄일 수 없습니다.', color=0xFF2200)
        embed.set_footer(text='Nexus | 사법 관리 시스템')
        return embed

    async def ensure_panel(self, guild):
        """설정된 감옥 채널에 안내 메시지를 중복 없이 복구한다."""
        raw = getattr(self.bot, 'public_config', {}).get('PRISON_CHANNEL_ID')
        if not raw:
            return
        channel = guild.get_channel(int(raw)) or await self.bot.fetch_channel(int(raw))
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != self.bot.target_guild.id:
            raise ValueError('PRISON_CHANNEL_ID에는 지정 서버의 감옥 텍스트 채널을 설정하세요.')
        await ensure_panel(self.bot, db, channel, 'prison.panel', self.panel_embed(), self.view)
        self.panel_ready = True

    async def shorten(self, interaction):
        """고유 요청별로 본인 형기를 차감하고 만기라면 즉시 역할을 정산한다."""
        channel_id = getattr(self.bot, 'public_config', {}).get('PRISON_CHANNEL_ID')
        if (interaction.guild_id != self.bot.target_guild.id or not channel_id or interaction.channel_id != int(channel_id)
                or not isinstance(interaction.user, discord.Member) or interaction.user.bot):
            await interaction.response.send_message('지정 서버의 감옥 채널에서 이용해주세요.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.lock:
                result = shorten_sentence(db, interaction.id, interaction.user.id, interaction.guild_id, int(time.time()))
                try:
                    await self.apply_user(interaction.guild, interaction.user.id)
                except Exception as error:
                    self.remember_error(interaction.user.id, error)
                    await interaction.followup.send('형기 단축은 기록했습니다. 감옥 역할 정산은 실패하여 자동 재시도합니다.', ephemeral=True)
                    return
            text = '형기가 끝나 석방되었습니다.' if result['ends_at'] <= int(time.time()) else f"석방 예정: <t:{result['ends_at']}:R>"
            embed = discord.Embed(title='⏳ 형기 단축', description=f"본인의 형기가 **{result['reduced']}초** 줄었습니다.\n{text}", color=0x2ECC71)
            await interaction.followup.send(embed=embed, ephemeral=True)
        except ValueError as error:
            await interaction.followup.send(str(error), ephemeral=True)
        except Exception:
            LOGGER.exception('감옥 버튼 처리 실패')
            await interaction.followup.send('감옥 처리 중 오류가 발생했습니다. 관리자에게 문의해주세요.', ephemeral=True)

    @tasks.loop(seconds=30)
    async def worker(self):
        """재시작 후 안내 패널과 형기를 복구하며 만기 감옥 역할을 제거한다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        if not self.panel_ready:
            try:
                await self.ensure_panel(guild)
            except Exception:
                LOGGER.exception('감옥 안내 패널 복구 실패')
        for state in db.execute("SELECT user_id FROM prison_states WHERE next_run<=? ORDER BY next_run", (int(time.time()),)).fetchall():
            try:
                async with self.lock:
                    await self.apply_user(guild, state["user_id"])
            except Exception as error:
                self.remember_error(state["user_id"], error)
        await self.punishments.flush_logs()


async def setup(bot):
    """기존 수동 제재 뒤에 영구 형기와 갱신 작업을 연결한다."""
    await bot.add_cog(Prison(bot))
