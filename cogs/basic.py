import discord
from discord import app_commands
from discord.ext import commands

from util.db_setup import cursor
from util.rule import RulesView, create_rules_embed


class Basic(commands.Cog):
    def __init__(self, bot: commands.Bot):
        """기본 명령에서 사용할 봇 인스턴스를 저장한다."""
        self.bot = bot

    @app_commands.command(name="핑", description="봇의 응답 속도를 확인합니다.")
    @app_commands.guild_only()
    async def ping(self, interaction: discord.Interaction):
        """봇의 현재 응답 속도를 비공개로 안내한다."""
        await interaction.response.send_message(f"퐁! {self.bot.latency * 1000:.0f}ms", ephemeral=True)



async def setup(bot: commands.Bot):
    """기존 봇에 기본 명령 Cog를 추가한다."""
    await bot.add_cog(Basic(bot))
