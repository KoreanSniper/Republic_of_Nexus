"""일반 공익광고와 개인 대통령 후보의 유료 음성 광고를 유지한다."""

import asyncio
import hashlib
import json
import logging
from pathlib import Path
import random
import time
import uuid
from datetime import datetime,timezone

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.economy import move_money
from util.embed import create_embed
from util.moderation import transaction
from util.political_games import configuration,current_election
from util.advertising_text import advertisement_lines

ROOT=Path(__file__).resolve().parents[1]
LOGGER=logging.getLogger(__name__)


class Advertising(commands.Cog):
    """정당·폐지 직책과 분리된 일반/선거 광고 서비스."""

    def __init__(self,bot):
        """공통 경제 잠금과 광고 설정을 사용한다."""
        self.bot,self.lock=bot,bot.get_cog('Economy').lock
        self.ordinary_signature=None

    def cog_unload(self):
        """광고 만료 작업자를 종료한다."""
        self.worker.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        """광고 만료·전송 복구 작업자를 한 번 시작한다."""
        if not self.worker.is_running():self.worker.start()

    async def purchase(self,interaction,text):
        """확인 화면에 가격·시간을 표시한 후에만 선불 광고를 결제한다."""
        self.bot.get_cog('Politics').require(interaction)
        config=configuration()['advertising']
        row=current_election(db.cursor())
        if not row or row['phase'] not in ('CAMPAIGN','DEBATE') or int(time.time())+3600>row['ends_at']:
            raise ValueError('선거 활동 기간에 최소 1시간이 남아 있어야 합니다.')
        candidate=db.execute("SELECT id FROM nexus_president_candidates WHERE election_id=? AND user_id=? AND status='REGISTERED'",(row['id'],interaction.user.id)).fetchone()
        if not candidate:raise ValueError('현재 후보자만 유료 선거 광고를 신청할 수 있습니다.')
        await interaction.response.send_message(embed=create_embed('유료 음성 광고 · 최종 확인',
            f'광고 문구: {discord.utils.escape_mentions(text[:65])}\n시간: 1시간\n가격: {config["voice_price_per_hour"]} Nex · 선불 결제'),
            view=AdConfirmation(self,interaction.user.id,dict(row),candidate['id'],text[:65],config['voice_price_per_hour']),ephemeral=True)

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
                    channel=guild.get_channel(row['channel_id']) if row['channel_id'] else next((c for c in guild.voice_channels if c.name.startswith(marker)),None)
                    if stale:
                        if channel:await channel.delete(reason='광고 만료 또는 선거 활동 종료')
                        with transaction(db) as cursor:cursor.execute("UPDATE nexus_voice_ads SET status='EXPIRED' WHERE id=?",(row['id'],))
                    elif not channel:
                        category=guild.get_channel(int(self.bot.public_config.get('ELECTION_ADVERTISING_CATEGORY_ID') or 0))
                        if not isinstance(category,discord.CategoryChannel):raise ValueError('광고 카테고리를 지정하세요.')
                        overwrites={target:discord.PermissionOverwrite.from_pair(*overwrite.pair()) for target,overwrite in category.overwrites.items()}
                        for rule in overwrites.values():rule.connect=False
                        overwrite=overwrites.get(guild.default_role,discord.PermissionOverwrite());overwrite.view_channel=True;overwrite.connect=False
                        overwrites[guild.default_role]=overwrite
                        channel=await guild.create_voice_channel((marker+row['text'])[:100],category=category,overwrites=overwrites,reason='선불 개인 대통령 선거 광고')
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
                if channel and channel.name.startswith('AD·'):await channel.delete(reason='선거 광고 기간 전환')
            stored=[]
        else:
            config=configuration()['advertising'];folder=(ROOT/config.get('ordinary_folder','AD')).resolve()
            if not folder.is_relative_to(ROOT):raise ValueError('광고 폴더는 프로젝트 내부여야 합니다.')
            lines=advertisement_lines(folder)[:config.get('ordinary_board_limit',3)]
            for index,text in enumerate(lines):
                name=f'AD·{index+1}·{text}'[:100]
                channel=guild.get_channel(stored[index]) if index<len(stored) else next((c for c in category.voice_channels if c.name.startswith(f'AD·{index+1}·')),None)
                if channel:
                    if channel.name!=name:await channel.edit(name=name,reason='공익광고 갱신')
                else:
                    overwrites={target:discord.PermissionOverwrite.from_pair(*rule.pair()) for target,rule in category.overwrites.items()}
                    for value in overwrites.values():value.connect=False
                    rule=overwrites.get(guild.default_role,discord.PermissionOverwrite())
                    rule.view_channel=True;rule.connect=False;overwrites[guild.default_role]=rule
                    channel=await guild.create_voice_channel(name,category=category,overwrites=overwrites,reason='AD 공익광고 게시판')
                if index<len(stored):stored[index]=channel.id
                else:stored.append(channel.id)
            for ident in stored[len(lines):]:
                channel=guild.get_channel(ident)
                if isinstance(channel,discord.VoiceChannel) and channel.category_id==category.id and channel.name.startswith('AD·'):
                    await channel.delete(reason='주석·삭제 문구에 연결된 일반 광고판 정리')
            stored=stored[:len(lines)]
        with transaction(db) as cursor:cursor.execute('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,json.dumps(stored)))


class AdConfirmation(discord.ui.View):
    """선거 판본·시간·가격을 다시 확인하는 유료 광고 결제 화면."""

    def __init__(self,cog,user,election,candidate,text,price):
        """견적과 요청 고유키를 화면에 고정한다."""
        super().__init__(timeout=180)
        self.cog,self.user,self.election,self.candidate,self.text,self.price=cog,user,election,candidate,text,price
        self.ident=uuid.uuid4().hex

    @discord.ui.button(label='광고 결제',style=discord.ButtonStyle.danger)
    async def confirm(self,interaction,button):
        """한 요청당 한 번 결제하고 외부 채널 생성은 작업자로 분리한다."""
        try:
            self.cog.bot.get_cog('Politics').require(interaction)
            if interaction.user.id!=self.user:raise ValueError('본인만 결제할 수 있습니다.')
            now=int(time.time())
            async with self.cog.lock:
                with transaction(db) as cursor:
                    row=current_election(cursor)
                    if not row or row['id']!=self.election['id'] or row['revision']!=self.election['revision'] or row['phase'] not in ('CAMPAIGN','DEBATE'):raise ValueError('광고 견적이 만료되었습니다.')
                    if configuration()['advertising']['voice_price_per_hour']!=self.price:raise ValueError('광고 가격이 바뀌었습니다. 다시 확인하세요.')
                    schedule=json.loads(row['schedule_json']);campaign_end=schedule['SILENCE']['start']
                    if now+3600>campaign_end:raise ValueError('선거 활동 종료까지 1시간이 남지 않았습니다.')
                    if not cursor.execute("SELECT 1 FROM nexus_president_candidates WHERE id=? AND user_id=? AND status='REGISTERED'",(self.candidate,self.user)).fetchone():raise ValueError('유효 후보자만 광고할 수 있습니다.')
                    if cursor.execute('SELECT 1 FROM nexus_voice_ads WHERE id=?',(self.ident,)).fetchone():raise ValueError('이미 처리한 결제입니다.')
                    move_money(cursor,f'user:{self.user}','sink',self.price,'election_advertising','ad:'+self.ident,now,'1시간 음성 광고')
                    cursor.execute("INSERT INTO nexus_voice_ads VALUES (?,?,?,?,?,?,?,NULL,'PENDING')",(self.ident,row['id'],self.user,self.text,self.price,now,now+3600))
            await interaction.response.edit_message(content='광고 결제를 완료했습니다. 채널 생성은 자동으로 처리됩니다.',embed=None,view=None)
        except Exception as error:await self.cog.bot.get_cog('Politics').error(interaction,error)


async def setup(bot):
    """기존 광고 정책을 정당 없이 독립 서비스로 등록한다."""
    await bot.add_cog(Advertising(bot))
