"""직업 구분 없이 50번 클릭해 보상을 받는 단일 일하기 명령을 제공한다."""

import asyncio
import logging
import time
from weakref import WeakValueDictionary

import discord
from discord import app_commands
from discord.ext import commands,tasks

from util.db_setup import db
from util.embed import create_embed
from util.moderation import transaction
from util.work import WorkService,TARGET,REWARD,COOLDOWN

LOGGER=logging.getLogger(__name__)


def work_embed(row):
    """작업 대상·첫 클릭 기준 기한·완료 보상을 쉬운 문장으로 표시한다."""
    status=row['status'];reward=row.get('reward',REWARD);text=f'<@{row["user_id"]}>님의 일하기\n버튼을 **50번** 누르면 **{reward:,} Nex**를 받습니다.'
    if status=='READY':text+='\n첫 클릭부터 **10분 이내**에 완료하세요.'
    elif status=='ACTIVE':text+=f'\n완료 기한: <t:{row["deadline"]}:R>'
    elif status=='COMPLETED':text+=f'\n✅ **{reward:,} Nex**를 받았습니다!\n다음 일하기: <t:{row["completed_at"]+COOLDOWN}:R>'
    else:text+='\n⌛ 10분이 지나 작업이 종료되었습니다. 보상은 지급되지 않았습니다.'
    return create_embed('🔨 일하기',text,discord.Colour(0x57F287 if status=='COMPLETED' else 0x3498DB))


class WorkButton(discord.ui.DynamicItem[discord.ui.Button],template=r'nexus:work:(?P<ident>[a-f0-9]{32})'):
    """재시작 후에도 DB 상태와 소유권을 확인하는 클릭 버튼."""

    def __init__(self,ident,count=0,disabled=False):
        """클릭 횟수와 작업 고유 번호를 단일 버튼에 넣는다."""
        super().__init__(discord.ui.Button(label=f'{count}/{TARGET}',style=discord.ButtonStyle.primary,
            custom_id=f'nexus:work:{ident}',disabled=disabled))
        self.ident=ident

    @classmethod
    async def from_custom_id(cls,interaction,item,match):
        """메시지의 숫자를 신뢰하지 않고 작업 번호만 복원한다."""
        return cls(match['ident'])

    async def callback(self,interaction):
        """클릭 요청을 직렬화하고 최신 숫자로 같은 메시지를 수정한다."""
        cog=interaction.client.get_cog('Work')
        if cog is None:return
        try:
            cog.require(interaction)
            await interaction.response.defer()
            async with cog.lock(self.ident):
                async with cog.economy.lock:
                    row=cog.service.click(self.ident,interaction.user.id,interaction.guild_id,interaction.id)
                await interaction.edit_original_response(embed=work_embed(row),view=work_view(row),allowed_mentions=discord.AllowedMentions.none())
                if row['message_id']==interaction.message.id:
                    async with cog.economy.lock:cog.service.rendered(self.ident,row['revision'])
        except Exception as error:await cog.error(interaction,error)


def work_view(row):
    """활성 작업은 누를 수 있게, 완료·만료 작업은 비활성화된 버튼 하나로 만든다."""
    view=discord.ui.View(timeout=None)
    view.add_item(WorkButton(row['id'],row['clicks'],row['status'] in ('COMPLETED','EXPIRED')))
    return view


