"""터미널 영구 메뉴와 확정·도착 처리를 제공한다."""

import asyncio
import json
import logging
import os
import time
from pathlib import Path

import discord
from discord.ext import commands, tasks

from util.db_setup import db
from util.db_utils import select_one, update_data
from util.civic_runtime import ensure_panel, execution_pending, require_service_member, has_active_prison_sentence
from util.economy import active_account, nex
from util.moderation import transaction
from util.sentence_time import parse_sentence_time
from util.transport import configure_transport, finish_trip, member_departure, start_trip, transport_quote
from util.local_news import configure_department_roles

ROOT = Path(__file__).resolve().parents[1]
LOGGER = logging.getLogger(__name__)
VEHICLE_DESCRIPTIONS = {
    "걷기": "도보 이동 · 느리지만 이용 요금이 없습니다.",
    "택시": "도로 이동 · 지형에 따라 이동 시간이 늘어납니다.",
    "기차": "철도 이동 · 거리당 요금이 낮고 지형의 영향을 받지 않습니다.",
    "비행기": "항공 이동 · 빠르게 이동하며 지형의 영향을 받지 않습니다.",
}


def duration_text(seconds):
    """노선의 정수 초를 사람이 읽을 수 있는 복합 단위로 표시한다."""
    return parse_sentence_time(f"{seconds}S").normalized()


def travel_progress_embed(quote, result, stamp, completed=False, role_pending=False):
    """저장된 출발·도착 시각으로 달리는 아이콘과 이동 진행률을 계산한다."""
    duration = quote["duration_seconds"]
    remaining = max(0, result["arrival_at"] - stamp)
    elapsed = min(duration, max(0, duration - remaining))
    percent = 100 if completed else elapsed * 100 // duration
    position = 28 if completed else elapsed * 28 // duration
    bar = "=" * position + "🏃‍➡️" + "=" * (28 - position)
    title = "✅ 도착 완료" if completed else ("🚉 도착 처리 중" if remaining == 0 else "🚉 이동 중")
    embed = discord.Embed(title=title, description=f"{bar}\n\n**{percent}%**",
                          color=0x2ECC71 if completed else 0x1ABC9C)
    embed.add_field(name="교통수단", value=quote["name"])
    embed.add_field(name="요금", value=nex(result["price"]))
    embed.add_field(name="남은 시간", value="도착 완료" if completed else f"<t:{result['arrival_at']}:R>")
    embed.add_field(name="도착 예정", value=f"<t:{result['arrival_at']}:T>", inline=False)
    if role_pending and not completed:
        embed.set_footer(text="역할 변경을 재시도 중입니다. 이동과 결제 내역은 저장되어 있습니다.")
    elif not completed:
        embed.set_footer(text="이동 중에는 돌아가거나 환불받을 수 없습니다.")
    return embed


