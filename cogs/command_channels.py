"""명령 실행 관측·공고·자동 벌금을 기존 경제 및 법률 절차와 연결한다."""

import asyncio
import json
import logging
import time

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.command_channels import (configured_policy,fingerprint,interaction_event,public_command_event,
    observe_shared,levy_command_fine,select_policy,classification)
from util.embed import create_embed

LOGGER=logging.getLogger(__name__)


class CommandChannels(commands.Cog):
    """관측은 명령 처리와 분리하고 징수는 단일 Nexus 작업자에서 실행한다."""

    def __init__(self,bot):
        """공고 및 징수 작업의 중복 실행을 방지한다."""
        self.bot,self.lock=bot,asyncio.Lock()

    async def cog_load(self):
        """저장된 관측 복구를 시작한다."""
        self.worker.start()

    def cog_unload(self):
        """확장 해제 시 작업을 중지한다."""
        self.worker.cancel()

    async def publish_notice(self,channel):
        """변경된 기준을 공고하고 게시 성공 시각에서 48시간 뒤에만 활성화한다."""
        policy=configured_policy()
        latest=db.execute('SELECT * FROM command_channel_policies ORDER BY published_at DESC,message_id DESC LIMIT 1').fetchone()
        if latest and json.loads(latest['policy'])==policy:
            return
        body=(f"관리자 권한이 없는 일반 이용자의 명령어 사용 채널은 <#{policy['channel_id']}>입니다.\n"
              f"등록된 홍보 명령어는 <#{policy['bump_channel_id']}>에서도 사용할 수 있습니다.\n"
              f"허용 채널 밖에서 실행하면 **1회당 {policy['fine']:,} Nex**의 벌금이 부과됩니다.\n"
              "같은 실행은 한 번만 처리하며, 실행자나 홍보 예외 여부가 불확실하면 부과하지 않습니다.\n"
              "다른 봇의 비공개 응답과 Discord가 제공하지 않는 실행 정보는 감지할 수 없습니다.")
        embed=create_embed('📜 명령어 사용 채널 · 자동 벌금 공고',body,discord.Color.gold())
        embed.add_field(name='홍보 예외 명령어 ID',value='\n'.join(f'`{ident}`' for ident in policy['bump_command_ids']),inline=False)
        embed.add_field(name='시행',value='공고 게시 후 48시간 경과 시점부터 적용합니다.',inline=False)
        embed.set_footer(text='Nexus | 채널이용법 제8조')
        # 전송 직후 중단된 경우 같은 기준의 공고를 찾아 중복 활성화를 피한다.
        message=None
        async for candidate in channel.history(limit=100):
            if latest and candidate.id<=latest['message_id']:
                continue
            if candidate.author.id==self.bot.user.id and candidate.embeds:
                prior=candidate.embeds[0]
                if prior.title==embed.title and prior.description==body and prior.fields and prior.fields[0].value==embed.fields[0].value:
                    message=candidate
                    break
        if message is None:
            message=await channel.send(embed=embed,allowed_mentions=discord.AllowedMentions.none())
        published=int(message.created_at.timestamp())
        effective=published+48*3600
        key=fingerprint(policy)+':'+str(message.id)
        with db:
            db.execute('INSERT OR IGNORE INTO command_channel_policies VALUES (?,?,?,?,?)',
                (key,json.dumps(policy,ensure_ascii=False),published,effective,message.id))
        embed.set_field_at(1,name='시행 시각',value=f'<t:{effective}:F> · 한국 시간 기준\n시행 이전 실행에는 소급 적용하지 않습니다.',inline=False)
        await message.edit(embed=embed,allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_interaction(self,interaction):
        """Nexus가 직접 받은 명령을 수집하며 클릭과 모달 제출은 제외한다."""
        if interaction.guild_id!=self.bot.target_guild.id:
            return
        event=interaction_event(interaction)
        if event:
            try:
                await asyncio.to_thread(observe_shared,event)
            except Exception:
                LOGGER.exception('명령어 채널 실행 기록 저장 실패 · 벌금 미부과')

    @commands.Cog.listener()
    async def on_message(self,message):
        """다른 봇의 공개 앱 응답에서 확실하게 확인된 실행자만 수집한다."""
        if message.guild is None or message.guild.id!=self.bot.target_guild.id or message.application_id==self.bot.user.id:
            return
        event=public_command_event(message)
        if event is None:
            return
        if classification(event,select_policy(db.cursor(),event['occurred_at']))!='violation':
            return
        if db.execute('SELECT 1 FROM command_channel_observations WHERE interaction_id=?',(event['interaction_id'],)).fetchone():
            return
        try:
            member=await message.guild.fetch_member(event['user_id'])
        except (discord.NotFound,discord.Forbidden,discord.HTTPException):
            return
        if member.bot:
            return
        event['is_administrator']=bool(member.guild_permissions.administrator or member.id==message.guild.owner_id)
        try:
            await asyncio.to_thread(observe_shared,event)
        except Exception:
            LOGGER.exception('외부 앱 명령 실행 기록 저장 실패 · 벌금 미부과')

    @tasks.loop(seconds=15)
    async def worker(self):
        """현재 권한을 재확인하고 기존 계좌가 준비된 사건만 원자적으로 징수한다."""
        if not self.bot.is_ready():
            return
        guild=self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        async with self.lock:
            rows=db.execute("SELECT * FROM command_channel_observations WHERE guild_id=? AND status IN ('pending','waiting_account','waiting_member') AND next_run<=? ORDER BY occurred_at,interaction_id LIMIT 25",(guild.id,int(time.time()))).fetchall()
            for row in rows:
                try:
                    member=await guild.fetch_member(row['user_id'])
                    if member.bot or member.guild_permissions.administrator or member.id==guild.owner_id:
                        with db:
                            db.execute("UPDATE command_channel_observations SET status='administrator' WHERE interaction_id=? AND action_id IS NULL",(row['interaction_id'],))
                        continue
                    if row['status']=='waiting_member':
                        with db:
                            db.execute("UPDATE command_channel_observations SET status='pending' WHERE interaction_id=?",(row['interaction_id'],))
                    async with self.bot.get_cog('Economy').lock:
                        async with self.bot.get_cog('Punishments').lock:
                            levy_command_fine(db,row['interaction_id'],self.bot.user.id,int(time.time()))
                except discord.NotFound:
                    with db:
                        db.execute("UPDATE command_channel_observations SET status='waiting_member',next_run=?,error='실행자 서버 재적 확인 대기' WHERE interaction_id=?",(int(time.time())+300,row['interaction_id']))
                except Exception as error:
                    with db:
                        db.execute('UPDATE command_channel_observations SET next_run=?,error=? WHERE interaction_id=?',(int(time.time())+60,type(error).__name__,row['interaction_id']))
                    LOGGER.exception('명령어 채널 벌금 처리 보류: %s',row['interaction_id'])


async def setup(bot):
    """추가 슬래시 명령 없이 실행 관측과 자동 벌금 작업만 연결한다."""
    await bot.add_cog(CommandChannels(bot))
