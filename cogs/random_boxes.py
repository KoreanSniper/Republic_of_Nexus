"""유효 채팅으로 공개 랜덤박스를 만들고 선착순 버튼과 결과 공지를 유지한다."""

import asyncio
import logging
import time

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.embed import create_embed
from util.moderation import transaction
from util.random_boxes import RandomBoxService,configuration

LOGGER=logging.getLogger(__name__)


def box_embed(row):
    """등급과 보상 범위를 표시하고 받은 박스의 버튼 상태를 설명한다."""
    if row['status']=='claimed':
        name=discord.utils.escape_markdown(discord.utils.escape_mentions(row['claimed_name']))
        text=f"**{name}** 님이 **{row['amount']} Nex**를 획득하였습니다."
    elif row['status']=='cancelled':text='유효 메시지 집계가 조정되어 이 랜덤박스는 종료되었습니다.'
    else:text=f"가장 먼저 **받기** 버튼을 누른 분에게 **{row['minimum']}~{row['maximum']} Nex**를 드립니다!\nNex 계좌가 있어야 받을 수 있습니다."
    embed=create_embed(f"🎁 {row['grade_name']} 랜덤박스",text,discord.Colour(row['color']))
    embed.set_footer(text=f"Nexus | 랜덤박스 #{row['id']}")
    return embed


class BoxButton(discord.ui.DynamicItem[discord.ui.Button],template=r'nexus:random-box:(?P<ident>[a-f0-9]{32})'):
    """재시작 뒤에도 박스 ID로 선착순 지급을 연결하는 영구 버튼이다."""

    def __init__(self,ident,disabled=False):
        """아직 수령되지 않은 박스에서만 받기 버튼을 활성화한다."""
        self.ident=ident
        super().__init__(discord.ui.Button(label='받기',emoji='🎁',style=discord.ButtonStyle.success,
            custom_id=f'nexus:random-box:{ident}',disabled=disabled))

    @classmethod
    async def from_custom_id(cls,interaction,item,match):
        """클라이언트의 표시 금액을 믿지 않고 작업 ID만 복원한다."""
        return cls(match['ident'])

    async def callback(self,interaction):
        """동시 클릭을 공통 경제 잠금과 DB의 한 번 지급 처리기로 전달한다."""
        cog=interaction.client.get_cog('RandomBoxes')
        if cog is None:
            await interaction.response.send_message('랜덤박스를 준비 중입니다. 잠시 후 다시 이용해주세요.',ephemeral=True)
            return
        try:await cog.claim(interaction,self.ident)
        except Exception as error:await cog.bot.get_cog('Economy').cog_app_command_error(interaction,error)


def box_view(row):
    """이미 지급되거나 취소된 박스는 비활성 버튼으로 표시한다."""
    view=discord.ui.View(timeout=None);view.add_item(BoxButton(row['id'],row['status'] not in ('pending','open')))
    return view