class TerminalView(discord.ui.View):
    """해당 터미널을 도착지로 고정한 공개 교통수단 메뉴를 제공한다."""

    def __init__(self, cog, destination, page=0):
        """개인 출발지를 저장하지 않고 교통수단만 영구 메뉴에 등록한다."""
        super().__init__(timeout=None)
        self.cog, self.destination_id, self.page = cog, destination, page
        rows = cog.terminal_vehicles(destination)
        options = [discord.SelectOption(label=row["name"][:100], value=str(row["id"]),
                                        description=VEHICLE_DESCRIPTIONS.get(row["name"]))
                   for row in rows[page * 25:(page + 1) * 25]]
        self.vehicle.options = options or [discord.SelectOption(label="운행 노선 준비 중", value="0")]
        self.vehicle.disabled = not options
        self.vehicle.custom_id = f"nexus:terminal:{destination}:vehicle"
        self.previous.custom_id = f"nexus:terminal:{destination}:vehicles:previous"
        self.next.custom_id = f"nexus:terminal:{destination}:vehicles:next"
        self.previous.disabled = self.next.disabled = len(rows) <= 25

    @discord.ui.select(placeholder="이곳으로 이동할 교통수단을 선택하세요")
    async def vehicle(self, interaction: discord.Interaction, select: discord.ui.Select):
        """클릭한 시민의 지역 역할을 출발지로 삼아 이 터미널행 견적을 연다."""
        await self.cog.prepare_terminal_trip(interaction, self.destination_id, int(select.values[0]))

    async def change(self, interaction, direction):
        """공개 메시지의 교통수단 목록만 넘기고 개인 요금은 공개하지 않는다."""
        require_service_member(self.cog.bot, interaction, db)
        self.cog.require_terminal_channel(interaction, self.destination_id)
        current = self.page
        if interaction.message and interaction.message.embeds:
            try:
                current = int((interaction.message.embeds[0].footer.text or "").rsplit("|", 1)[-1].split("/")[0].strip()) - 1
            except ValueError:
                pass
        pages = max(1, (len(self.cog.terminal_vehicles(self.destination_id)) + 24) // 25)
        page = (current + direction) % pages
        await interaction.response.edit_message(embed=self.cog.terminal_embed(self.destination_id, page),
                                                view=TerminalView(self.cog, self.destination_id, page))

    @discord.ui.button(label="이전 교통수단", row=1)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        """이전 교통수단 목록을 표시한다."""
        await self.change(interaction, -1)

    @discord.ui.button(label="다음 교통수단", row=1)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        """다음 교통수단 목록을 표시한다."""
        await self.change(interaction, 1)

    async def on_error(self, interaction, error, item):
        """터미널 선택 오류를 해당 시민에게 비공개로 안내한다."""
        await self.cog.bot.get_cog("Punishments").cog_app_command_error(interaction, error)


class TravelConfirmation(discord.ui.View):
    """되돌리기·환불 불가 안내까지 거친 두 단계 이동 확인을 처리한다."""

    def __init__(self, cog, user_id, quote, request_key):
        """첫 이동 버튼만 만들고 최종 확인 전 결제를 막는다."""
        discord.ui.View.__init__(self, timeout=180)
        self.clear_items()
        self.cog, self.user_id, self.quote, self.request_key = cog, user_id, quote, request_key
        self.finished = False
        self.warning_shown = False
        self.set_buttons(final=False)

    def set_buttons(self, final):
        """단계마다 새 버튼 ID와 객체를 사용하여 첫 버튼 연타가 최종 동의로 처리되지 않게 한다."""
        self.clear_items()
        move = discord.ui.Button(label="확인" if final else "이동",
                                 style=discord.ButtonStyle.danger if final else discord.ButtonStyle.success,
                                 custom_id=f"{self.request_key}:{'confirm' if final else 'prepare'}")
        move.callback = self.confirm if final else self.show_warning
        self.add_item(move)

    async def interaction_check(self, interaction):
        """비공개 이동 견적을 연 시민 본인만 두 단계 확인을 조작하게 한다."""
        require_service_member(self.cog.bot, interaction, db)
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인이 연 이동 화면을 이용하세요.", ephemeral=True)
            return False
        return True

    async def on_error(self, interaction, error, item):
        """확인 단계의 실패를 비공개로 안내한다."""
        await self.cog.bot.get_cog("Punishments").cog_app_command_error(interaction, error)

    async def show_warning(self, interaction):
        """첫 이동 클릭은 출금 없이 환불 불가 안내와 빨간 확인 버튼으로만 전환한다."""
        await interaction.response.defer(ephemeral=True)
        async with self.cog.lock:
            if self.finished:
                await interaction.followup.send("이미 처리한 이동 요청입니다.", ephemeral=True)
                return
            if self.warning_shown:
                await interaction.followup.send("안내를 읽은 뒤 빨간 확인 버튼을 눌러 주세요.", ephemeral=True)
                return
            self.set_buttons(final=True)
            try:
                await interaction.edit_original_response(
                    content="이동 중간에 돌아갈수 없으며 환불이 불가능합니다. 그래도 이동하시겠습니까>",
                    embed=None, view=self,
                )
            except Exception:
                self.set_buttons(final=False)
                raise
            self.warning_shown = True

    async def confirm(self, interaction):
        """요금·잔액·현재 거주지·역할을 다시 확인하고 요청당 한 번만 이동을 시작한다."""
        await interaction.response.defer(ephemeral=True)
        if not self.warning_shown:
            await interaction.followup.send("먼저 이동 버튼을 눌러 안내를 확인하세요.", ephemeral=True)
            return
        economy = self.cog.bot.get_cog("Economy")
        async with economy.lock:
            await economy.catch_up()
            async with self.cog.lock:
                if self.finished:
                    await interaction.followup.send("이미 처리한 이동 요청입니다.", ephemeral=True)
                    return
                member = await interaction.guild.fetch_member(self.user_id)
                departure = self.cog.check_roles(member, self.quote)
                travel_role = self.cog.travel_role(interaction.guild)
                result, _ = start_trip(db, self.user_id, self.quote, self.request_key, int(time.time()),
                                       departure=departure, travel_role_id=travel_role.id)
                self.finished = True
                for item in self.children:
                    item.disabled = True
                role_pending = False
                try:
                    await self.cog.sync_trip(interaction.guild, dict(select_one(db.cursor(), "travel", {"user_id": self.user_id})))
                except Exception:
                    role_pending = True
                    LOGGER.exception("출발 역할 변경 보류: 저장된 이동에서 재시도합니다.")
        await self.cog.track_progress(interaction, self.quote, result, role_pending)
        self.stop()



class Transport(commands.Cog):
    """설정된 터미널과 진행 중인 이동을 DB에서 복구한다."""

    def __init__(self, bot):
        """공통 제재 잠금과 등록된 터미널 View를 보관한다."""
        self.bot, self.lock, self.views = bot, bot.get_cog("Punishments").lock, {}
        self.config_signature = None
        self.next_panels = 0
        self.progress_messages = {}

    async def cog_load(self):
        """기존 이동의 역할 복구를 예약하고 영구 터미널 메뉴를 연결한다."""
        with transaction(db) as cursor:
            cursor.execute("UPDATE travel SET next_run=MIN(next_run,?)", (int(time.time()),))
        for row in db.execute("SELECT id FROM departments").fetchall():
            view = TerminalView(self, row["id"])
            self.views[row["id"]] = view
            self.bot.add_view(view)

    def cog_unload(self):
        """작업과 View를 종료하며 이동 기록은 삭제하지 않는다."""
        self.worker.cancel()
        self.progress_messages.clear()
        for view in self.views.values():
            view.stop()

    def terminal_vehicles(self, destination):
        """해당 도착지로 운행하는 교통수단을 공개 목록에 한 번씩 표시한다."""
        return db.execute("SELECT DISTINCT t.id,t.name FROM transport_types t JOIN transport_services s ON s.transport_id=t.id WHERE s.destination=? AND s.is_active=1 AND t.is_active=1 ORDER BY t.id", (destination,)).fetchall()

    async def track_progress(self, interaction, quote, result, role_pending=False):
        """마지막 확인의 비공개 응답을 버튼 없는 진행 임베드로 교체한다."""
        history = select_one(db.cursor(), "travel_history", {"id": result["history_id"]})
        completed = bool(history and history["status"] == "completed")
        await interaction.edit_original_response(content=None,
            embed=travel_progress_embed(quote, result, int(time.time()), completed, role_pending), view=None)
        if not completed:
            self.progress_messages[result["history_id"]] = (interaction, dict(quote), dict(result))

    async def refresh_progress(self):
        """비공개 화면만 갱신하며 닫기·토큰 만료·전송 실패가 실제 이동에 영향을 주지 않게 한다."""
        for history_id, (interaction, quote, result) in list(self.progress_messages.items()):
            if interaction.is_expired():
                self.progress_messages.pop(history_id, None)
                continue
            history = select_one(db.cursor(), "travel_history", {"id": history_id})
            if not history:
                self.progress_messages.pop(history_id, None)
                continue
            completed = history["status"] == "completed"
            trip = db.execute("SELECT error FROM travel WHERE history_id=?", (history_id,)).fetchone()
            try:
                await interaction.edit_original_response(content=None,
                    embed=travel_progress_embed(quote, result, int(time.time()), completed, bool(trip and trip["error"])),
                    view=None)
            except discord.HTTPException:
                self.progress_messages.pop(history_id, None)
                continue
            if completed:
                self.progress_messages.pop(history_id, None)

    def require_terminal_channel(self, interaction, destination):
        """패널이 해당 도착 지역의 지정된 공개 터미널에 있는지 확인한다."""
        if self.bot.terminal_channel_ids.get(destination) != interaction.channel_id:
            raise ValueError("해당 지역의 터미널 채널에서 이용하세요.")

    async def prepare_terminal_trip(self, interaction, destination, transport_id):
        """최신 지역 역할로 출발지를 구하고 개인 견적과 첫 확인 버튼을 전송한다."""
        require_service_member(self.bot, interaction, db)
        self.require_terminal_channel(interaction, destination)
        await interaction.response.defer(ephemeral=True)
        member = await interaction.guild.fetch_member(interaction.user.id)
        if select_one(db.cursor(), "travel", {"user_id": member.id}):
            raise ValueError("이미 이동 중입니다. 도착 후 다시 신청하세요.")
        departure = member_departure(db.cursor(), member)
        if departure == destination:
            raise ValueError("이미 해당 지역에 있습니다.")
        active_account(db.cursor(), member.id)
        rows = [row for row in self.services(departure, destination) if row["transport_id"] == transport_id]
        if not rows:
            raise ValueError("현재 지역에서 해당 교통수단으로 운행하는 노선이 없습니다.")
        if len(rows) != 1:
            raise ValueError("동일한 교통수단의 노선 설정이 중복되어 있습니다. 관리자에게 문의하세요.")
        quote = transport_quote(db.cursor(), rows[0]["id"])
        self.check_roles(member, quote)
        regions = {row["id"]: row["name"] for row in db.execute("SELECT id,name FROM departments").fetchall()}
        embed = discord.Embed(title="🚉 이동 안내", color=0x1ABC9C)
        for name, value in (("출발지", regions[departure]), ("목적지", regions[destination]),
                            ("교통수단", quote["name"]), ("소요 시간", duration_text(quote["duration_seconds"])),
                            ("요금", nex(quote["price"]))):
            embed.add_field(name=name, value=value)
        await interaction.followup.send("정말 이동하시겠습니까?", embed=embed,
            view=TravelConfirmation(self, member.id, quote, f"travel:{interaction.id}"),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    def services(self, departure, destination):
        """설정된 노선의 교통수단별 요금과 시간을 반환한다."""
        return db.execute("SELECT s.*,t.name FROM transport_services s JOIN transport_types t ON t.id=s.transport_id WHERE s.departure=? AND s.destination=? AND s.is_active=1 AND t.is_active=1 ORDER BY t.id,s.id", (departure, destination)).fetchall()

    def terminal_embed(self, destination, page=0):
        """이 터미널이 도착지임을 안내하고 개인별 출발지 판단 방식을 표시한다."""
        region = select_one(db.cursor(), "departments", {"id": destination})
        embed = discord.Embed(title=f"🚉 {region['name']} 터미널", color=0x1ABC9C,
                              description=f"이곳은 **{region['name']}행 공개 터미널**입니다.\n출발지는 본인의 **현재 지역 역할**로 확인합니다.\n교통수단을 선택하면 개인 화면에서 **소요 시간·가격**을 확인할 수 있습니다.\n마지막 확인 버튼을 눌러야 결제 및 이동이 시작됩니다.")
        if not self.terminal_vehicles(destination):
            embed.add_field(name="운행 안내", value="노선별 요금과 소요 시간을 준비 중입니다.", inline=False)
        embed.set_footer(text=f"Nexus 교통 안내 | {page + 1}/{max(1, (len(self.terminal_vehicles(destination)) + 24) // 25)}")
        return embed

    def terminal_page(self, destination, page):
        """현재 교통수단 수에 맞는 페이지를 유지하며 패널을 갱신한다."""
        count = max(1, (len(self.terminal_vehicles(destination)) + 24) // 25)
        page %= count
        return self.terminal_embed(destination, page), TerminalView(self, destination, page)

    def check_roles(self, member, quote):
        """결제 전에 출발지 역할과 목적지 역할의 실제 관리 가능 여부를 확인한다."""
        if select_one(db.cursor(), "travel", {"user_id": member.id}):
            raise ValueError("이미 이동 중입니다. 도착 후 다시 신청하세요.")
        departure = member_departure(db.cursor(), member)
        if departure != quote["departure"]:
            raise ValueError("출발 지역 역할이 변경되었습니다. 터미널에서 다시 선택하세요.")
        regions = {row["id"]: row["role_id"] for row in db.execute("SELECT id,role_id FROM departments").fetchall()}
        source = member.guild.get_role(regions.get(quote["departure"]))
        destination = member.guild.get_role(regions.get(quote["destination"]))
        me = member.guild.me
        if source is None or source not in member.roles or destination is None:
            raise ValueError("현재 지역 역할과 출발·목적지 역할 설정을 확인하세요.")
        managed_regions = [role for role in member.roles if role.id in set(regions.values())]
        if not me.guild_permissions.manage_roles or any(role.managed or role.is_default() or role >= me.top_role for role in [destination, *managed_regions]):
            raise ValueError("봇이 지역 역할을 변경할 수 없습니다. 역할 관리 권한과 순서를 확인하세요.")
        self.travel_role(member.guild)
        return departure

    def travel_role(self, guild, role_id=None):
        """이동중 역할이 설정되어 있고 지역·시민·감옥 역할과 겹치지 않는지 확인한다."""
        ident = role_id or getattr(self.bot, "travel_role_id", None)
        role = guild.get_role(ident) if ident else None
        regional = {row["role_id"] for row in db.execute("SELECT role_id FROM departments").fetchall()}
        protected = {getattr(self.bot, "citizen_role_id", None), getattr(self.bot, "prison_role_id", None)}
        if role is None or ident in regional | protected:
            raise ValueError("TRAVEL_ROLE_ID에 별도의 이동중 역할 ID를 설정하세요.")
        if (not guild.me.guild_permissions.manage_roles or role.is_default() or role.managed
                or role >= guild.me.top_role or role.permissions.administrator
                or role.permissions.manage_roles or role.permissions.moderate_members):
            raise ValueError("이동중 역할은 봇보다 낮은 일반 역할이어야 하며 봇에 역할 관리 권한이 필요합니다.")
        return role

    async def sync_trip(self, guild, trip):
        """저장된 이동을 기준으로 출발 역할 전환 또는 만료된 도착을 반복 복구한다."""
        if has_active_prison_sentence(db, trip['user_id'], int(time.time())):
            raise ValueError('수감 중이라 이동 역할 정산을 보류합니다. 석방 후 자동 재시도합니다.')
        if trip["arrival_at"] <= int(time.time()):
            await self.arrive(guild, trip)
            return
        if execution_pending(db.cursor(), trip["user_id"]):
            raise ValueError("예약 제재 중이라 이동중 역할 지급을 보류합니다.")
        member = await guild.fetch_member(trip["user_id"])
        role = self.travel_role(guild, trip.get("travel_role_id"))
        if not trip.get("travel_role_id"):
            with transaction(db) as cursor:
                update_data(cursor, "travel", {"travel_role_id": role.id}, {"user_id": trip["user_id"]})
        regional = {row["role_id"] for row in db.execute("SELECT role_id FROM departments").fetchall()}
        old = [item for item in member.roles if item.id in regional]
        if any(item.managed or item.is_default() or item >= guild.me.top_role for item in old):
            raise ValueError("이동 중 지역 역할을 제거할 수 없습니다. 역할 순서를 확인하세요.")
        if role not in member.roles:
            await member.add_roles(role, reason="Nexus 이동 출발", atomic=True)
        if old:
            await member.remove_roles(*old, reason="Nexus 이동 출발", atomic=True)
        with transaction(db) as cursor:
            update_data(cursor, "travel", {"next_run": min(trip["arrival_at"], int(time.time()) + 30), "error": None},
                        {"user_id": trip["user_id"]})

    async def arrive(self, guild, trip):
        """도착 시각 이후 역할 전환 성공을 확인한 뒤 이동을 완료한다."""
        if has_active_prison_sentence(db, trip['user_id'], int(time.time())):
            raise ValueError('수감 중이라 지역 역할 지급을 보류합니다. 석방 후 자동 재시도합니다.')
        if execution_pending(db.cursor(), trip["user_id"]):
            raise ValueError("예약 제재 중이라 지역 역할 지급을 보류합니다.")
        member = await guild.fetch_member(trip["user_id"])
        roles = {row["role_id"] for row in db.execute("SELECT role_id FROM departments").fetchall() if row["role_id"]}
        region = select_one(db.cursor(), "departments", {"id": trip["destination"]})
        destination = guild.get_role(region["role_id"]) if region and region["role_id"] else None
        me = guild.me
        transit_id = trip.get("travel_role_id")
        old = [role for role in member.roles if (role.id in roles or role.id == transit_id) and role != destination]
        if destination is None or not me.guild_permissions.manage_roles or any(role.managed or role >= me.top_role for role in [destination, *old]):
            raise ValueError("도착지 역할을 변경할 수 없어 이동 완료를 보류합니다.")
        if destination not in member.roles:
            await member.add_roles(destination, reason="Nexus 이동 도착", atomic=True)
        if old:
            await member.remove_roles(*old, reason="Nexus 이동 도착", atomic=True)
        finish_trip(db, trip["user_id"], int(time.time()))

    @commands.Cog.listener()
    async def on_ready(self):
        """진행 중인 이동과 터미널 복구 작업을 시작한다."""
        if not self.worker.is_running():
            self.worker.start()

    @tasks.loop(seconds=5)
    async def worker(self):
        """누락된 도착을 복구하고 노선 설정·터미널 메시지를 주기적으로 갱신한다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        for trip in db.execute("SELECT * FROM travel WHERE next_run<=? ORDER BY arrival_at,user_id", (int(time.time()),)).fetchall():
            try:
                async with self.lock:
                    await self.sync_trip(guild, dict(trip))
            except Exception as error:
                text = str(error)[:300] if isinstance(error, ValueError) else type(error).__name__
                with transaction(db) as cursor:
                    update_data(cursor, "travel", {"next_run": int(time.time()) + 30, "error": text}, {"user_id": trip["user_id"]})
                if trip["error"] != text:
                    LOGGER.warning("이동 도착 보류: %s", text)
        await self.refresh_progress()
        if self.next_panels > time.time():
            return
        self.next_panels = time.time() + 60
        try:
            path = ROOT / "config/transport.json"
            raw = path.read_bytes()
            payload = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("교통 설정은 JSON 객체여야 합니다.")
            rates_path = ROOT / "config/transport_rates.json"
            raw_rates = rates_path.read_bytes() if payload.get("distance_pricing") else b""
            from util.config_values import read_config
            signature = (raw, raw_rates,(ROOT/'config/nex.json').read_bytes())
            if signature != self.config_signature:
                rates = read_config(rates_path) if raw_rates else None
                configure_transport(db, payload, rates)
                self.bot.department_role_ids = configure_department_roles(db, {
                    row["id"]: self.bot.public_config.get(f"DEPARTMENT_ROLE_{row['id']}_ID", "") for row in db.execute("SELECT id FROM departments").fetchall()
                })
                self.config_signature = signature
            for destination, channel_id in self.bot.terminal_channel_ids.items():
                if not select_one(db.cursor(), "departments", {"id": destination}):
                    LOGGER.warning("터미널에 연결한 지역 %s이 DB에 없습니다.", destination)
                    continue
                channel = guild.get_channel(channel_id)
                if not isinstance(channel, discord.TextChannel):
                    LOGGER.warning("터미널 %s의 채널 설정을 확인하세요.", destination)
                    continue
                view = TerminalView(self, destination)
                if destination not in self.views:
                    self.bot.add_view(view)
                    self.views[destination] = view
                await ensure_panel(self.bot, db, channel, f"terminal.panel.{destination}", self.terminal_embed(destination), view,
                                   page_builder=lambda page, destination=destination: self.terminal_page(destination, page),
                                   legacy_custom_ids=(f"nexus:terminal:{destination}:destination",))
        except Exception:
            LOGGER.exception("교통 설정 또는 터미널 복구 실패")


async def setup(bot):
    """지역별 터미널과 영구 이동 처리기를 연결한다."""
    await bot.add_cog(Transport(bot))
