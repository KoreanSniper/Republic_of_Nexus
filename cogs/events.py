"""관리자 비정기 이벤트 작성과 영구 참가·취소 버튼을 제공한다."""

import asyncio
from datetime import datetime
import logging
import json
import time
from types import SimpleNamespace

import discord
from discord import app_commands
from discord.ext import commands,tasks

from util.db_setup import db
from util.embed import create_embed
from util.events import EventService,event_values
from util.event_rewards import resolve_reward
from util.state_shop_purchase import RolePurchaseService
from util.content import ContentService
from util.command_guide import require_admin
from util.moderation import transaction
from util.national_calendar import KST

LOGGER=logging.getLogger(__name__)


def event_embed(row):
    """입력한 행사 정보와 실제 참가 인원을 공개 Embed로 만든다."""
    status='참가 접수 중' if row['status']=='OPEN' and row['deadline']>time.time() else '접수 종료'
    if row.get('reward_status')=='COMPLETE':status=f'보상 지급 완료 · {row["reward_paid"]}/{row["reward_total"]}명'
    elif row.get('reward_status')=='ERROR':status='보상 확인 필요'
    elif row.get('reward_status')=='PENDING':status=f'보상 지급 중 · {row["reward_paid"]}/{row["reward_total"]}명'
    embed=create_embed('🎉 '+row['title'],row['description'],discord.Colour(0xD4AF37))
    embed.add_field(name='보상 종류',value=row['reward_type'],inline=True)
    embed.add_field(name='보상 이름',value=row['reward_name'],inline=True)
    embed.add_field(name='기한',value=f'<t:{row["deadline"]}:F> · <t:{row["deadline"]}:R>',inline=False)
    embed.add_field(name='참가 인원',value=f'{row["participants"]:,}명',inline=True)
    embed.add_field(name='상태',value=status,inline=True)
    if row.get('reward_error'):embed.add_field(name='보상 안내',value='일부 보상을 지급하지 못했습니다. 관리자가 보상 설정과 지급 대상의 계정·역할 상태를 확인해주세요.',inline=False)
    embed.set_footer(text=f'Nexus | 이벤트 #{row["id"]}')
    return embed


