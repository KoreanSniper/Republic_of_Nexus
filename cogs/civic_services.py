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
from util.residence_registration import migrate_registration, initial_region, register_once
from util.embed import create_embed


class ResidenceConfirmation(discord.ui.View):
    """최초 거주지의 일회성 무료 선택을 본인에게 최종 확인한다."""

    def __init__(self, cog, user, department):
        """확인 대상 시민과 지역을 고정한다."""
        super().__init__(timeout=180)
        self.cog, self.user, self.department = cog, user, department

    @discord.ui.button(label='최초 거주지 확정', style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        """동시 클릭에도 최초 선택 한 건만 저장하고 시민권은 별도로 신청하게 한다."""
        require_service_member(self.cog.bot, interaction, db)
        if interaction.user.id != self.user:
            raise ValueError('본인의 거주지 선택만 확정할 수 있습니다.')
        async with self.cog.bot.get_cog('Economy').lock:
            register_once(db, self.user, self.department, int(time.time()))
        await interaction.response.edit_message(content='최초 거주지를 무료로 등록했습니다. 이제 시민권 신청 채널에서 시민권을 신청하세요.', embed=None, view=None)

    async def on_error(self, interaction, error, item):
        """이미 등록했거나 잘못된 선택을 비공개로 안내한다."""
        await self.cog.bot.get_cog('Punishments').cog_app_command_error(interaction, error)


class ResidenceView(discord.ui.View):
    """거주지등록 채널의 지역 선택 메뉴를 재시작 후에도 연결한다."""

    def __init__(self, cog):
        """기존 행정구역 원장에서 최초 등록 선택지를 만든다."""
        super().__init__(timeout=None)
        self.cog = cog
        select = discord.ui.Select(placeholder='최초 거주지를 선택하세요', custom_id='nexus:residence:first',
            options=[discord.SelectOption(label=f'{row["id"]:02d} · {row["name"]}', value=str(row['id']))
                     for row in db.execute('SELECT id,name FROM departments ORDER BY id')])
        select.callback = self.choose
        self.add_item(select)

    async def choose(self, interaction):
        """기존 시민과 등록자는 재선택하지 않고 신규 신청자만 확인 화면으로 안내한다."""
        require_service_member(self.cog.bot, interaction, db)
        if db.execute('SELECT 1 FROM residence_registrations WHERE user_id=?', (interaction.user.id,)).fetchone() or db.execute('SELECT 1 FROM citizens WHERE user_id=?', (interaction.user.id,)).fetchone():
            raise ValueError('이미 거주지가 있습니다. 변경은 기존 이동 시스템을 이용하세요.')
        department = int(interaction.data['values'][0])
        row = db.execute('SELECT name FROM departments WHERE id=?', (department,)).fetchone()
        if row is None:
            raise ValueError('존재하지 않는 행정구역입니다.')
        await interaction.response.send_message(embed=create_embed('🏠 최초 거주지 등록',
            f'**{row["name"]}**에 등록하시겠습니까?\n최초 등록은 무료이며 한 번만 가능합니다.\n이후 변경은 요금과 시간이 발생하는 기존 이동 시스템을 이용합니다.'),
            view=ResidenceConfirmation(self.cog, interaction.user.id, department), ephemeral=True)

    async def on_error(self, interaction, error, item):
        """거주지 등록 오류를 비공개로 안내한다."""
        await self.cog.bot.get_cog('Punishments').cog_app_command_error(interaction, error)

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




class CivicServices(commands.Cog):
    """시민권 패널과 법률 문서를 별도 DB 기록으로 유지한다."""

    def __init__(self, bot):
        """공개 패널·신청 처리에 필요한 잠금과 영구 View를 준비한다."""
        self.bot = bot
        self.lock = bot.get_cog("Punishments").lock
        self.refresh_lock = asyncio.Lock()
        self.citizenship_view = CitizenshipView(self)

    async def cog_load(self):
        """기존 시민권 버튼과 저장된 법률 버튼을 로그인 전에 등록한다."""
        migrate_registration(db)
        self.residence_view = ResidenceView(self)
        self.bot.add_view(self.residence_view)
        self.bot.add_view(self.citizenship_view)

    def cog_unload(self):
        """재로드 시 작업과 View를 종료하되 저장한 메시지는 유지한다."""
        self.worker.cancel()
        self.citizenship_view.stop()
        self.residence_view.stop()


    @commands.Cog.listener()
    async def on_ready(self):
        """중복 작업 없이 공개 패널 복구를 시작한다."""
        if not self.worker.is_running():
            self.worker.start()

    async def grant(self, member):
        """선등록 거주지 또는 기존 시민의 보존 거주지로 시민권과 계좌를 연결한다."""
        if execution_pending(db.cursor(), member.id):
            raise ValueError("예약 제재 대기 중에는 시민 역할을 다시 받을 수 없습니다.")
        if has_active_prison_sentence(db, member.id, int(time.time())):
            raise ValueError("수감 중에는 시민 역할을 다시 받을 수 없습니다. 석방 후 신청해주세요.")
        if select_one(db.cursor(), "travel", {"user_id": member.id}):
            raise ValueError("이동 중에는 시민권 역할을 다시 받을 수 없습니다. 도착 후 신청하세요.")
        role = member.guild.get_role(self.bot.citizen_role_id) if self.bot.citizen_role_id else None
        department = initial_region(db.cursor(), member.id)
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





    @tasks.loop(seconds=60)
    async def worker(self):
        """시민권 패널·미완료 신청·법률 스레드를 재시작 후 복구한다."""
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        async with self.refresh_lock:
            try:
                raw = str(getattr(self.bot, 'public_config', {}).get('RESIDENCE_REGISTRATION_CHANNEL_ID') or '')
                if raw:
                    registration_channel = guild.get_channel(int(raw))
                    if not isinstance(registration_channel, discord.TextChannel):
                        raise ValueError('거주지등록 채널 ID를 확인하세요.')
                    await ensure_panel(self.bot, db, registration_channel, 'residence.registration.panel',
                        create_embed('🏠 최초 거주지 등록', '시민권 신청 전에 아래 목록에서 거주지를 등록하세요.\n최초 등록은 무료·1회이며 기존 시민과 재입국자는 기존 거주지를 유지합니다.'), self.residence_view)
                if self.bot.citizenship_channel_id:
                    channel = guild.get_channel(self.bot.citizenship_channel_id)
                    if not isinstance(channel, discord.TextChannel):
                        raise ValueError("시민권 신청 채널 설정을 확인하세요.")
                    embed = discord.Embed(title="📖 Nexus 시민권 신청", description="최초 거주지를 먼저 등록한 후 **시민권 신청** 버튼을 누르세요.\n기존 시민·재입국자는 기존 거주지와 시민 번호·재산을 유지합니다.", color=0xD4AF37)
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


async def setup(bot):
    """공개 시민권 및 거주지 서비스를 등록한다."""
    await bot.add_cog(CivicServices(bot))
