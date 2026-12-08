"""공식 선거 정보 화면에서 광고를 관리하고 공개 채팅·음성 게시판에 송출한다."""

import asyncio
from datetime import datetime,timezone
import json
import logging
import time

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.embed import create_embed
from util.election_schedule import load_elections
from util.election_advertising import (ROOT,migrate_advertising,own_ticket,save_profile,introduce_once,
    reserve_ad,charge_ad,queue_chat_ads,ordinary_messages,ordinary_key,campaign_open,image_value)
from util.economy import move_money
from util.moderation import transaction,audit_change

LOGGER=logging.getLogger(__name__)


def attach_ad_image(embed,payload,files):
    """검사된 공개 이미지 주소나 파일을 첨부하며 호출자가 파일 수명을 관리하게 한다."""
    value=image_value(payload.get('image'))
    if not value:
        return
    if value.startswith('https://'):
        embed.set_image(url=value)
        return
    path=(ROOT/value).resolve()
    if not path.is_file():
        raise ValueError('광고 이미지 파일이 없습니다. 공개 설정의 경로를 확인하세요.')
    name='election-ad'+path.suffix.lower()
    files.append(discord.File(path,filename=name))
    embed.set_image(url=f'attachment://{name}')


class CampaignProfileModal(discord.ui.Modal,title='후보 홍보 설정'):
    """공약과 구분되는 홍보 문구와 이미지 주소를 저장한다."""

    def __init__(self,cog,cycle):
        """현재 선거의 후보 조 홍보 문구·이미지 입력란을 만든다."""
        super().__init__()
        self.cog,self.cycle=cog,cycle
        self.message=discord.ui.TextInput(label='홍보 문구',style=discord.TextStyle.paragraph,max_length=1000)
        self.image=discord.ui.TextInput(label='홍보 이미지 HTTPS 주소 (선택)',required=False,max_length=1000)
        self.add_item(self.message)
        self.add_item(self.image)

    async def on_submit(self,interaction):
        """현재 시민·후보 권한을 재검사하고 홍보 원문만 저장한다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.citizen(interaction.user.id)
        image=str(self.image).strip()
        if image and not image.startswith('https://'):
            raise ValueError('이 화면에는 HTTPS 이미지 주소를 입력하세요. 로컬 파일은 공개 설정에서 지정하세요.')
        async with self.cog.lock:
            save_profile(db,interaction.user.id,self.cycle,str(self.message),image,int(time.time()))
        await interaction.followup.send('후보 홍보 문구와 이미지를 저장했습니다. 공약 수정 횟수와는 별개입니다.',ephemeral=True)

    async def on_error(self,interaction,error):
        """입력 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class VoiceAdModal(discord.ui.Modal,title='유료 음성 광고 신청'):
    """결제 전 광고 문구와 정수 이용 시간을 받는다."""

    def __init__(self,cog,cycle):
        """가격을 임의로 입력받지 않고 설정 요율로 확인 화면을 만든다."""
        super().__init__()
        self.cog,self.cycle=cog,cycle
        self.label=discord.ui.TextInput(label='광고 문구',max_length=60)
        self.hours=discord.ui.TextInput(label='광고 시간 (정수, 시간 단위)',max_length=8)
        self.add_item(self.label)
        self.add_item(self.hours)

    async def on_submit(self,interaction):
        """실제 결제 전 가격·이용 시간·선거운동 종료를 확인하게 한다."""
        self.cog.require(interaction)
        text=str(self.hours).strip()
        if not text.isascii() or not text.isdigit() or int(text)<1:
            raise ValueError('이용 시간은 1시간 이상의 정수로 입력하세요.')
        hours=int(text)
        config=self.cog.config()
        row=own_ticket(db.cursor(),interaction.user.id,self.cycle,int(time.time()))
        if int(time.time())+hours*3600>row['campaign_end']:
            raise ValueError('광고 시간이 선거운동 종료를 넘습니다.')
        label=str(self.label).strip()
        price=hours*config['advertising']['voice_price_per_hour']
        key=f'ad-confirm:{interaction.id}'
        async with self.cog.lock:
            with transaction(db) as cursor:
                cursor.execute('INSERT OR IGNORE INTO election_ad_drafts VALUES (?,?,?,?,?,?,?)',
                    (key,interaction.user.id,self.cycle,label,hours,price,int(time.time())))
        view=self.cog.confirm_view(interaction.user.id,self.cycle,label,hours,key,price)
        await interaction.response.send_message(embed=create_embed('📢 음성 광고 결제 확인',
            f'광고 문구: {discord.utils.escape_mentions(discord.utils.escape_markdown(label))}\n{hours}시간 · **{price:,} Nex**\n'
            '시민에게 보이며 연결할 수 없는 음성 게시판입니다.\n채널 준비 후 선불 소각하며 운동 종료 이후에는 운영하지 않습니다.'),view=view,ephemeral=True)

    async def on_error(self,interaction,error):
        """신청 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class VoiceAdConfirmation(discord.ui.View):
    """같은 확인 화면의 중복 요청을 하나의 광고 예약에 연결한다."""

    def __init__(self,cog,user,cycle,label,hours,key,price):
        """미결제 확인 값만 보관하며 실제 예약 이후 상태는 DB에 저장한다."""
        super().__init__(timeout=None)
        self.cog,self.user,self.cycle,self.label,self.hours,self.key,self.price=cog,user,cycle,label,hours,key,price
        self.confirm.custom_id=f'nexus:voice-ad-confirm:{key.split(":")[-1]}'

    @discord.ui.button(label='광고 신청 확인',style=discord.ButtonStyle.danger)
    async def confirm(self,interaction,button):
        """요청자·잔액·마감·요율을 재검사하고 채널 준비와 실제 결제를 진행한다."""
        self.cog.require(interaction)
        if interaction.user.id!=self.user:
            raise ValueError('본인의 광고 신청만 확인할 수 있습니다.')
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.citizen(self.user)
        config=self.cog.config()
        if self.hours*config['advertising']['voice_price_per_hour']!=self.price:
            raise ValueError('확인 화면 이후 요율이 바뀌었습니다. 새로 신청하세요.')
        async with self.cog.lock:
            ident=reserve_ad(db,self.user,self.cycle,self.label,self.hours,self.key,int(time.time()),config)
        await self.cog.provision()
        row=db.execute('SELECT * FROM election_voice_ads WHERE id=?',(ident,)).fetchone()
        message=f'광고 #{ident} · {row["status"]}'
        message+=f'\n{row["price"]:,} Nex 선불 결제를 기록했습니다.' if row['paid_at'] else '\n아직 결제되지 않았습니다. 채널 준비·권한 상태를 확인합니다.'
        if row['error']:
            message+='\n'+row['error']
        await interaction.followup.send(message,ephemeral=True)

    async def on_error(self,interaction,error,item):
        """결제 확인 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class CampaignAdView(discord.ui.View):
    """이미 전송한 선거 정보에서도 후보 홍보 관리 버튼을 사용할 수 있게 한다."""

    def __init__(self,cog,cycle):
        """후보 조를 조작 시점에 검사하는 선거 주기별 영구 버튼을 등록한다."""
        super().__init__(timeout=None)
        self.cog,self.cycle=cog,cycle
        for key,label,callback in (('profile','후보 홍보 설정',self.profile),('voice','음성 광고 신청',self.voice),('intro','무료 후보 소개',self.intro)):
            button=discord.ui.Button(label=label,style=discord.ButtonStyle.secondary,custom_id=f'nexus:campaign-ad:{cycle}:{key}')
            button.callback=callback
            self.add_item(button)

    async def profile(self,interaction):
        """공식 운동 중 본인 후보 조의 홍보 설정 창을 연다."""
        self.cog.require(interaction)
        own_ticket(db.cursor(),interaction.user.id,self.cycle,int(time.time()))
        await interaction.response.send_modal(CampaignProfileModal(self.cog,self.cycle))

    async def voice(self,interaction):
        """공식 운동 중 본인 후보 조의 유료 게시판 신청 창을 연다."""
        self.cog.require(interaction)
        own_ticket(db.cursor(),interaction.user.id,self.cycle,int(time.time()))
        await interaction.response.send_modal(VoiceAdModal(self.cog,self.cycle))

    async def intro(self,interaction):
        """실제 시민권을 검사하고 후보 조당 무료 국가 뉴스 소개를 한 번 예약한다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.citizen(interaction.user.id)
        async with self.cog.lock:
            created=introduce_once(db,interaction.user.id,self.cycle,int(time.time()),self.cog.config())
        await interaction.followup.send('무료 후보 소개를 국가 뉴스에 예약했습니다.' if created else '이 후보 조는 이미 무료 소개를 신청했습니다.',ephemeral=True)

    async def on_error(self,interaction,error,item):
        """홍보 권한 오류를 기존 비공개 안내로 전달한다."""
        await self.cog.error(interaction,error)


class ElectionAdvertising(commands.Cog):
    """광고 결제 원장과 Discord 생성·삭제·전송의 재시도를 분리한다."""

    def __init__(self,bot):
        """DB 잠금과 채널/메시지 전송 잠금을 분리한다."""
        self.bot,self.lock=bot,bot.get_cog('Economy').lock
        self.delivery_lock=asyncio.Lock()
        self.views={}
        self.next_boundary=None
        self.enabled=False

    def config(self):
        """공개 선거 광고 설정을 다시 읽는다."""
        return load_elections()

    def require(self,interaction):
        """단일 지정 서버에서만 광고 관리가 가능하게 한다."""
        self.bot.get_cog('Economy').require_guild(interaction)

    async def citizen(self,user):
        """기존 시민권·계좌·현재 역할 확인을 재사용한다."""
        return await self.bot.get_cog('Parties').citizen(user)

    async def error(self,interaction,error):
        """광고 오류를 비공개로 안내한다."""
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    def view(self,cycle):
        """선거 주기별 홍보 버튼을 한 번 등록하고 재사용한다."""
        if cycle not in self.views:
            self.views[cycle]=CampaignAdView(self,cycle)
            self.bot.add_view(self.views[cycle])
        return self.views[cycle]

    async def cog_load(self):
        """기존 DB를 확장하고 재시작 가능한 홍보 관리 버튼을 연결한다."""
        migrate_advertising(db)
        self.enabled=self.config()['enabled']
        for row in db.execute('SELECT DISTINCT cycle_key FROM elections WHERE cycle_key IS NOT NULL').fetchall():
            self.view(row[0])
        for row in db.execute('SELECT * FROM election_ad_drafts').fetchall():
            self.confirm_view(row['user_id'],row['cycle_key'],row['label'],row['hours'],row['request_key'],row['price'])
        self.worker.start()
        self.boundary_worker.start()

    def confirm_view(self,user,cycle,label,hours,key,price):
        """DB에 남긴 광고 확인 화면을 재시작 후 같은 고유 버튼으로 등록한다."""
        ident=('confirmation',key)
        if ident not in self.views:
            self.views[ident]=VoiceAdConfirmation(self,user,cycle,label,hours,key,price)
            self.bot.add_view(self.views[ident])
        return self.views[ident]

    def cog_unload(self):
        """해당 기능의 작업과 View만 종료한다."""
        self.worker.cancel()
        self.boundary_worker.cancel()
        for view in self.views.values():
            view.stop()

    def category(self):
        """설정 광고 카테고리와 채널 관리 권한을 확인한다."""
        guild=self.bot.target_guild
        value=getattr(self.bot,'public_config',{}).get('ELECTION_ADVERTISING_CATEGORY_ID') or self.config()['channels']['advertising_category']
        category=guild.get_channel(int(value)) if value and str(value).isdigit() else None
        if not isinstance(category,discord.CategoryChannel) or category.guild.id!=guild.id:
            raise ValueError('광고 카테고리 ID를 확인하세요.')
        if not guild.me.guild_permissions.manage_channels:
            raise ValueError('봇에 채널 관리 권한이 필요합니다.')
        return category

    def overwrites(self,category,visible):
        """카테고리의 다른 권한을 보존하며 모든 일반 사용자 연결 허용을 차단한다."""
        values=category.overwrites
        for target,overwrite in values.items():
            overwrite.connect=False
            overwrite.view_channel=visible
        default=values.get(category.guild.default_role,discord.PermissionOverwrite())
        default.view_channel=visible
        default.connect=False
        values[category.guild.default_role]=default
        own=values.get(category.guild.me,discord.PermissionOverwrite())
        own.view_channel=True
        own.manage_channels=True
        values[category.guild.me]=own
        return values

    def channel_name(self,row):
        """응답 유실 시 찾을 고유 식별자를 붙인 100자 이내 광고판 이름을 만든다."""
        prefix=''
        if row['candidate_id']:
            candidate=db.execute('SELECT c.*,p.name AS party_name FROM candidates c LEFT JOIN parties p ON p.id=c.party_id WHERE c.id=?',(row['candidate_id'],)).fetchone()
            if candidate:
                member=self.bot.target_guild.get_member(candidate['user_id'])
                name=member.display_name if member else str(candidate['user_id'])
                prefix=f'기호{candidate["candidate_number"]} {candidate["party_name"] or "무소속"} {name} '
        label=' '.join((prefix+(row['label'] or '선거 광고')).split())
        suffix=f' · NXS{row["id"]}'
        return f'📢ㅣ{label}'[:100-len(suffix)]+suffix

    async def prepare_ordinary(self,config):
        """운동 외에는 AD 문구별 일반 광고 예약을 생성하고 운동 중에는 생성하지 않는다."""
        stamp=int(time.time())
        active=db.execute("SELECT 1 FROM elections WHERE review_pending=0 AND campaign_start<=? AND campaign_end>? AND status NOT IN ('runoff','finalized','void','cancelled')",(stamp,stamp)).fetchone()
        if active or not config['enabled']:
            return
        labels=ordinary_messages(config)
        async with self.lock:
            with transaction(db) as cursor:
                for label in labels:
                    key='ordinary:'+ordinary_key(label)
                    old=cursor.execute('SELECT * FROM election_voice_ads WHERE request_key=?',(key,)).fetchone()
                    if old and old['status']=='deleted':
                        cursor.execute("UPDATE election_voice_ads SET status='reserved',channel_id=NULL,next_run=0,error=NULL WHERE id=?",(old['id'],))
                    elif not old:
                        cursor.execute('''INSERT INTO election_voice_ads(cycle_key,starts_at,expires_at,price,status,request_key,
                            ad_kind,label,created_at) VALUES ('ordinary',?,?,0,'reserved',?,'ordinary',?,?)''',
                            (stamp,2**62,key,label,stamp))

    async def provision(self):
        """숨김 채널 준비 후 결제하고 공개하며 응답 유실은 고유 이름으로 재연결한다."""
        async with self.delivery_lock:
            config=self.config()
            if not config['enabled']:
                return
            rows=db.execute("SELECT * FROM election_voice_ads WHERE status IN ('reserved','creating','paid') AND next_run<=? ORDER BY id LIMIT 5",(int(time.time()),)).fetchall()
            for row in rows:
                try:
                    category=self.category()
                    if row['ad_kind']=='campaign':
                        await self.citizen(row['owner_id'])
                        own_ticket(db.cursor(),row['owner_id'],row['cycle_key'],int(time.time()))
                    channel=category.guild.get_channel(row['channel_id']) if row['channel_id'] else None
                    if channel is None:
                        matches=[c for c in category.voice_channels if c.name.endswith(f' · NXS{row["id"]}')]
                        if not matches and row['status'] in ('creating','paid'):
                            channels=await category.guild.fetch_channels()
                            matches=[c for c in channels if isinstance(c,discord.VoiceChannel) and c.category_id==category.id and c.name.endswith(f' · NXS{row["id"]}')]
                        if len(matches)>1:
                            raise ValueError('광고 식별 채널이 중복되어 수동 확인이 필요합니다.')
                        channel=matches[0] if matches else None
                    if channel is None:
                        async with self.lock:
                            with transaction(db) as cursor:
                                cursor.execute("UPDATE election_voice_ads SET status=CASE WHEN status='reserved' THEN 'creating' ELSE status END,category_id=? WHERE id=?",(category.id,row['id']))
                        channel=await category.guild.create_voice_channel(self.channel_name(row),category=category,
                            overwrites=self.overwrites(category,False),reason=f'Nexus 광고 #{row["id"]} 준비')
                    if not isinstance(channel,discord.VoiceChannel) or channel.category_id!=category.id:
                        raise ValueError('등록 광고의 종류·카테고리가 달라 자동 변경하지 않습니다.')
                    async with self.lock:
                        with transaction(db) as cursor:
                            cursor.execute('UPDATE election_voice_ads SET channel_id=?,category_id=? WHERE id=?',(channel.id,category.id,row['id']))
                        if row['ad_kind']=='campaign' and row['paid_at'] is None:
                            charge_ad(db,row['id'],int(time.time()))
                    await channel.edit(overwrites=self.overwrites(category,True),reason=f'Nexus 광고 #{row["id"]} 게시')
                    async with self.lock:
                        with transaction(db) as cursor:
                            cursor.execute("UPDATE election_voice_ads SET status='active',published_at=COALESCE(published_at,?),error=NULL WHERE id=?",(int(time.time()),row['id']))
                except Exception as exc:
                    detail=str(exc)[:300] if isinstance(exc,ValueError) else type(exc).__name__
                    async with self.lock:
                        with transaction(db) as cursor:
                            cursor.execute('UPDATE election_voice_ads SET next_run=?,error=? WHERE id=?',(int(time.time())+120,detail,row['id']))
                    self.bot.get_cog('ElectionRuntime').report(f'voice-ad:{row["id"]}',detail)

    async def cleanup(self):
        """원장에 기록한 광고만 만료·운동 전환·문구 제거 시 정리한다."""
        async with self.delivery_lock:
            stamp=int(time.time())
            config=self.config()
            active=db.execute("SELECT 1 FROM elections WHERE review_pending=0 AND campaign_start<=? AND campaign_end>? AND status NOT IN ('runoff','finalized','void','cancelled')",(stamp,stamp)).fetchone()
            labels=ordinary_messages(config) if config['enabled'] and not active else []
            rows=db.execute("SELECT * FROM election_voice_ads WHERE status NOT IN ('deleted','rejected') AND next_run<=?",(stamp,)).fetchall()
            for row in rows:
                election=db.execute('SELECT * FROM elections WHERE cycle_key=? AND id=(SELECT election_id FROM candidates WHERE id=?)',(row['cycle_key'],row['candidate_id'])).fetchone() if row['candidate_id'] else None
                candidate=db.execute('SELECT is_active FROM candidates WHERE id=?',(row['candidate_id'],)).fetchone() if row['candidate_id'] else None
                expired=not config['enabled'] or (row['label'] not in labels if row['ad_kind']=='ordinary' else row['expires_at']<=stamp or not campaign_open(db.cursor(),election,stamp) or not candidate or not candidate[0])
                if not expired:
                    continue
                try:
                    guild=self.bot.target_guild
                    channel=guild.get_channel(row['channel_id']) if row['channel_id'] else None
                    if channel is None and row['channel_id']:
                        try:
                            channel=await guild.fetch_channel(row['channel_id'])
                        except discord.NotFound:
                            pass
                    if channel is None and row['category_id']:
                        category=guild.get_channel(row['category_id'])
                        matches=[c for c in getattr(category,'voice_channels',[]) if c.name.endswith(f' · NXS{row["id"]}')]
                        if len(matches)==1:
                            channel=matches[0]
                    if channel is not None:
                        if not isinstance(channel,discord.VoiceChannel) or channel.guild.id!=guild.id:
                            raise ValueError('광고 채널 종류가 달라 삭제하지 않습니다.')
                        if row['paid_at'] and not row['published_at'] and channel.overwrites_for(guild.default_role).view_channel is True:
                            async with self.lock:
                                with transaction(db) as cursor:
                                    cursor.execute('UPDATE election_voice_ads SET published_at=COALESCE(published_at,starts_at) WHERE id=?',(row['id'],))
                        await channel.delete(reason=f'Nexus 광고 #{row["id"]} 종료')
                    async with self.lock:
                        with transaction(db) as cursor:
                            current=cursor.execute('SELECT * FROM election_voice_ads WHERE id=?',(row['id'],)).fetchone()
                            if current['paid_at'] and not current['published_at'] and not current['refunded_at']:
                                move_money(cursor,'mint',f'user:{current["owner_id"]}',current['price'],'election_ad_refund',f'voice-ad-refund:{row["id"]}',stamp,'게시하지 못한 음성 광고 결제 취소')
                                cursor.execute('UPDATE election_voice_ads SET refunded_at=? WHERE id=?',(stamp,row['id']))
                            cursor.execute("UPDATE election_voice_ads SET status='deleted',error=NULL WHERE id=?",(row['id'],))
                            audit_change(cursor,0,'광고 게시판 정리',f'광고 #{row["id"]}')
                except Exception as exc:
                    async with self.lock:
                        with transaction(db) as cursor:
                            cursor.execute('UPDATE election_voice_ads SET next_run=?,error=? WHERE id=?',(stamp+120,type(exc).__name__,row['id']))

    @commands.Cog.listener()
    async def on_message(self,message):
        """봇·웹훅·시스템·명령 응답을 제외한 실제 시민 채팅만 지연 집계한다."""
        guild=self.bot.target_guild
        if not guild or not message.guild or message.guild.id!=guild.id or message.author.bot or message.webhook_id:
            return
        if message.type not in (discord.MessageType.default,discord.MessageType.reply) or getattr(message,'interaction_metadata',None):
            return
        if self.bot.citizen_role_id not in {r.id for r in getattr(message.author,'roles',[])}:
            return
        if not self.enabled:
            return
        account=db.execute('SELECT is_active FROM citizens WHERE user_id=?',(message.author.id,)).fetchone()
        if not account or not account[0]:
            return
        async with self.lock:
            with transaction(db) as cursor:
                cursor.execute('''INSERT OR IGNORE INTO election_ad_messages(message_id,channel_id,user_id,created_at)
                    VALUES (?,?,?,?)''',(message.id,message.channel.id,message.author.id,int(time.time())))

    async def flush_chat(self):
        """분할 대기열 전송과 유실 확인으로 같은 채팅 광고의 중복 게시를 방지한다."""
        async with self.delivery_lock:
            stamp=int(time.time())
            rows=db.execute("SELECT * FROM election_chat_ad_outbox WHERE status IN ('pending','sending','uncertain') AND next_run<=? ORDER BY id LIMIT 3",(stamp,)).fetchall()
            for row in rows:
                files=[]
                sent=False
                try:
                    channel=self.bot.target_guild.get_channel_or_thread(row['channel_id'])
                    if not isinstance(channel,(discord.TextChannel,discord.Thread)):
                        raise ValueError('광고 대상 채팅 채널을 찾을 수 없습니다.')
                    payload=json.loads(row['payload'])
                    marker=f'Nexus | 공개 광고 #{row["id"]}'
                    message=None
                    if row['status'] in ('sending','uncertain'):
                        async for item in channel.history(limit=None,after=datetime.fromtimestamp(row['attempt_at']-30,timezone.utc),before=datetime.fromtimestamp(row['attempt_at']+120,timezone.utc),oldest_first=True):
                            if item.author.id==self.bot.user.id and any(e.footer.text==marker for e in item.embeds):
                                message=item
                                break
                        if message is None and stamp<row['attempt_at']+120:
                            raise ValueError('기존 광고 전송 응답 확인 중입니다.')
                    if message is None:
                        if row['candidate_id']:
                            candidate=db.execute('SELECT c.is_active,e.* FROM candidates c JOIN elections e ON e.id=c.election_id WHERE c.id=?',(row['candidate_id'],)).fetchone()
                            if not candidate or not candidate['is_active'] or not campaign_open(db.cursor(),candidate,stamp):
                                async with self.lock:
                                    with transaction(db) as cursor:
                                        cursor.execute("UPDATE election_chat_ad_outbox SET status='expired' WHERE id=?",(row['id'],))
                                continue
                        embed=create_embed(payload['title'],payload['description'],discord.Color(0xD4AF37))
                        embed.set_footer(text=marker)
                        attach_ad_image(embed,payload,files)
                        async with self.lock:
                            with transaction(db) as cursor:
                                cursor.execute("UPDATE election_chat_ad_outbox SET status='sending',attempt_at=? WHERE id=?",(stamp,row['id']))
                        sent=True
                        message=await channel.send(embed=embed,files=files,allowed_mentions=discord.AllowedMentions.none(),nonce=f'chat-ad-{row["id"]}')
                    async with self.lock:
                        with transaction(db) as cursor:
                            cursor.execute("UPDATE election_chat_ad_outbox SET status='delivered',message_id=?,error=NULL WHERE id=?",(message.id,row['id']))
                except Exception as exc:
                    uncertain=sent or row['status'] in ('sending','uncertain')
                    async with self.lock:
                        with transaction(db) as cursor:
                            cursor.execute('UPDATE election_chat_ad_outbox SET status=?,next_run=?,error=? WHERE id=?',
                                ('uncertain' if uncertain else 'pending',stamp+120,type(exc).__name__,row['id']))
                finally:
                    for file in files:
                        file.close()

    @tasks.loop(seconds=30)
    async def worker(self):
        """정상 연결 중 광고 전환·지급 준비·유효 채팅 집계·송출을 복구한다."""
        if not self.bot.is_ready():
            return
        try:
            config=self.config()
            self.enabled=config['enabled']
            await self.cleanup()
            if not config['enabled']:
                return
            await self.prepare_ordinary(config)
            await self.provision()
            async with self.lock:
                queue_chat_ads(db,int(time.time()),config)
            await self.flush_chat()
            now=int(time.time())
            boundaries=[r[0] for r in db.execute('''SELECT campaign_start FROM elections WHERE campaign_start>?
                UNION ALL SELECT campaign_end FROM elections WHERE campaign_end>?
                UNION ALL SELECT expires_at FROM election_voice_ads WHERE status IN ('reserved','creating','paid','active') AND expires_at>?''',(now,now,now))]
            self.next_boundary=min(boundaries) if boundaries else None
        except Exception:
            LOGGER.exception('선거 광고 처리 실패')

    @tasks.loop(seconds=1)
    async def boundary_worker(self):
        """매초 API를 호출하지 않고 저장한 운동·광고 만료 경계에서만 즉시 갱신한다."""
        if self.next_boundary is None or int(time.time())<self.next_boundary or not self.bot.is_ready():
            return
        self.next_boundary=None
        await self.worker.coro(self)


async def setup(bot):
    """공식 슬래시 이름을 늘리지 않고 광고 서비스를 등록한다."""
    await bot.add_cog(ElectionAdvertising(bot))