class EventModal(discord.ui.Modal):
    """제목·설명·보상 종류·이름·기한 다섯 항목을 입력받는다."""

    def __init__(self,cog,row=None):
        """기존 이벤트 수정이면 저장된 내용을 기본값으로 채운다."""
        super().__init__(title='이벤트 수정' if row else '이벤트 생성')
        self.cog,self.row=cog,row
        self.title_input=discord.ui.TextInput(label='제목',max_length=180,default=row['title'] if row else None)
        self.description_input=discord.ui.TextInput(label='설명',style=discord.TextStyle.paragraph,max_length=3000,default=row['description'] if row else None)
        self.reward_type=discord.ui.TextInput(label='보상 종류',max_length=80,placeholder='예: Nex, 역할, 칭호',default=row['reward_type'] if row else None)
        self.reward_name=discord.ui.TextInput(label='보상 이름 / Nex 금액 / 역할 ID',max_length=150,placeholder='Nex: 1000 / 역할: ID 숫자 / 칭호: 새 이름도 가능',default=row['reward_name'] if row else None)
        self.deadline=discord.ui.TextInput(label='기한 (한국 시간 YYYY-MM-DD HH:MM)',max_length=16,placeholder='2026-12-25 22:00',default=datetime.fromtimestamp(row['deadline'],KST).strftime('%Y-%m-%d %H:%M') if row else None)
        for item in (self.title_input,self.description_input,self.reward_type,self.reward_name,self.deadline):self.add_item(item)

    async def on_submit(self,interaction):
        """최종 관리자 권한을 확인하고 저장 후 같은 이벤트 메시지를 게시·수정한다."""
        self.cog.require_staff(interaction)
        values=event_values(str(self.title_input),str(self.description_input),str(self.reward_type),str(self.reward_name),str(self.deadline))
        self.cog.channel()
        self.cog.reward_plan(values)
        await interaction.response.defer(ephemeral=True)
        async with self.cog.lock:
            async with self.cog.economy.lock:
                row=self.cog.service.edit(self.row['id'],interaction.user.id,self.row['revision'],values) if self.row else self.cog.service.create(interaction.user.id,interaction.guild_id,self.cog.channel().id,interaction.id,values)
            try:await self.cog.refresh(row['id']);text=f'이벤트 #{row["id"]}를 '+('수정했습니다.' if self.row else '게시했습니다.')
            except discord.HTTPException:
                LOGGER.exception('이벤트 게시 대기');text=f'이벤트 #{row["id"]}를 저장했습니다. 게시를 다시 시도하고 있습니다.'
        await interaction.followup.send(text,ephemeral=True)

    async def on_error(self,interaction,error):
        """입력·권한·기한 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class EventActionConfirm(discord.ui.View):
    """본인 참가 취소 또는 관리자 삭제를 명시적으로 확인한다."""

    def __init__(self,cog,user,event,revision,delete=False):
        """확인 대상과 판본을 고정해 오래된 확인창의 중복 처리를 차단한다."""
        super().__init__(timeout=120)
        self.cog,self.user,self.event,self.revision,self.delete=cog,user,event,revision,delete
        self.done=False

    @discord.ui.button(label='확인',style=discord.ButtonStyle.danger)
    async def confirm(self,interaction:discord.Interaction,button:discord.ui.Button):
        """확인한 사용자만 취소·삭제를 처리하고 공개 참가 인원을 갱신한다."""
        try:
            self.cog.require(interaction)
            if interaction.user.id!=self.user:raise ValueError('본인의 확인창에서 이용해주세요.')
            if self.delete:self.cog.require_staff(interaction)
            await interaction.response.defer()
            async with self.cog.lock:
                if self.done:raise ValueError('이미 처리된 확인창입니다.')
                async with self.cog.economy.lock:
                    if self.delete:self.cog.service.delete(self.event,self.user,self.revision)
                    else:self.cog.service.withdraw(self.event,self.user,self.revision)
                self.done=True
                try:await self.cog.refresh(self.event)
                except discord.HTTPException:LOGGER.exception('이벤트 화면 갱신 대기')
            await interaction.edit_original_response(embed=create_embed('이벤트 삭제 완료' if self.delete else '참가 취소 완료',
                '이벤트를 삭제 처리했습니다.' if self.delete else '이 이벤트에 불참으로 처리했습니다.'),view=None)
            self.stop()
        except Exception as error:await self.cog.error(interaction,error)

    @discord.ui.button(label='돌아가기',style=discord.ButtonStyle.secondary)
    async def back(self,interaction:discord.Interaction,button:discord.ui.Button):
        """참가·이벤트 상태를 바꾸지 않고 확인창만 닫는다."""
        if interaction.user.id!=self.user:
            await interaction.response.send_message('본인의 확인창에서 이용해주세요.',ephemeral=True);return
        self.done=True;self.stop()
        await interaction.response.edit_message(embed=create_embed('변경하지 않았습니다.','기존 참가·이벤트 상태를 유지합니다.'),view=None)


class EventJoin(discord.ui.DynamicItem[discord.ui.Button],template=r'nexus:event:join:(?P<ident>[0-9]+)'):
    """재시작 후에도 같은 이벤트 번호를 사용하는 영구 참가 버튼."""

    def __init__(self,ident,disabled=False):
        """공개 참가 버튼의 상태를 지정한다."""
        super().__init__(discord.ui.Button(label='참가',style=discord.ButtonStyle.success,custom_id=f'nexus:event:join:{ident}',disabled=disabled));self.ident=ident

    @classmethod
    async def from_custom_id(cls,interaction,item,match):
        """기존 이벤트 메시지에서 고유 번호를 복원한다."""
        return cls(int(match['ident']))

    async def callback(self,interaction):
        """미참가자는 참가, 기존 참가자는 비공개 취소 확인창을 표시한다."""
        cog=interaction.client.get_cog('Events')
        if cog is None:return
        try:
            cog.require(interaction);await interaction.response.defer(ephemeral=True)
            async with cog.lock:
                async with cog.economy.lock:joined,revision=cog.service.join_or_confirm(self.ident,interaction.user.id,interaction.guild_id)
                if joined:
                    try:await cog.refresh(self.ident)
                    except discord.HTTPException:LOGGER.exception('이벤트 참가 인원 갱신 대기')
            if joined:await interaction.followup.send(embed=create_embed('참가 완료','이벤트에 참가했습니다. 다시 참가 버튼을 누르면 취소를 확인할 수 있습니다.'),ephemeral=True)
            else:await interaction.followup.send(embed=create_embed('참가를 취소하시겠습니까?','확인을 누르면 불참으로 처리됩니다. 돌아가기를 누르면 참가 상태를 유지합니다.'),
                view=EventActionConfirm(cog,interaction.user.id,self.ident,revision),ephemeral=True)
        except Exception as error:await cog.error(interaction,error)


def event_view(row):
    """행사 기한과 저장된 상태에 맞게 참가 버튼 하나를 배치한다."""
    view=discord.ui.View(timeout=None);view.add_item(EventJoin(row['id'],row['status']!='OPEN' or row['deadline']<=time.time()));return view


class Events(commands.Cog):
    """관리 채널의 명령과 이벤트 채널의 참가 UI를 분리한다."""

    events=app_commands.Group(name='이벤트',description='관리자 비정기 이벤트를 생성·수정·삭제합니다.',guild_only=True)

    def __init__(self,bot):
        """기존 공통 DB와 경제 잠금을 재사용한다."""
        self.bot=bot;self.service=EventService(db);self.lock=asyncio.Lock()

    @property
    def economy(self):
        """현재 경제 Cog를 조회한다."""
        return self.bot.get_cog('Economy')

    def require(self,interaction):
        """이벤트 참가를 지정 서버의 실제 사용자에게만 허용한다."""
        self.economy.require_guild(interaction)

    def require_staff(self,interaction):
        """관리자와 관리 명령 채널을 동시에 검사한다."""
        require_admin(interaction,self.bot.public_config,self.bot.target_guild.id)

    def channel(self):
        """설정된 이벤트 게시 채널을 실제 서버 캐시에서 찾는다."""
        guild=self.bot.get_guild(self.bot.target_guild.id)
        channel=guild.get_channel(int(self.bot.public_config.get('EVENT_CHANNEL_ID') or 1580956881248067636)) if guild else None
        if not isinstance(channel,discord.TextChannel):raise ValueError('이벤트 게시 채널의 ID와 텍스트 채널 종류를 확인해주세요.')
        if guild.me is None:raise ValueError('봇의 서버 멤버 정보를 확인하지 못했습니다. 잠시 후 다시 실행해주세요.')
        permissions=channel.permissions_for(guild.me)
        if not all(getattr(permissions,name) for name in ('view_channel','send_messages','embed_links','read_message_history')):
            raise ValueError('이벤트 채널에서 봇의 채널 보기·메시지 전송·Embed·기록 읽기 권한을 확인해주세요.')
        return channel

    async def cog_load(self):
        """이전 메시지의 영구 참가 버튼을 연결한다."""
        self.bot.add_dynamic_items(EventJoin)
        if self.bot.is_ready() and not self.worker.is_running():self.worker.start()

    def cog_unload(self):
        """기한 갱신과 참가 처리기를 종료한다."""
        self.worker.cancel();self.bot.remove_dynamic_items(EventJoin)

    @commands.Cog.listener()
    async def on_ready(self):
        """재시작 때 미완료 게시와 지난 기한의 처리를 재개한다."""
        if not self.worker.is_running():self.worker.start()

    @events.command(name='생성',description='입력창으로 비정기 이벤트를 만들어 이벤트 채널에 게시합니다.')
    async def create(self,interaction:discord.Interaction):
        """관리 채널에서 다섯 항목의 생성 모달을 연다."""
        self.require_staff(interaction);await interaction.response.send_modal(EventModal(self))

    @events.command(name='수정',description='이벤트 번호로 기존 행사 내용을 수정합니다. 참가자는 유지됩니다.')
    async def edit(self,interaction:discord.Interaction,이벤트번호:app_commands.Range[int,1]):
        """현재 이벤트의 내용을 채운 수정 모달을 연다."""
        self.require_staff(interaction);row=self.service.get(이벤트번호)
        if row['guild_id']!=interaction.guild_id or row['status']=='DELETED':raise ValueError('수정할 수 없는 이벤트입니다.')
        await interaction.response.send_modal(EventModal(self,row))

    @events.command(name='삭제',description='확인 후 이벤트 게시물을 삭제하고 참가 접수를 종료합니다.')
    async def delete(self,interaction:discord.Interaction,이벤트번호:app_commands.Range[int,1]):
        """삭제 대상과 참가 기록 보존을 안내하고 확인 버튼을 표시한다."""
        self.require_staff(interaction);row=self.service.get(이벤트번호)
        if row['guild_id']!=interaction.guild_id or row['status']=='DELETED':raise ValueError('삭제할 수 없는 이벤트입니다.')
        await interaction.response.send_message(embed=create_embed('이벤트 삭제 확인',f'**{row["title"]}**\n게시물을 삭제하고 참가 접수를 종료합니다. 참가 기록은 보관합니다.'),
            view=EventActionConfirm(self,interaction.user.id,row['id'],row['revision'],delete=True),ephemeral=True)

    async def refresh(self,ident):
        """게시 실패를 복구하며 같은 행사 메시지만 수정하고 수정 대기 판본을 완료한다."""
        row=self.service.get(ident);guild=self.bot.get_guild(row['guild_id']);channel=guild.get_channel(row['channel_id']) if guild else None
        if channel is None:raise ValueError('이벤트 채널을 찾을 수 없습니다.')
        message=None
        if row['status']=='DELETED':
            if row['message_id']:
                try:await channel.get_partial_message(row['message_id']).delete()
                except discord.NotFound:pass
        else:
            if row['message_id']:
                try:message=await channel.get_partial_message(row['message_id']).edit(embed=event_embed(row),view=event_view(row),allowed_mentions=discord.AllowedMentions.none())
                except discord.NotFound:pass
            if message is None:
                async for candidate in channel.history(limit=100):
                    if candidate.author.id==self.bot.user.id and any(embed.footer.text==f'Nexus | 이벤트 #{ident}' for embed in candidate.embeds):message=candidate;break
                if message:message=await message.edit(embed=event_embed(row),view=event_view(row),allowed_mentions=discord.AllowedMentions.none())
                else:message=await channel.send(embed=event_embed(row),view=event_view(row),allowed_mentions=discord.AllowedMentions.none())
                async with self.economy.lock:
                    with transaction(db) as cursor:cursor.execute('UPDATE irregular_events SET message_id=? WHERE id=?',(message.id,ident))
        async with self.economy.lock:
            with transaction(db) as cursor:cursor.execute('UPDATE irregular_events SET dirty=0 WHERE id=? AND render_revision=?',(ident,row['render_revision']))

    def reward_plan(self,row):
        """기존 상점의 안전한 역할 검사와 등록된 아이템 정의를 재사용한다."""
        guild=self.bot.get_guild(self.bot.target_guild.id)
        return resolve_reward(db,row,guild,RolePurchaseService(SimpleNamespace(bot=self.bot),db))

    async def settle(self,ident,now):
        """참가자 보상을 개별 복구하며 메시지 갱신 실패와 지급 처리를 분리한다."""
        try:
            async with self.economy.lock:
                saved=db.execute('SELECT plan FROM irregular_event_settlements WHERE event_id=?',(ident,)).fetchone()
                plan=json.loads(saved[0]) if saved and saved[0] else self.reward_plan(self.service.get(ident))
                plan=self.service.prepare_rewards(ident,plan)
                users=[r[0] for r in db.execute('SELECT user_id FROM irregular_event_rewards WHERE event_id=? AND paid_at IS NULL AND retry_at<=? LIMIT 50',(ident,now))]
            for user in users:
                try:
                    if plan['kind']=='role':
                        guild=self.bot.get_guild(self.bot.target_guild.id)
                        role=RolePurchaseService(SimpleNamespace(bot=self.bot),db).sale_role(guild,plan['role_id'])
                        member=await guild.fetch_member(user)
                        if role not in member.roles:await member.add_roles(role,reason=f'이벤트 #{ident} 참가 보상')
                    async with self.economy.lock:self.service.pay(ident,user,plan,now,ContentService(db) if plan['kind']=='item' else None)
                except Exception as error:
                    LOGGER.exception('이벤트 #%s 보상 지급 대기 · 사용자 %s',ident,user)
                    async with self.economy.lock:self.service.reward_error(ident,str(error),now,user)
            async with self.economy.lock:self.service.finish_rewards(ident)
        except Exception as error:
            LOGGER.exception('이벤트 #%s 보상 설정 확인 필요',ident)
            async with self.economy.lock:self.service.reward_error(ident,str(error),now)

    @tasks.loop(seconds=10)
    async def worker(self):
        """기한 만료·게시/수정 실패만 소량 복구한다."""
        try:
            async with self.lock:
                now=int(time.time())
                async with self.economy.lock:
                    self.service.pending(self.bot.target_guild.id,now)
                    rewards=self.service.reward_due(self.bot.target_guild.id,now)
                for ident in rewards:await self.settle(ident,now)
                async with self.economy.lock:ids=self.service.pending(self.bot.target_guild.id,now)
                for ident in ids:
                    try:await self.refresh(ident)
                    except Exception:
                        LOGGER.exception('이벤트 화면 복구 대기')
                        async with self.economy.lock:
                            with transaction(db) as cursor:cursor.execute('UPDATE irregular_events SET retry_at=? WHERE id=?',(int(time.time())+30,ident))
        except Exception:LOGGER.exception('이벤트 기한 처리 실패')

    async def cog_app_command_error(self,interaction,error):
        """슬래시 명령의 오류를 공통 개인 안내로 전달한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        await self.error(interaction,getattr(error,'original',error))

    async def error(self,interaction,error):
        """이벤트 오류가 다른 사용자에게 노출되지 않도록 안내한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        await self.economy.cog_app_command_error(interaction,error)


async def setup(bot):
    """공식 명령 동기화 전에 이벤트 Cog를 준비한다."""
    await bot.add_cog(Events(bot))