class Work(commands.Cog):
    """시민권 확인·기한 만료·기존 고용센터 정리를 담당한다."""

    def __init__(self,bot):
        """기존 공통 경제 잠금과 DB를 사용하는 작업 서비스를 구성한다."""
        self.bot=bot;self.service=WorkService(db);self.guards=WeakValueDictionary()

    @property
    def economy(self):
        """서비스 준비 순서에 의존하지 않고 현재 경제 Cog를 가져온다."""
        return self.bot.get_cog('Economy')

    def lock(self,key):
        """같은 작업 화면의 클릭과 자동 수정을 직렬화한다."""
        guard=self.guards.get(key)
        if guard is None:guard=asyncio.Lock();self.guards[key]=guard
        return guard

    def require(self,interaction):
        """지정 서버의 시민만 작업 명령과 버튼을 이용하게 한다."""
        self.economy.require_guild(interaction)
        if self.bot.citizen_role_id not in {role.id for role in interaction.user.roles}:raise ValueError('시민권이 필요합니다.')

    async def cog_load(self):
        """기존 메시지의 영구 클릭 처리기를 등록한다."""
        self.bot.add_dynamic_items(WorkButton)

    def cog_unload(self):
        """기한 갱신 작업과 클릭 처리기를 해제한다."""
        self.expire_worker.cancel();self.bot.remove_dynamic_items(WorkButton)

    @commands.Cog.listener()
    async def on_ready(self):
        """재접속 시 만료 처리를 재개하고 기존 고용센터 버튼을 제거한다."""
        if not self.expire_worker.is_running():self.expire_worker.start()
        try:
            guild=self.bot.get_guild(self.bot.target_guild.id)
            if guild is None:return
            rows=db.execute('SELECT key,value FROM settings WHERE key LIKE ?',(f'employment:message:{guild.id}:%',)).fetchall()
            for row in rows:
                key='work:retired-center:'+row['value']
                if db.execute('SELECT 1 FROM settings WHERE key=?',(key,)).fetchone():continue
                channel=guild.get_channel(int(row['key'].rsplit(':',1)[1]))
                if channel is None:continue
                try:await channel.get_partial_message(int(row['value'])).edit(content='기존 고용센터는 운영을 종료했습니다. `/일하기`를 이용해주세요.',embed=None,view=None)
                except discord.NotFound:pass
                async with self.economy.lock:
                    with transaction(db) as cursor:cursor.execute('INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)',(key,'done'))
        except Exception:LOGGER.exception('기존 고용센터 정리 실패')

    @app_commands.command(name='일하기',description='10분 안에 버튼을 50번 눌러 Nex 보상을 받습니다. 완료 후 쿨타임 6시간.')
    @app_commands.guild_only()
    async def work(self,interaction:discord.Interaction):
        """현재 작업을 재사용하거나 새 0/50 버튼을 게시한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True)
        async with self.lock(f'user:{interaction.user.id}'):
            async with self.economy.lock:row=self.service.start(interaction.user.id,interaction.guild_id)
            if row['message_id']:
                guild=self.bot.get_guild(interaction.guild_id);channel=guild.get_channel_or_thread(row['channel_id']) if guild else None
                if channel:
                    try:
                        async with self.lock(row['id']):
                            async with self.economy.lock:row=self.service.get(row['id'])
                            await channel.get_partial_message(row['message_id']).edit(embed=work_embed(row),view=work_view(row))
                        await interaction.followup.send(f'진행 중인 작업입니다: https://discord.com/channels/{row["guild_id"]}/{row["channel_id"]}/{row["message_id"]}',ephemeral=True)
                        return
                    except discord.NotFound:pass
            message=await interaction.channel.send(embed=work_embed(row),view=work_view(row),allowed_mentions=discord.AllowedMentions.none())
            async with self.economy.lock:self.service.bind(row['id'],message.channel.id,message.id)
            await interaction.followup.send(f'일하기를 시작할 수 있습니다: {message.jump_url}',ephemeral=True)

    @tasks.loop(seconds=5)
    async def expire_worker(self):
        """기한이 지난 작업만 비활성화하며 중복 메시지 조회를 하지 않는다."""
        now=int(time.time())
        try:
            async with self.economy.lock:rows=self.service.pending(self.bot.target_guild.id,now)
            guild=self.bot.get_guild(self.bot.target_guild.id)
            if guild is None:return
            for candidate in rows:
                async with self.lock(candidate['id']):
                    async with self.economy.lock:row=self.service.get(candidate['id'])
                    channel=guild.get_channel_or_thread(row['channel_id'])
                    if channel is None:
                        async with self.economy.lock:self.service.rendered(row['id'],row['revision'])
                        continue
                    try:
                        await channel.get_partial_message(row['message_id']).edit(embed=work_embed(row),view=work_view(row),allowed_mentions=discord.AllowedMentions.none())
                    except discord.NotFound:pass
                    except discord.HTTPException:
                        async with self.economy.lock:
                            with transaction(db) as cursor:cursor.execute('UPDATE simple_work_sessions SET retry_at=? WHERE id=?',(now+30,row['id']))
                        continue
                    async with self.economy.lock:self.service.rendered(row['id'],row['revision'])
        except Exception:LOGGER.exception('일하기 기한 처리 실패')

    async def cog_app_command_error(self,interaction,error):
        """작업 오류를 기존 경제 오류 안내기로 전달한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        await self.error(interaction,getattr(error,'original',error))

    async def error(self,interaction,error):
        """쿨타임·소유권·잔액 오류를 개인에게만 안내한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        await self.economy.cog_app_command_error(interaction,error)


async def setup(bot):
    """직업 그룹 없이 단일 일하기 Cog를 등록한다."""
    await bot.add_cog(Work(bot))
