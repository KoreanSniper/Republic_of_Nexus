"""기존 시민 등록과 행정구역도를 이용한 읽기 전용 지역 조회를 제공한다."""

from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from cogs.economy import EconomyPages
from util.db_setup import db
from util.economy import nex
from util.regions import region_rows, select_region, regional_ranks, region_key

MAP_DIRECTORY = Path(__file__).resolve().parents[1] / 'asset' / 'region_maps'


class RegionPages(EconomyPages):
    """기존 페이지 이동을 재사용하되 지역 조회에 맞는 접근 안내를 제공한다."""

    async def interaction_check(self, interaction):
        """원래 조회자만 지역 목록과 순위 페이지를 전환하게 한다."""
        if interaction.user.id != self.user_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message('본인이 조회한 지역 정보에서 이용해주세요.', ephemeral=True)
            return False
        return True


def region_name(row):
    """사용자 지정 지역 이름을 멘션과 서식이 실행되지 않도록 표시한다."""
    name = discord.utils.escape_markdown(discord.utils.escape_mentions(row['name']))[:160]
    return f"{row['id']:02d} {name}"


class Regions(commands.Cog):
    """지역 정보·목록·인구·지도·두 종류 순위의 조회 처리를 담당한다."""

    def __init__(self, bot):
        """단일 서버 제한에 사용할 봇을 저장한다."""
        self.bot = bot

    def require(self, interaction):
        """외부 서버·DM·봇의 지역 조회를 거부한다."""
        if interaction.guild_id != self.bot.target_guild.id or not isinstance(interaction.user, discord.Member) or interaction.user.bot:
            raise ValueError('지정 서버에서만 지역 정보를 조회할 수 있습니다.')

    async def send_pages(self, interaction, title, lines):
        """기존 페이지 이동 화면으로 지역 조회를 비공개 전송한다."""
        view = RegionPages(title, lines, interaction.user.id, self.bot.target_guild.id)
        await interaction.response.send_message(embed=view.current_embed(), view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def info(self, interaction):
        """본인의 DB 등록 거주지 정보와 인구·관련 채널을 표시한다."""
        self.require(interaction)
        row = select_region(db, region_rows(db), interaction.user.id)
        description = discord.utils.escape_markdown(discord.utils.escape_mentions(row['description'] or '등록된 지역 소개가 없습니다.'))[:2000]
        embed = discord.Embed(title=f"📍 {region_name(row)}", description=description, color=0xD4AF37)
        embed.add_field(name='구분', value='수도' if row['is_capital'] else '행정구역')
        embed.add_field(name='재적 시민', value=f"{row['population']:,}명")
        embed.add_field(name='지역 역할', value=f"<@&{row['role_id']}>" if row['role_id'] else '미설정')
        terminal_id = getattr(self.bot, 'terminal_channel_ids', {}).get(row['id']) or row['transport_channel_id']
        if terminal_id:
            embed.add_field(name='터미널', value=f"<#{terminal_id}>")
        embed.set_footer(text='Nexus | 등록 거주지 기준 · 이동·수감 중에도 등록 지역에 집계')
        await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def listing(self, interaction):
        """등록된 모든 지역을 번호 순서와 재적 시민 수로 나열한다."""
        self.require(interaction)
        lines = [f"**{region_name(row)}**{' · 수도' if row['is_capital'] else ''}\n재적 시민 {row['population']:,}명" for row in region_rows(db)]
        await self.send_pages(interaction, '🗺️ 지역 목록', lines)

    async def population(self, interaction, name=None):
        """선택 지역 또는 본인 거주지의 재적 시민 수와 전체 비율을 표시한다."""
        self.require(interaction)
        rows = region_rows(db)
        row = select_region(db, rows, interaction.user.id, name)
        total = sum(item['population'] for item in rows)
        share = row['population'] / total * 100 if total else 0
        embed = discord.Embed(title=f"👥 {region_name(row)} 인구", color=0x9B59B6)
        embed.add_field(name='재적 시민', value=f"{row['population']:,}명")
        embed.add_field(name='공화국 재적 시민 대비', value=f'{share:.1f}%')
        embed.set_footer(text='Nexus | 재적 시민·등록 거주지 기준')
        await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def autocomplete(self, interaction, current):
        """지정 서버에서만 지역 이름과 번호의 자동완성 목록을 제공한다."""
        if interaction.guild_id != self.bot.target_guild.id:
            return []
        key = region_key(current)
        return [app_commands.Choice(name=f"{row['id']:02d} {row['name']}"[:100], value=str(row['id']))
                for row in region_rows(db) if key in region_key(row['name']) or key in f"{row['id']:02d}"][:25]

    async def map(self, interaction):
        """본인의 등록 거주지 번호에 해당하는 지역별 지도 이미지를 표시한다."""
        self.require(interaction)
        row = select_region(db, region_rows(db), interaction.user.id)
        configured = getattr(self.bot, 'public_config', {}).get('REGION_MAP_DIR')
        directory = Path(configured).expanduser() if configured else MAP_DIRECTORY
        if not directory.is_absolute():
            directory = Path(__file__).resolve().parents[1] / directory
        path = directory / f"{row['id']:02d}.png"
        if not path.is_file():
            raise ValueError(f"{row['id']:02d}.png 지도를 찾을 수 없습니다. config.json의 REGION_MAP_DIR를 확인해주세요.")
        if path.stat().st_size > interaction.guild.filesize_limit:
            raise ValueError('행정구역도 파일이 이 서버의 첨부 용량 제한을 초과합니다.')
        embed = discord.Embed(title=f'🗺️ {region_name(row)} 지도', color=0xD4AF37)
        filename = f"nexus-region-{row['id']:02d}.png"
        embed.set_image(url=f'attachment://{filename}')
        embed.set_footer(text='Nexus | 등록 거주지 기준 지역 지도')
        image_file = discord.File(path, filename=filename)
        try:
            await interaction.response.send_message(embed=embed, file=image_file, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        finally:
            image_file.close()

    async def ranking(self, interaction):
        """인구 순위와 재적 시민 총재산 순위를 함께 표시한다."""
        self.require(interaction)
        rows = region_rows(db)
        lines = ['**👥 재적 시민 수 순위**']
        lines.extend(f"**{rank}위** · {region_name(row)} · {row['population']:,}명" for rank, row in regional_ranks(rows, 'population'))
        lines.append('**💰 총재산 순위**\n재적 시민의 보유 Nex + 주식 평가액 합계')
        lines.extend(f"**{rank}위** · {region_name(row)} · {nex(row['assets'])}" for rank, row in regional_ranks(rows, 'assets'))
        lines.append('재적 시민·등록 거주지 기준 · 동점은 공동 순위 · 조회 시점 기준')
        await self.send_pages(interaction, '🏆 지역 순위', lines)


async def setup(bot):
    """공식 명령어와 분리된 지역 조회 처리기를 등록한다."""
    await bot.add_cog(Regions(bot))
