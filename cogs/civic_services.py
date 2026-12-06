"""시민권 신청과 종류별 법률 스레드를 재시작 가능한 공개 패널로 제공한다."""

import asyncio
import hashlib
import logging
import time
from pathlib import Path

import discord
from discord.ext import commands, tasks

from util.db_setup import db
from util.db_utils import select_one, update_data
from util.economy import open_account
from util.civic_runtime import ensure_panel, execution_pending, has_active_prison_sentence, load_config, require_service_member
from util.moderation import transaction

ROOT = Path(__file__).resolve().parents[1]
LOGGER = logging.getLogger(__name__)


class CitizenshipView(discord.ui.View):
    """재시작 뒤에도 같은 시민권 버튼을 사용하게 한다."""

    def __init__(self, cog):
        """시민권 처리기를 고정된 버튼 ID에 연결한다."""
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="시민권 신청", style=discord.ButtonStyle.success, custom_id="nexus:citizenship:apply")
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button):
        """신청자 본인에게 시민 역할을 부여하고 기존 계좌를 보존한다."""
        await self.cog.apply_citizenship(interaction)

    async def on_error(self, interaction, error, item):
        """권한 부족 등 신청 실패를 비공개로 알린다."""
        await self.cog.bot.get_cog("Punishments").cog_app_command_error(interaction, error)