class RandomBoxes(commands.Cog):
    """채널별 집계·도배 철회·메시지 전송 대기열·수령 결과를 관리한다."""

    def __init__(self,bot):
        """설정과 기존 DB를 연결하고 전송 작업의 중복 실행을 막는다."""
        self.bot=bot;self.service=RandomBoxService(db);self.config=configuration()
        self.delivery=asyncio.Lock();self.channel_cache={};self.error=None

    async def cog_load(self):
        """기존 메시지의 받기 버튼을 새 메시지 없이 복원한다."""
        self.bot.add_dynamic_items(BoxButton)

    def cog_unload(self):
        """저장된 진행 상태는 남기고 반복 작업과 버튼 처리기만 해제한다."""
        self.worker.cancel();self.bot.remove_dynamic_items(BoxButton)

    def allowed(self,channel):
        """관리 전용·읽기 전용·공지/포럼/스레드를 제외한 일반 채팅을 판별한다."""
        if not isinstance(channel,discord.TextChannel) or channel.guild.id!=self.bot.target_guild.id or channel.is_news():return False
        if str(channel.id) in {str(ident) for ident in self.config['excluded_channel_ids']}:return False
        cached=self.channel_cache.get(channel.id)
        if cached and cached[0]>time.monotonic():return cached[1]
        admins={int(ident) for ident in self.bot.public_config.get('TICKET_ADMIN_ROLE_IDS',[]) if str(ident).isdigit()}
        allowed=False
        for role in channel.guild.roles:
            if role.managed or role.id in admins or any(getattr(role.permissions,key) for key in ('administrator','manage_channels','manage_messages')):continue
            permissions=channel.permissions_for(role)
            if permissions.view_channel and permissions.send_messages:allowed=True;break
        self.channel_cache[channel.id]=(time.monotonic()+30,allowed)
        return allowed

    def record_message(self,message,detection,new=True):
        """채팅 관리가 감지한 도배 증거 전체를 차감하며 수정은 새 메시지로 세지 않는다."""
        eligible=self.config['enabled'] and new and self.allowed(message.channel) and not message.is_system()
        evidence=[item['message_id'] for item in detection['evidence']] if detection else []
        if not eligible and not evidence and new:return
        self.service.observe(message.id,message.guild.id,message.channel.id,int(time.time()),self.config['settle_delay_seconds'],eligible,evidence)

    async def claim(self,interaction,ident):
        """첫 번째 유효 수령자에게만 지급하고 결과를 원래 채널에 공지한다."""
        if interaction.guild_id!=self.bot.target_guild.id or not isinstance(interaction.user,discord.Member) or interaction.user.bot:
            raise ValueError('지정 서버에서 이용해주세요.')
        if not self.allowed(interaction.channel):raise ValueError('현재 랜덤박스를 받을 수 있는 채팅 채널이 아닙니다.')
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.bot.get_cog('Economy').lock:
            row=self.service.get(ident)
            if row['message_id']!=interaction.message.id:raise ValueError('현재 랜덤박스 메시지의 받기 버튼을 이용해주세요.')
            row=self.service.claim(ident,interaction.guild_id,interaction.channel_id,interaction.user.id,interaction.user.display_name,int(time.time()))
        await interaction.followup.send(f"{row['amount']} Nex를 획득하였습니다!",ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
        await self.flush()

    async def find_delivery(self,channel,marker):
        """전송 후 저장 직전 중단된 경우 최근 메시지의 고유 표시로 중복 전송을 막는다."""
        async for message in channel.history(limit=100):
            if message.author.id==self.bot.user.id and any((embed.footer.text or '')==marker for embed in message.embeds):return message
        return None

    async def publish(self,row,channel):
        """박스를 한 번 게시하고 도배 철회와 전송이 겹치면 종료 상태를 반영한다."""
        marker=f"Nexus | 랜덤박스 #{row['id']}"
        message=await self.find_delivery(channel,marker) if row['publish_started'] else None
        if message is None:
            with transaction(db) as cursor:cursor.execute('UPDATE random_boxes SET publish_started=? WHERE id=?',(int(time.time()),row['id']))
            message=await channel.send(embed=box_embed(row),view=box_view(row),allowed_mentions=discord.AllowedMentions.none())
        with transaction(db) as cursor:
            cursor.execute("UPDATE random_boxes SET status='open',message_id=?,retry_at=0,error=NULL WHERE id=? AND status='pending'",(message.id,row['id']))
            cursor.execute('UPDATE random_boxes SET message_id=? WHERE id=? AND message_id IS NULL',(message.id,row['id']))

    async def announce(self,row,channel):
        """지급된 보상을 다시 지급하지 않고 공개 획득 문장만 전송·재시도한다."""
        marker=f"Nexus | 랜덤박스 획득 #{row['id']}"
        existing=await self.find_delivery(channel,marker) if row['announcement_started'] else None
        if existing is None:
            with transaction(db) as cursor:cursor.execute('UPDATE random_boxes SET announcement_started=? WHERE id=?',(int(time.time()),row['id']))
            name=discord.utils.escape_markdown(discord.utils.escape_mentions(row['claimed_name']))
            sentence=f"{name}이 {row['amount']}Nex를 획득하였습니다."
            embed=create_embed('🎉 랜덤박스 획득',sentence,discord.Colour(row['color']));embed.set_footer(text=marker)
            await channel.send(embed=embed,allowed_mentions=discord.AllowedMentions.none())
        with transaction(db) as cursor:cursor.execute('UPDATE random_boxes SET announcement_sent=1,error=NULL WHERE id=?',(row['id'],))

    async def flush(self):
        """전송 대기 중인 소수의 박스만 처리하고 실패 시 30초 뒤 재시도한다."""
        async with self.delivery:
            rows=db.execute("""SELECT * FROM random_boxes WHERE retry_at<=? AND (status='pending' OR needs_update=1
                OR (status='claimed' AND announcement_sent=0)) ORDER BY created_at,id LIMIT 20""",(int(time.time()),)).fetchall()
            for original in rows:
                row=dict(original);channel=self.bot.get_channel(row['channel_id'])
                try:
                    if not self.allowed(channel):raise ValueError('현재 읽기 전용이거나 사용할 수 없는 채널입니다.')
                    if row['status']=='pending':await self.publish(row,channel)
                    else:
                        if row['status']=='claimed' and not row['announcement_sent']:await self.announce(row,channel)
                        if row['needs_update']:
                            if row['message_id']:
                                try:await channel.get_partial_message(row['message_id']).edit(embed=box_embed(row),view=box_view(row),allowed_mentions=discord.AllowedMentions.none())
                                except discord.NotFound:pass
                            with transaction(db) as cursor:cursor.execute('UPDATE random_boxes SET needs_update=0,error=NULL WHERE id=?',(row['id'],))
                except Exception as error:
                    message=str(error) if isinstance(error,ValueError) else type(error).__name__
                    with transaction(db) as cursor:cursor.execute('UPDATE random_boxes SET retry_at=?,error=? WHERE id=?',(int(time.time())+30,message[:300],row['id']))
                    if row['error']!=message:LOGGER.warning('랜덤박스 전송 보류 · %s · %s',row['id'],message)

    @commands.Cog.listener()
    async def on_ready(self):
        """준비 이후 하나의 집계 작업자만 실행한다."""
        if not self.worker.is_running():self.worker.start()

    @commands.Cog.listener()
    async def on_raw_message_delete(self,payload):
        """수령 전 삭제된 박스는 같은 보상을 유지한 채 다시 게시한다."""
        if payload.guild_id!=self.bot.target_guild.id:return
        with transaction(db) as cursor:
            cursor.execute("UPDATE random_boxes SET status='pending',message_id=NULL,publish_started=NULL,retry_at=0 WHERE message_id=? AND status='open'",(payload.message_id,))

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self,payload):
        """일괄 청소로 삭제된 미수령 박스도 기존 지급 ID를 유지한다."""
        if payload.guild_id!=self.bot.target_guild.id:return
        with transaction(db) as cursor:
            cursor.executemany("UPDATE random_boxes SET status='pending',message_id=NULL,publish_started=NULL,retry_at=0 WHERE message_id=? AND status='open'",[(ident,) for ident in payload.message_ids])

    @commands.Cog.listener()
    async def on_guild_channel_update(self,before,after):
        """읽기 전용 전환은 다음 메시지부터 최신 권한으로 판단한다."""
        self.channel_cache.pop(after.id,None)

    @commands.Cog.listener()
    async def on_guild_role_update(self,before,after):
        """일반 역할의 작성 권한이 바뀌면 채널 판별 결과를 다시 계산한다."""
        self.channel_cache.clear()

    @tasks.loop(seconds=5)
    async def worker(self):
        """도배 검사가 끝난 뒤 집계를 확정하고 미전송 메시지를 복구한다."""
        try:
            config=configuration();self.config=config;self.channel_cache.clear()
            moderation=self.bot.get_cog('Moderation')
            if moderation:
                async with moderation.lock:self.service.settle(int(time.time()),config)
            await self.flush();self.error=None
        except Exception as error:
            signature=(type(error).__name__,str(error))
            if signature!=self.error:LOGGER.exception('랜덤박스 처리 오류');self.error=signature


async def setup(bot):
    """새 명령 없이 채팅 기반 랜덤박스 Cog를 연결한다."""
    await bot.add_cog(RandomBoxes(bot))
