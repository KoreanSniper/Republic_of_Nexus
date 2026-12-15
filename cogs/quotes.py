"""실행자의 아바타·서버 닉네임으로 명언 이미지를 전송한다."""

import asyncio

import discord
from discord import app_commands
from discord.ext import commands

from util.quote_image import render_quote


class Quotes(commands.Cog):
    """단일 서버의 이미지 요청 수를 제한하고 공통 오류 안내를 사용한다."""

    def __init__(self,bot):
        """프로필 다운로드 처리기를 재사용하고 이미지 작업을 둘까지 제한한다."""
        self.bot=bot;self.renders=asyncio.Semaphore(2);self.pending=0

    @app_commands.command(name='명언',description='입력한 문구와 본인의 아바타를 흑백 명언 이미지로 만듭니다.')
    @app_commands.guild_only()
    @app_commands.rename(message='메시지')
    @app_commands.describe(message='이미지에 넣을 문구입니다. 1~2000자, 작성자는 실행자 본인으로 표시합니다.')
    async def quote(self,interaction:discord.Interaction,message:app_commands.Range[str,1,2000]):
        """실행자의 실제 닉네임·사용자명을 사용하여 메모리 PNG를 채널에 전송한다."""
        if interaction.guild_id!=self.bot.target_guild.id or not isinstance(interaction.user,discord.Member) or interaction.user.bot:
            raise ValueError('지정 서버에서 이용해주세요.')
        if not message.strip():raise ValueError('문구를 입력해주세요.')
        if self.pending>=8:raise ValueError('이미지 요청이 많습니다. 잠시 후 다시 이용해주세요.')
        self.pending+=1
        try:
            await interaction.response.defer(thinking=True)
            async with self.renders:
                member=interaction.user;avatar=None;profiles=self.bot.get_cog('Profiles')
                if profiles:
                    avatar=await profiles.service.avatar(str(member.display_avatar.with_static_format('png').with_size(512)))
                    if avatar is None:avatar=await profiles.service.avatar(str(member.default_avatar))
                output=await asyncio.to_thread(render_quote,message,member.display_name,member.name,avatar)
            file=discord.File(output,filename='nexus-quote.png')
            try:await interaction.followup.send(file=file,allowed_mentions=discord.AllowedMentions.none())
            finally:file.close();output.close()
        finally:self.pending-=1

    async def cog_app_command_error(self,interaction,error):
        """기존 공통 오류 안내를 사용하여 이미지 내부 처리 내용을 노출하지 않는다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)


async def setup(bot):
    """공식 명령 재등록 전에 명언 이미지 처리기를 로드한다."""
    await bot.add_cog(Quotes(bot))