class LawPages(discord.ui.View):
    """법률 종류별로 독립된 영구 페이지 버튼을 제공한다."""

    def __init__(self, cog, group_key):
        """종류 키를 고정하고 서로 다른 스레드의 버튼 충돌을 방지한다."""
        super().__init__(timeout=None)
        self.cog, self.group_key = cog, group_key
        token = hashlib.sha256(group_key.encode()).hexdigest()[:20]
        for item, suffix in zip(self.children, ("previous", "first", "next")):
            item.custom_id = f"nexus:laws:{token}:{suffix}"

    async def change(self, interaction, direction):
        """해당 메시지의 표시 페이지를 읽고 이 종류의 법률만 넘긴다."""
        if interaction.guild_id != self.cog.bot.target_guild.id:
            raise ValueError("지정 서버에서만 사용할 수 있습니다.")
        pages = self.cog.law_pages(self.group_key)
        current = 0
        if interaction.message and interaction.message.embeds:
            footer = interaction.message.embeds[0].footer.text or ""
            try:
                current = int(footer.rsplit("|", 1)[-1].split("/")[0].strip()) - 1
            except ValueError:
                pass
        page = 0 if direction == 0 else (current + direction) % len(pages)
        await interaction.response.edit_message(embed=self.cog.law_embed(self.group_key, page), view=self)

    @discord.ui.button(label="이전", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        """같은 법률 종류의 이전 페이지로 이동한다."""
        await self.change(interaction, -1)

    @discord.ui.button(label="처음으로", style=discord.ButtonStyle.secondary)
    async def first(self, interaction: discord.Interaction, button: discord.ui.Button):
        """같은 법률 종류의 첫 페이지로 이동한다."""
        await self.change(interaction, 0)

    @discord.ui.button(label="다음", style=discord.ButtonStyle.primary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        """같은 법률 종류의 다음 페이지로 이동한다."""
        await self.change(interaction, 1)

    async def on_error(self, interaction, error, item):
        """법률 조회 실패를 사용자에게 비공개로 전달한다."""
        await self.cog.bot.get_cog("Punishments").cog_app_command_error(interaction, error)


class CivicServices(commands.Cog):
    """시민권 패널과 법률 문서를 별도 DB 기록으로 유지한다."""

    def __init__(self, bot):
        """공개 패널·신청 처리에 필요한 잠금과 영구 View를 준비한다."""
        self.bot = bot
        self.lock = bot.get_cog("Punishments").lock
        self.refresh_lock = asyncio.Lock()
        self.citizenship_view = CitizenshipView(self)
        self.law_views = {}

    async def cog_load(self):
        """기존 시민권 버튼과 저장된 법률 버튼을 로그인 전에 등록한다."""
        self.bot.add_view(self.citizenship_view)
        for row in db.execute("SELECT group_key FROM law_threads").fetchall():
            self.register_law_view(row["group_key"])

    def cog_unload(self):
        """재로드 시 작업과 View를 종료하되 저장한 메시지는 유지한다."""
        self.worker.cancel()
        self.citizenship_view.stop()
        for view in self.law_views.values():
            view.stop()

    def register_law_view(self, key):
        """각 법률 종류의 영구 View를 한 번만 등록한다."""
        if key not in self.law_views:
            self.law_views[key] = LawPages(self, key)
            self.bot.add_view(self.law_views[key])
        return self.law_views[key]

    @commands.Cog.listener()
    async def on_ready(self):
        """중복 작업 없이 공개 패널 복구를 시작한다."""
        if not self.worker.is_running():
            self.worker.start()

    async def grant(self, member):
        """시민 역할과 기본 거주지 역할을 부여한 후 계좌를 연결한다."""
        if execution_pending(db.cursor(), member.id):
            raise ValueError("예약 제재 대기 중에는 시민 역할을 다시 받을 수 없습니다.")
        if has_active_prison_sentence(db, member.id, int(time.time())):
            raise ValueError("수감 중에는 시민 역할을 다시 받을 수 없습니다. 석방 후 신청해주세요.")
        if select_one(db.cursor(), "travel", {"user_id": member.id}):
            raise ValueError("이동 중에는 시민권 역할을 다시 받을 수 없습니다. 도착 후 신청하세요.")
        role = member.guild.get_role(self.bot.citizen_role_id) if self.bot.citizen_role_id else None
        existing = select_one(db.cursor(), "citizens", {"user_id": member.id})
        matches = [row["id"] for row in db.execute("SELECT id,role_id FROM departments").fetchall() if row["role_id"] in {item.id for item in member.roles}]
        if len(matches) > 1 and not existing:
            raise ValueError("지역 역할이 여러 개라 거주지를 확인할 수 없습니다.")
        department = existing["department"] if existing else (matches[0] if matches else 1)
        region = select_one(db.cursor(), "departments", {"id": department})
        region_role = member.guild.get_role(region["role_id"]) if region and region["role_id"] else None
        me = member.guild.me
        if role is None or region_role is None:
            raise ValueError("CITIZEN_ROLE_ID와 거주지 DEPARTMENT_ROLE 설정을 확인하세요.")
        if not me.guild_permissions.manage_roles or any(item.is_default() or item.managed or item >= me.top_role for item in (role, region_role)):
            raise ValueError("봇의 역할 관리 권한과 시민·지역 역할 순서를 확인하세요.")
        regional_ids = {row[0] for row in db.execute("SELECT role_id FROM departments WHERE role_id IS NOT NULL")}
        extra = [item for item in member.roles if item.id in regional_ids and item.id != region_role.id]
        if any(item.managed or item.is_default() or item >= me.top_role for item in extra):
            raise ValueError("중복 지역 역할을 제거할 수 없습니다. 역할 순서를 확인하세요.")
        if extra:
            await member.remove_roles(*extra, reason="Nexus 등록 거주지 동기화", atomic=True)
        missing = [item for item in (role, region_role) if item not in member.roles]
        if missing:
            await member.add_roles(*missing, reason="Nexus 시민권 신청", atomic=True)
        result = open_account(db, member.id, department, f"citizenship:{member.id}:{time.time_ns()}", int(time.time()))
        with transaction(db) as cursor:
            update_data(cursor, "citizenship_grants", {"status": "completed", "error": None}, {"user_id": member.id})
        return result

    async def apply_citizenship(self, interaction):
        """신청 의도를 먼저 기록하고 성공한 역할 부여를 시민 계좌와 연결한다."""
        require_service_member(self.bot, interaction, db)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.bot.get_cog("Economy").lock, self.lock:
            with transaction(db) as cursor:
                cursor.execute("INSERT INTO citizenship_grants(user_id,requested_at) VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET status='pending',error=NULL", (interaction.user.id, int(time.time())))
            member = await interaction.guild.fetch_member(interaction.user.id)
            result = await self.grant(member)
        await interaction.followup.send(f"시민권 신청이 완료되었습니다.\n시민 번호: {result['citizen_id']:06d}\n시민 역할과 거주지 역할이 연결되었습니다.", ephemeral=True)

    def load_laws(self):
        """종류별 설정 원문을 기존 법률 테이블에 반영하며 기존 법률은 보존한다."""
        payload = load_config(ROOT / "config/laws.json", "groups")
        seen, names = set(), set()
        records = []
        for group in payload["groups"]:
            key, name, pages = group.get("key"), group.get("name"), group.get("pages")
            if not isinstance(key, str) or not key or len(key) > 80 or key in seen or not isinstance(name, str) or not 1 <= len(name) <= 100 or name in names or not isinstance(pages, list):
                raise ValueError("법률 groups에는 고유 key·name·pages가 필요합니다.")
            seen.add(key)
            names.add(name)
            for page, item in enumerate(pages, 1):
                if not isinstance(item, dict) or not isinstance(item.get("title"), str) or not 1 <= len(item["title"]) <= 256 or not isinstance(item.get("content"), str) or not item["content"].strip():
                    raise ValueError("법률 각 페이지에는 제목과 본문이 필요합니다.")
                records.append((f"config:{key}:{page}", item["title"], item["content"], key))
        with transaction(db) as cursor:
            cursor.execute("UPDATE laws SET is_active=0 WHERE law_number LIKE 'config:%'")
            for group in payload["groups"]:
                cursor.execute("INSERT INTO law_threads(group_key,name) VALUES (?,?) ON CONFLICT(group_key) DO UPDATE SET name=excluded.name", (group["key"], group["name"]))
            for number, title, content, key in records:
                cursor.execute("INSERT INTO laws(law_number,title,content,law_type,created_at,effective_at) VALUES (?,?,?,?,?,?) ON CONFLICT(law_number) DO UPDATE SET title=excluded.title,content=excluded.content,is_active=1,updated_at=excluded.created_at", (number, title, content, key, int(time.time()), int(time.time())))
            for row in cursor.execute("SELECT DISTINCT law_type FROM laws WHERE is_active=1").fetchall():
                cursor.execute("INSERT OR IGNORE INTO law_threads(group_key,name) VALUES (?,?)", (row[0], row[0]))

    def law_pages(self, key):
        """다른 종류의 문서와 섞이지 않게 본문을 임베드 길이에 맞춰 나눈다."""
        pages = []
        for law in db.execute("SELECT title,content FROM laws WHERE law_type=? AND is_active=1 ORDER BY id", (key,)).fetchall():
            for start in range(0, len(law["content"]), 3800):
                pages.append((law["title"], law["content"][start:start + 3800]))
        return pages or [("법률 안내", "아직 등록된 법률이 없습니다.")]

    def law_embed(self, key, page=0):
        """해당 법률 종류의 한 페이지를 표시한다."""
        pages = self.law_pages(key)
        title, content = pages[page % len(pages)]
        embed = discord.Embed(title=title, description=content, color=0xD4AF37)
        embed.set_footer(text=f"Nexus 법률 · {key} | {page % len(pages) + 1}/{len(pages)}")
        return embed

    async def refresh_laws(self, guild):
        """규칙 채널의 독립 법률 스레드와 헌법 링크를 중복 없이 복구한다."""
        self.load_laws()
        rules_id = select_one(db.cursor(), "settings", {"key": "rules_message_id"})
        if not rules_id:
            return
        channel = guild.get_channel(self.bot.rules_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        links = []
        for row in db.execute("SELECT * FROM law_threads ORDER BY group_key").fetchall():
            view = self.register_law_view(row["group_key"])
            thread = None
            if row["thread_id"]:
                try:
                    thread = await self.bot.fetch_channel(row["thread_id"])
                except discord.NotFound:
                    pass
            if thread is None:
                candidates = [item for item in channel.threads if item.name == row["name"] and item.owner_id == self.bot.user.id]
                if not candidates:
                    async for item in channel.archived_threads(limit=None):
                        if item.name == row["name"] and item.owner_id == self.bot.user.id:
                            candidates.append(item)
                            break
                thread = candidates[0] if candidates else await channel.create_thread(name=row["name"], type=discord.ChannelType.public_thread, reason="Nexus 법률 종류별 문서")
                with transaction(db) as cursor:
                    update_data(cursor, "law_threads", {"thread_id": thread.id}, {"group_key": row["group_key"]})
            if not isinstance(thread, discord.Thread) or thread.parent_id != channel.id:
                raise ValueError("법률 스레드의 부모 채널이 규칙 채널과 다릅니다.")
            if thread.archived:
                await thread.edit(archived=False)
            if thread.name != row["name"]:
                await thread.edit(name=row["name"])
            key = row["group_key"]
            await ensure_panel(self.bot, db, thread, f"laws.panel.{key}", self.law_embed(key), view,
                               page_builder=lambda page, key=key, view=view: (self.law_embed(key, page), view))
            links.append(f"[{discord.utils.escape_markdown(row['name'])}](https://discord.com/channels/{guild.id}/{thread.id})")
        if links:
            message = await channel.fetch_message(int(rules_id["value"]))
            if message.embeds:
                embed = message.embeds[0].copy()
                for index in reversed(range(len(embed.fields))):
                    if embed.fields[index].name == "법률 스레드":
                        embed.remove_field(index)
                text = "\n".join(links)
                if len(text) > 1000:
                    text = text[:text.rfind("\n", 0, 900)] + "\n더 많은 법률은 채널 스레드 목록에서 확인하세요."
                if len(embed) + len(text) + 6 <= 6000 and len(embed.fields) < 25:
                    embed.add_field(name="법률 스레드", value=text, inline=False)
                    await message.edit(embed=embed)

    @tasks.loop(seconds=60)
    async def worker(self):
        """시민권 패널·미완료 신청·법률 스레드를 재시작 후 복구한다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        async with self.refresh_lock:
            try:
                if self.bot.citizenship_channel_id:
                    channel = guild.get_channel(self.bot.citizenship_channel_id)
                    if not isinstance(channel, discord.TextChannel):
                        raise ValueError("시민권 신청 채널 설정을 확인하세요.")
                    embed = discord.Embed(title="📖 Nexus 시민권 신청", description="아래 **시민권 신청** 버튼으로 시민 역할을 받을 수 있습니다.\n거주지가 없는 신규 시민은 Nexus에 등록됩니다.", color=0xD4AF37)
                    await ensure_panel(self.bot, db, channel, "citizenship.panel", embed, self.citizenship_view)
                for row in db.execute("SELECT user_id FROM citizenship_grants WHERE status='pending'").fetchall():
                    try:
                        async with self.bot.get_cog("Economy").lock, self.lock:
                            await self.grant(await guild.fetch_member(row["user_id"]))
                    except (ValueError, discord.HTTPException) as error:
                        with transaction(db) as cursor:
                            update_data(cursor, "citizenship_grants", {"error": str(error)[:300]}, {"user_id": row["user_id"]})
            except Exception:
                LOGGER.exception("시민권 패널 복구 실패")
            try:
                await self.refresh_laws(guild)
            except Exception:
                LOGGER.exception("법률 스레드 복구 실패")


async def setup(bot):
    """공개 시민 서비스와 법률 View를 등록한다."""
    await bot.add_cog(CivicServices(bot))
