"""공익·선거 텍스트 광고와 시민의 일일 요금제 광고를 관리한다."""

import asyncio
import hashlib
import json
import logging
from pathlib import Path
import random
import time
from datetime import datetime,timezone

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.economy import move_money
from util.embed import create_embed
from util.moderation import transaction
from util.political_games import configuration,current_election
from util.advertising_text import advertisement_lines
from util.ad_subscriptions import AdSubscriptions,migrate_advertising,daily_price
from util.persistent_messages import find_existing_message
from cogs.advertising_ui import InquiryView,SubscriptionConfirmation,AdvertisementView,inquiry_embed,advertisement_embed,INQUIRY_FOOTER

ROOT=Path(__file__).resolve().parents[1]
LOGGER=logging.getLogger(__name__)


class Advertising(commands.Cog):
    """정당·폐지 직책과 분리된 일반/선거 광고 서비스."""

    def __init__(self,bot):
        """공통 경제 잠금과 광고 설정을 사용한다."""
        self.bot,self.lock=bot,bot.get_cog('Economy').lock
        self.ordinary_signature=None
        self.subscriptions=AdSubscriptions(db)
        self.inquiry_lock=asyncio.Lock()
        self.inquiry_signature=None
        self.ad_views={}

    async def cog_load(self):
        """보존형 광고 스키마와 기존 신청·삭제 버튼을 등록한다."""
        migrate_advertising(db)
        self.inquiry_view=InquiryView(self)
        self.bot.add_view(self.inquiry_view)
        for row in db.execute("SELECT id FROM advertising_subscriptions WHERE state!='STOPPED'").fetchall():
            self.register_ad_view(row['id'])

    def register_ad_view(self,ident):
        """같은 광고의 삭제 View를 재사용하고 재시작 시에도 복원한다."""
        if ident not in self.ad_views:
            self.ad_views[ident]=AdvertisementView(self,ident)
            self.bot.add_view(self.ad_views[ident])
        return self.ad_views[ident]

    def cog_unload(self):
        """광고 만료 작업자를 종료한다."""
        self.worker.cancel()
        self.inquiry_view.stop()
        for view in self.ad_views.values():view.stop()

    @commands.Cog.listener()
    async def on_ready(self):
        """광고 만료·전송 복구 작업자를 한 번 시작한다."""
        if not self.worker.is_running():self.worker.start()

    async def purchase(self,interaction,text):
        """기존 선거 화면 진입점도 새 일일 광고 요금제로 연결한다."""
        await self.purchase_general(interaction,text)

    def require(self,interaction):
        """지정 서버의 시민 역할을 보유한 본인만 광고를 신청하게 한다."""
        if interaction.guild_id!=self.bot.target_guild.id or not isinstance(interaction.user,discord.Member) or interaction.user.bot:
            raise ValueError('지정 서버에서만 광고를 신청할 수 있습니다.')
        if self.bot.citizen_role_id not in {role.id for role in interaction.user.roles}:
            raise ValueError('광고 신청에는 시민권이 필요합니다.')

    async def error(self,interaction,error):
        """기존 경제 오류 처리기로 결제 실패를 비공개 안내한다."""
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    async def purchase_general(self,interaction,text):
        """광고 원문과 첫 결제·매일 자동 결제 조건을 명시해 동의를 받는다."""
        self.require(interaction)
        if not text.strip():raise ValueError('광고 내용을 입력하세요.')
        price=daily_price()
        embed=create_embed('📢 광고 신청 · 결제 확인',discord.utils.escape_mentions(text[:2000]))
        embed.add_field(name='이용 요금',value=f'첫 결제 **{price:,} Nex** · 이후 매일 00시(KST) **{price:,} Nex** 자동 결제',inline=False)
        embed.add_field(name='게시 종료',value='잔액이 부족하면 게시가 중지됩니다. 신청자 본인 또는 관리자 권한 보유자가 광고의 삭제 버튼을 누르면 채널과 자동 결제가 즉시 종료됩니다.',inline=False)
        await interaction.response.send_message(embed=embed,view=SubscriptionConfirmation(self,interaction.user.id,text.strip(),price),ephemeral=True)

    async def ensure_inquiry(self,guild):
        """광고 문의의 기존 안내 메시지를 찾아 수정하고 영구 버튼을 재연결한다."""
        channel_id=int(self.bot.public_config.get('ADVERTISING_INQUIRY_CHANNEL_ID') or 0)
        if not channel_id:return
        channel=guild.get_channel(channel_id) or await guild.fetch_channel(channel_id)
        if not isinstance(channel,discord.TextChannel):raise ValueError('광고 문의 채널은 텍스트 채널이어야 합니다.')
        async with self.inquiry_lock:
            saved=db.execute("SELECT value FROM settings WHERE key='advertising.inquiry_message'").fetchone()
            message=None
            if saved:
                try:message=await channel.fetch_message(int(saved[0]))
                except discord.NotFound:pass
            if not message:message=await find_existing_message(channel,self.bot.user.id,footers=(INQUIRY_FOOTER,))
            if message:
                if message.author.id!=self.bot.user.id:raise ValueError('광고 문의 메시지의 작성자가 다릅니다.')
                await message.edit(embed=inquiry_embed(),view=self.inquiry_view,allowed_mentions=discord.AllowedMentions.none())
            else:message=await channel.send(embed=inquiry_embed(),view=self.inquiry_view,allowed_mentions=discord.AllowedMentions.none())
            with transaction(db) as cursor:
                cursor.execute("INSERT INTO settings(key,value) VALUES ('advertising.inquiry_message',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(message.id),))

    async def text_board(self,guild,key,name,embed,channel_id=None,view=None):
        """고유 topic과 footer로 기존 텍스트 광고 채널·메시지를 우선 재사용한다."""
        category=guild.get_channel(int(self.bot.public_config.get('ELECTION_ADVERTISING_CATEGORY_ID') or 0))
        if not isinstance(category,discord.CategoryChannel):raise ValueError('광고 카테고리를 지정하세요.')
        topic='Nexus advertising | '+key
        old=guild.get_channel(channel_id) if channel_id else None
        if channel_id and old is None:
            try:old=await guild.fetch_channel(channel_id)
            except discord.NotFound:pass
        channel=old if isinstance(old,discord.TextChannel) else next((item for item in category.text_channels if item.topic==topic),None)
        if channel is not None and channel.category_id!=category.id:
            raise ValueError('연결된 광고가 지정 카테고리 밖에 있습니다. 관리자가 확인해주세요.')
        if channel is None:
            channel=await guild.create_text_channel(name[:100],category=category,topic=topic,reason='광고 텍스트 게시판')
        # 일반 이용자는 광고를 읽고 버튼을 사용할 수 있으며 광고 원문은 봇이 관리한다.
        overwrite=channel.overwrites_for(guild.default_role)
        if overwrite.view_channel is not True or overwrite.send_messages is not False or overwrite.create_public_threads is not False or overwrite.create_private_threads is not False:
            overwrite.view_channel=True;overwrite.send_messages=False;overwrite.create_public_threads=False;overwrite.create_private_threads=False
            await channel.set_permissions(guild.default_role,overwrite=overwrite,reason='광고 게시판 읽기 전용')
        me=getattr(guild,'me',None) or await guild.fetch_member(self.bot.user.id)
        bot_overwrite=channel.overwrites_for(me)
        if any(getattr(bot_overwrite,key) is not True for key in ('view_channel','send_messages','embed_links','read_message_history')):
            bot_overwrite.view_channel=True;bot_overwrite.send_messages=True;bot_overwrite.embed_links=True;bot_overwrite.read_message_history=True
            await channel.set_permissions(me,overwrite=bot_overwrite,reason='광고 관리 봇 게시 권한 유지')
        footer='Nexus | 광고 게시판 '+key
        embed.set_footer(text=footer)
        message=await find_existing_message(channel,self.bot.user.id,footers=(footer,))
        if message:await message.edit(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
        else:message=await channel.send(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
        if isinstance(old,discord.VoiceChannel) and old.category_id==category.id:
            await old.delete(reason='광고 게시판을 텍스트 채널로 전환')
        return channel,message

    async def remove_subscription_channel(self,guild,row):
        """종료된 광고에 연결된 채널만 삭제하고 실패 시 다음 작업에서 재시도한다."""
        if row['state']!='STOPPED' or not row['channel_id']:return
        try:
            channel=guild.get_channel(row['channel_id']) or await guild.fetch_channel(row['channel_id'])
            if not isinstance(channel,discord.TextChannel) or channel.topic!='Nexus advertising | subscription:'+row['id']:
                raise ValueError('광고 채널 식별자가 다릅니다. 관리자가 확인해주세요.')
            await channel.delete(reason='광고 종료 · '+row['reason'])
        except discord.NotFound:pass
        with transaction(db) as cursor:
            cursor.execute('UPDATE advertising_subscriptions SET channel_id=NULL,message_id=NULL WHERE id=? AND state=\'STOPPED\'',(row['id'],))

    async def subscription_boards(self,guild,now):
        """자동 결제와 종료를 먼저 처리하고 신청 광고의 게시를 복구한다."""
        async with self.lock:
            # 오프라인 중 수동 삭제된 광고는 복구 정산 전에 제외한다.
            for row in db.execute("SELECT id,channel_id FROM advertising_subscriptions WHERE state='ACTIVE'").fetchall():
                if guild.get_channel(row['channel_id']) is not None:continue
                try:await guild.fetch_channel(row['channel_id'])
                except discord.NotFound:
                    with transaction(db) as cursor:
                        cursor.execute("UPDATE advertising_subscriptions SET state='STOPPED',renew=0,reason='채널 삭제',channel_id=NULL,message_id=NULL WHERE id=?",(row['id'],))
                except discord.HTTPException:
                    LOGGER.warning('광고 채널 존재 확인 실패로 결제 정산 보류 · %s',row['id'])
                    return
            self.subscriptions.settle(now)
            for row in db.execute("SELECT * FROM advertising_subscriptions WHERE state='STOPPED' AND channel_id IS NOT NULL LIMIT 20").fetchall():
                try:await self.remove_subscription_channel(guild,dict(row))
                except (discord.HTTPException,ValueError):LOGGER.exception('종료 광고 채널 정리 보류 · %s',row['id'])
            for row in db.execute("SELECT * FROM advertising_subscriptions WHERE state='PENDING' ORDER BY created_at LIMIT 20").fetchall():
                row=dict(row)
                try:
                    view=self.register_ad_view(row['id'])
                    channel,message=await self.text_board(guild,'subscription:'+row['id'],'광고-'+row['id'][:8],advertisement_embed(row),row['channel_id'],view)
                    self.subscriptions.activate(row['id'],channel.id,message.id,now)
                except (discord.HTTPException,ValueError):LOGGER.exception('신청 광고 게시 보류 · %s',row['id'])

    @commands.Cog.listener()
    async def on_guild_channel_delete(self,channel):
        """광고 채널을 수동 삭제한 경우에도 다음 자동 결제를 중지한다."""
        if channel.guild.id!=self.bot.target_guild.id:return
        async with self.lock:
            with transaction(db) as cursor:
                cursor.execute("UPDATE advertising_subscriptions SET state='STOPPED',renew=0,reason='채널 삭제',channel_id=NULL,message_id=NULL WHERE channel_id=?",(channel.id,))

    def ordinary(self,now):
        """AD 폴더와 공개 이미지 목록에서 광고 원문만 읽는다."""
        config=configuration()['advertising']
        folder=(ROOT/config.get('ordinary_folder','AD')).resolve()
        if not folder.is_relative_to(ROOT) or any(part.lower() in ('.env','secrets') for part in folder.parts):
            raise ValueError('광고 자산은 프로젝트 내부 AD 폴더를 지정하세요.')
        images=list(folder.glob('*.png'))+list(folder.glob('*.jpg'))+list(folder.glob('*.jpeg'))
        texts=advertisement_lines(folder)
        text=random.choice(texts)[:3500] if texts else 'Nexus에서 함께 즐겁고 안전한 시민 생활을 만들어가세요.'
        return text,random.choice(images) if images else None

    @commands.Cog.listener()
    async def on_message(self,message):
        """유효한 시민 메시지만 집계하고 누적 횟수마다 광고를 예약한다."""
        if not message.guild or message.guild.id!=self.bot.target_guild.id or message.author.bot or message.webhook_id or message.is_system():return
        if not isinstance(message.author,discord.Member) or self.bot.citizen_role_id not in {r.id for r in message.author.roles}:return
        if not message.content.strip() or message.content.startswith('/'):return
        # 채팅 관리가 같은 메시지를 판정한 뒤 집계하여 도배를 제외한다.
        await asyncio.sleep(2)
        config=configuration()['advertising'];interval=config['message_interval']
        async with self.lock:
            with transaction(db) as cursor:
                if not cursor.execute('SELECT 1 FROM citizens WHERE user_id=? AND is_active=1',(message.author.id,)).fetchone():return
                spam=cursor.execute('SELECT consumed FROM spam_messages WHERE message_id=?',(message.id,)).fetchone()
                if spam and spam[0]:return
                if cursor.execute('SELECT 1 FROM moderation_actions WHERE message_id=?',(message.id,)).fetchone():return
                if cursor.execute('SELECT 1 FROM nexus_ad_messages WHERE message_id=?',(message.id,)).fetchone():return
                cursor.execute('INSERT INTO nexus_ad_messages VALUES (?,?)',(message.id,int(time.time())))
                row=cursor.execute("SELECT value FROM settings WHERE key='advertising.message_count'").fetchone();count=(int(row[0]) if row else 0)+1
                cursor.execute("INSERT INTO settings(key,value) VALUES ('advertising.message_count',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(count),))
                if count%interval:return
                election=current_election(cursor);candidate=None
                if election and election['phase'] in ('CAMPAIGN','DEBATE'):
                    candidates=cursor.execute("SELECT * FROM nexus_president_candidates WHERE election_id=? AND status='REGISTERED'",(election['id'],)).fetchall()
                    previous=cursor.execute("SELECT value FROM settings WHERE key='advertising.previous_candidate'").fetchone()
                    choices=[c for c in candidates if not previous or c['id']!=previous[0]] or candidates
                    if choices:
                        candidate=random.SystemRandom().choice(choices)
                        cursor.execute("INSERT INTO settings(key,value) VALUES ('advertising.previous_candidate',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(candidate['id'],))
                payload=dict(channel=message.channel.id,candidate=candidate['id'] if candidate else None,election=election['id'] if election else None)
                cursor.execute("INSERT INTO nexus_ad_posts VALUES (?,?,?,'PENDING',?)",(str(message.id),json.dumps(payload),int(time.time()),int(time.time())))

    @tasks.loop(seconds=30)
    async def worker(self):
        """광고 채널 생성·기간 만료·선거 종료와 공익광고 게시를 복구한다."""
        try:
            guild=self.bot.get_guild(self.bot.target_guild.id)
            if not guild:return
            now=int(time.time());election=current_election(db.cursor())
            await self.subscription_boards(guild,now)
            inquiry_signature=(int(self.bot.public_config.get('ADVERTISING_INQUIRY_CHANNEL_ID') or 0),daily_price(),now//3600)
            if inquiry_signature!=self.inquiry_signature:
                try:
                    await self.ensure_inquiry(guild)
                    self.inquiry_signature=inquiry_signature
                except (discord.HTTPException,ValueError):LOGGER.exception('광고 문의 안내 연결 보류')
            allowed=election and election['phase'] in ('CAMPAIGN','DEBATE')
            signature=(bool(allowed),now//3600)
            if signature!=self.ordinary_signature:
                await self.ordinary_boards(guild,bool(allowed),now)
                self.ordinary_signature=signature
            rows=db.execute("SELECT * FROM nexus_voice_ads WHERE status IN ('PENDING','ACTIVE') ORDER BY created_at LIMIT 20").fetchall()
            for row in rows:
                try:
                    stale=now>=row['expires_at'] or not allowed or election['id']!=row['election_id']
                    marker=f'광고·{row["id"][:8]}·'
                    channel=guild.get_channel(row['channel_id']) if row['channel_id'] else next((c for c in guild.channels if c.name.startswith(marker)),None)
                    if stale:
                        if channel:await channel.delete(reason='광고 만료 또는 선거 활동 종료')
                        with transaction(db) as cursor:cursor.execute("UPDATE nexus_voice_ads SET status='EXPIRED' WHERE id=?",(row['id'],))
                    elif not isinstance(channel,discord.TextChannel):
                        channel,_=await self.text_board(guild,'legacy:'+row['id'],'선거광고-'+row['id'][:8],
                            create_embed('📢 선거 광고',discord.utils.escape_mentions(row['text'])),channel.id if channel else None)
                    if channel and not stale:
                        with transaction(db) as cursor:cursor.execute("UPDATE nexus_voice_ads SET channel_id=?,status='ACTIVE' WHERE id=?",(channel.id,row['id']))
                except (ValueError,discord.HTTPException):continue
            for row in db.execute("SELECT * FROM nexus_ad_posts WHERE status='PENDING' AND next_at<=? ORDER BY created_at LIMIT 3",(now,)).fetchall():
                file=None
                try:
                    payload=json.loads(row['payload']);channel=guild.get_channel(payload['channel'])
                    if not channel:raise ValueError('광고 게시 채널을 찾을 수 없습니다.')
                    marker='Nexus · 광고 '+row['id'];found=False
                    async for message in channel.history(limit=None,after=datetime.fromtimestamp(max(0,row['created_at']-5),timezone.utc)):
                        if message.author.id==self.bot.user.id and message.embeds and message.embeds[0].footer.text==marker:found=True;break
                    if not found:
                        candidate=db.execute("SELECT * FROM nexus_president_candidates WHERE id=? AND status='REGISTERED'",(payload['candidate'],)).fetchone() if payload.get('candidate') and allowed and payload['election']==election['id'] else None
                        if candidate:
                            embed=create_embed(f'기호 {candidate["number"]} · 대통령 후보',candidate['slogan']+'\n\n'+candidate['pledges'][:3000])
                            image=configuration()['advertising'].get('campaign_images',{}).get(str(candidate['user_id']))
                            image=ROOT/image if image else None
                        else:
                            text,image=self.ordinary(now);embed=create_embed('📢 Nexus 공익광고',text)
                        embed.set_footer(text=marker)
                        if image and image.is_file() and image.resolve().is_relative_to(ROOT) and image.suffix.lower() in ('.png','.jpg','.jpeg'):
                            file=discord.File(image,filename='advertisement'+image.suffix);embed.set_image(url='attachment://'+file.filename)
                        options={'file':file} if file else {}
                        await channel.send(embed=embed,allowed_mentions=discord.AllowedMentions.none(),**options)
                    with transaction(db) as cursor:cursor.execute("UPDATE nexus_ad_posts SET status='DONE' WHERE id=?",(row['id'],))
                except Exception:
                    with transaction(db) as cursor:cursor.execute('UPDATE nexus_ad_posts SET next_at=? WHERE id=?',(now+300,row['id']))
                finally:
                    if file:file.close()
            with transaction(db) as cursor:cursor.execute('DELETE FROM nexus_ad_messages WHERE created_at<?',(now-86400*7,))
        except Exception:LOGGER.exception('광고 처리 오류')

    async def ordinary_boards(self,guild,campaign,now):
        """평시 AD 문구 게시판을 유지하고 선거 기간에는 유료 광고로 전환한다."""
        category=guild.get_channel(int(self.bot.public_config.get('ELECTION_ADVERTISING_CATEGORY_ID') or 0))
        if not isinstance(category,discord.CategoryChannel):return
        key='advertising.ordinary_channels'
        row=db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
        stored=json.loads(row[0]) if row else []
        if campaign:
            for ident in stored:
                channel=guild.get_channel(ident)
                if channel and channel.name.startswith(('AD·','공익광고-')):await channel.delete(reason='선거 광고 기간 전환')
            stored=[]
        else:
            config=configuration()['advertising'];folder=(ROOT/config.get('ordinary_folder','AD')).resolve()
            if not folder.is_relative_to(ROOT):raise ValueError('광고 폴더는 프로젝트 내부여야 합니다.')
            lines=advertisement_lines(folder)[:config.get('ordinary_board_limit',3)]
            for index,text in enumerate(lines):
                old=guild.get_channel(stored[index]) if index<len(stored) else next((c for c in category.channels if c.name.startswith(f'AD·{index+1}·')),None)
                channel,_=await self.text_board(guild,f'ordinary:{index+1}',f'공익광고-{index+1}',
                    create_embed('📢 Nexus 공익광고',text),old.id if old else None)
                if index<len(stored):stored[index]=channel.id
                else:stored.append(channel.id)
            for ident in stored[len(lines):]:
                channel=guild.get_channel(ident)
                if isinstance(channel,(discord.VoiceChannel,discord.TextChannel)) and channel.category_id==category.id and channel.name.startswith(('AD·','공익광고-')):
                    await channel.delete(reason='주석·삭제 문구에 연결된 일반 광고판 정리')
            stored=stored[:len(lines)]
        with transaction(db) as cursor:cursor.execute('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,json.dumps(stored)))


async def setup(bot):
    """기존 광고 정책을 정당 없이 독립 서비스로 등록한다."""
    await bot.add_cog(Advertising(bot))
