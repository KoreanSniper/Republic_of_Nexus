"""봇 정보·상태와 소유자용 백업·복원 예약·유지보수 관리를 제공한다."""

import asyncio
from contextlib import closing
from datetime import datetime
import logging
import math
from pathlib import Path
import sqlite3
import sys
import time
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.embed import create_embed
from util.system_runtime import ROOT,Scheduler,migrate_system,settings,read_state,set_maintenance,change_state,record_error,acknowledge_notice
from util.system_backup import database_paths,make_backup,prune_backups,list_backups,validate_backup

LOGGER=logging.getLogger(__name__)
KST=ZoneInfo('Asia/Seoul')


def require_owner(cog,interaction):
    """백업·복원·유지보수 변경은 실제 지정 서버 소유자만 허용한다."""
    if interaction.guild_id!=cog.bot.target_guild.id or interaction.user.id!=interaction.guild.owner_id:
        raise ValueError('서버 소유자만 운영 설정을 변경할 수 있습니다.')


class MaintenanceModal(discord.ui.Modal):
    """점검 시작 사유를 받아 운영 상태와 공지를 저장한다."""

    def __init__(self,cog):
        """공지할 점검 사유 입력란을 만든다."""
        super().__init__(title='유지보수 시작');self.cog=cog
        self.reason=discord.ui.TextInput(label='점검 사유',max_length=1000,style=discord.TextStyle.paragraph)
        self.add_item(self.reason)

    async def on_submit(self,interaction):
        """제출 시점에도 소유자를 확인하고 기존 버튼을 포함한 일반 이용을 중지한다."""
        require_owner(self.cog,interaction)
        set_maintenance(True,str(self.reason),interaction.user.id,self.cog.root)
        await interaction.response.send_message('유지보수 모드를 시작했습니다. 공지 전송을 준비합니다.',ephemeral=True)

    async def on_error(self,interaction,error):
        """모달 오류를 공통 운영 오류 안내로 전달한다."""
        await self.cog.explain(interaction,error)


class OwnerView(discord.ui.View):
    """운영 버튼은 원래 조회한 서버 소유자만 조작한다."""

    def __init__(self,cog,user):
        """운영 화면과 소유자 번호를 고정한다."""
        super().__init__(timeout=180);self.cog,self.user=cog,user

    async def interaction_check(self,interaction):
        """권한 양도나 다른 사용자의 버튼 접근을 차단한다."""
        require_owner(self.cog,interaction)
        if interaction.user.id!=self.user:raise ValueError('본인이 연 운영 화면에서 이용해주세요.')
        return True

    async def on_error(self,interaction,error,item):
        """버튼 오류를 DB 재실행 없이 비공개로 안내한다."""
        await self.cog.explain(interaction,error)


class RestoreView(OwnerView):
    """백업 선택과 최종 확인 후 오프라인 복원을 예약한다."""

    def __init__(self,cog,user,rows):
        """최신 백업 25개를 선택지로 표시한다."""
        super().__init__(cog,user);self.selected=None
        select=discord.ui.Select(placeholder='복원할 백업 시점 선택',options=[discord.SelectOption(label=datetime.fromtimestamp(r['created_at'],KST).strftime('%Y/%m/%d %H:%M:%S')+' · '+r['reason'][:40],value=r['id']) for r in rows[:25]])
        select.callback=self.choose;self.add_item(select)

    async def choose(self,interaction):
        """선택 시점과 데이터 되돌림 범위를 비공개로 다시 표시한다."""
        self.selected=interaction.data['values'][0]
        await interaction.response.edit_message(embed=create_embed('DB 복원 예약 확인',f'선택: `{self.selected}`\n해당 백업에 포함된 DB의 재산·거래·기록이 그 시점으로 돌아갑니다.\n확인 시 유지보수 모드로 전환합니다. 실제 복원은 두 봇 종료 후 콘솔에서 실행합니다.'),view=self)

    @discord.ui.button(label='복원 예약 확인',style=discord.ButtonStyle.danger,row=1)
    async def confirm(self,interaction:discord.Interaction,button:discord.ui.Button):
        """파일 무결성을 확인한 백업만 예약하고 실행 명령을 안내한다."""
        if not self.selected:raise ValueError('복원할 백업을 먼저 선택해주세요.')
        await interaction.response.defer(ephemeral=True)
        await asyncio.to_thread(validate_backup,self.selected,self.cog.root)
        set_maintenance(True,'DB 복원 준비 중입니다.',interaction.user.id,self.cog.root,restore=self.selected)
        await interaction.edit_original_response(embed=create_embed('DB 복원 예약 완료','두 봇을 종료한 뒤 프로젝트 폴더에서 실행하세요.\n```\npython SystemManage.py restore-pending --confirm\n```\n복원 전 현재 DB도 안전 백업합니다. 복원 후 봇을 다시 시작하고 점검 모드를 해제하세요.'),view=None)
        self.stop()


class SystemView(OwnerView):
    """서버 소유자가 상태 화면에서 운영 작업을 실행한다."""

    @discord.ui.button(label='백업 생성',style=discord.ButtonStyle.primary)
    async def backup(self,interaction:discord.Interaction,button:discord.ui.Button):
        """큰 SQLite 백업을 이벤트 루프 밖에서 생성한다."""
        await interaction.response.defer(ephemeral=True)
        ident=await asyncio.to_thread(make_backup,self.cog.root,'소유자 수동 백업')
        await interaction.followup.send(f'백업을 생성했습니다: `{ident}`',ephemeral=True)

    @discord.ui.button(label='백업 선택·복원 예약',style=discord.ButtonStyle.secondary)
    async def restore(self,interaction:discord.Interaction,button:discord.ui.Button):
        """실행 중인 DB를 덮어쓰지 않고 복원할 시점을 선택하게 한다."""
        rows=list_backups(self.cog.root)
        if not rows:raise ValueError('선택할 백업이 없습니다. 먼저 백업을 생성하세요.')
        await interaction.response.send_message(embed=create_embed('DB 백업 선택','복원할 시점을 선택하세요. 실제 복원은 두 봇이 종료된 상태에서만 가능합니다.'),view=RestoreView(self.cog,interaction.user.id,rows),ephemeral=True)

    @discord.ui.button(label='유지보수 전환',style=discord.ButtonStyle.danger)
    async def maintenance(self,interaction:discord.Interaction,button:discord.ui.Button):
        """점검 시작은 사유 모달로 받고 종료는 정상 운영 공지를 예약한다."""
        if read_state(self.cog.root)['maintenance']:
            set_maintenance(False,'점검이 완료되어 이용을 재개합니다.',interaction.user.id,self.cog.root)
            await interaction.response.send_message('유지보수 모드를 해제했습니다. 복원 예약도 해제합니다.',ephemeral=True)
        else:await interaction.response.send_modal(MaintenanceModal(self.cog))


class System(commands.Cog):
    """기존 금융 작업을 변경하지 않고 공통 운영 작업과 상태를 관리한다."""

    def __init__(self,bot,connection=None,root=ROOT):
        """테스트에서는 운영 DB 대신 별도의 연결과 프로젝트 경로를 주입한다."""
        self.bot=bot;self.db=connection if connection is not None else db;self.root=Path(root)
        self.config=settings(self.root);self.scheduler=Scheduler(self.db);self.started=time.monotonic();self.previous_handler=None

    async def cog_load(self):
        """공통 마이그레이션을 적용하고 백업·체크포인트 작업을 중복 없이 등록한다."""
        migrate_system(self.db)
        self.scheduler.register('system.backup',self.config['backup_interval_seconds'],self.scheduled_backup)
        self.scheduler.register('system.checkpoint',3600,self.checkpoint)
        loop=asyncio.get_running_loop();self.previous_handler=loop.get_exception_handler();loop.set_exception_handler(self.loop_error)
        self.worker.change_interval(seconds=self.config['scheduler_poll_seconds'])
        self.worker.start()
        LOGGER.info('공통 운영 작업 시작 · 백업 주기 %s초',self.config['backup_interval_seconds'])

    def cog_unload(self):
        """공통 작업을 종료하고 기존 이벤트 루프 오류 처리기를 복구한다."""
        self.worker.cancel();asyncio.get_running_loop().set_exception_handler(self.previous_handler)
        LOGGER.info('공통 운영 작업 종료')

    @commands.Cog.listener()
    async def on_disconnect(self):
        """연결이 끊겨도 정기 작업의 마지막 처리 시각을 임의 변경하지 않는다."""
        LOGGER.warning('Nexus 연결 중단 · 저장된 정산 일정 유지')

    @commands.Cog.listener()
    async def on_resumed(self):
        """연결 복구 상태를 동일 운영 로그에 남긴다."""
        LOGGER.info('Nexus 연결 복구')

    def loop_error(self,loop,context):
        """처리되지 않은 비동기 오류에 추적 번호를 부여하고 기존 처리도 유지한다."""
        error=context.get('exception') or RuntimeError(context.get('message','비동기 작업 오류'))
        try:record_error(self.db,'asyncio',error)
        except Exception:LOGGER.exception('공통 오류 기록 실패')
        if self.previous_handler:self.previous_handler(loop,context)
        else:loop.default_exception_handler(context)

    async def scheduled_backup(self,due):
        """같은 예정 시각의 백업은 재시작 후에도 한 묶음만 만든다."""
        await asyncio.to_thread(make_backup,self.root,'정기 백업',f'scheduled-{due}')
        await asyncio.to_thread(prune_backups,self.root)

    async def checkpoint(self,due):
        """오래 걸릴 수 있는 WAL 정리를 별도 연결과 작업 스레드에서 처리한다."""
        def run():
            """공유 운영 연결을 다른 스레드로 전달하지 않는다."""
            for path in database_paths(self.root).values():
                if path.exists():
                    with closing(sqlite3.connect(path,timeout=3)) as connection:connection.execute('PRAGMA wal_checkpoint(PASSIVE)')
        await asyncio.to_thread(run)

    async def notices(self):
        """전송하지 못한 점검·재개 공지를 재시작 이후에도 다시 보낸다."""
        state=read_state(self.root);pending=state.get('notices',[])
        if not pending:return
        guild=self.bot.get_guild(self.bot.target_guild.id)
        raw=getattr(self.bot,'public_config',{}).get('SYSTEM_ANNOUNCEMENT_CHANNEL_ID') or getattr(self.bot,'public_config',{}).get('NATIONAL_NEWS_CHANNEL_ID')
        channel=guild.get_channel(int(raw)) if guild and str(raw).isdecimal() else None
        if channel is None:return
        notice=pending[0];marker='Nexus | 운영 공지 '+notice['id'];existing=None
        async for message in channel.history(limit=50):
            if message.author.id==self.bot.user.id and any(e.footer.text==marker for e in message.embeds):existing=message;break
        if existing is None:
            embed=create_embed('🛠️ 서버 기능 점검 안내' if notice['enabled'] else '✅ 서버 기능 이용 재개',notice['reason'] or ('서버 기능을 점검 중입니다.' if notice['enabled'] else '점검을 마쳤습니다.'))
            embed.set_footer(text=marker)
            await channel.send(embed=embed,allowed_mentions=discord.AllowedMentions.none())
        acknowledge_notice(notice['id'],self.root)

    @tasks.loop(seconds=10)
    async def worker(self):
        """재연결에도 중복하지 않고 운영 정기 작업과 공지 복구를 처리한다."""
        try:await self.scheduler.tick();await self.notices()
        except Exception as error:record_error(self.db,'system.worker',error)

    @worker.before_loop
    async def before_worker(self):
        """서버 준비가 끝난 뒤 공지 채널과 정기 작업에 접근한다."""
        await self.bot.wait_until_ready()

    async def show_info(self,interaction):
        """실제 접속 정보만 사용하여 일반 사용자에게 봇 정보를 제공한다."""
        if interaction.guild_id!=self.bot.target_guild.id:raise ValueError('지정 서버에서만 이용하세요.')
        embed=create_embed('🤖 Nexus 봇 정보','Nexus 공화국의 생활·경제·서버 관리 봇입니다.\n가상 Nex와 주식은 실제 화폐로 환전할 수 없습니다.')
        embed.add_field(name='봇',value=f'{self.bot.user}\n`{self.bot.user.id}`',inline=False)
        embed.add_field(name='실행 환경',value=f'Python {sys.version.split()[0]} · discord.py {discord.__version__}')
        embed.add_field(name='이용 안내',value='`/도움말`에서 명령어와 이용 조건을 확인할 수 있습니다.',inline=False)
        await interaction.response.send_message(embed=embed,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def show_status(self,interaction):
        """일반 상태는 모두에게 공개하고 운영 상세와 버튼은 실제 소유자에게만 제공한다."""
        if interaction.guild_id!=self.bot.target_guild.id:raise ValueError('지정 서버에서만 이용하세요.')
        value=read_state(self.root);seconds=max(0,int(time.monotonic()-self.started))
        embed=create_embed('📊 시스템 상태','유지보수 중' if value['maintenance'] else '정상 운영 중')
        latency=self.bot.latency
        embed.add_field(name='응답 지연',value=f'{latency*1000:.0f}ms' if math.isfinite(latency) else '측정 중')
        embed.add_field(name='가동 시간',value=f'{seconds//86400}일 {seconds//3600%24}시간 {seconds//60%60}분')
        if value.get('reason') and value['maintenance']:embed.add_field(name='점검 안내',value=value['reason'][:1000],inline=False)
        kwargs={}
        if interaction.user.id==interaction.guild.owner_id:
            rows=list_backups(self.root)
            embed.add_field(name='백업',value=f'{len(rows)}개 · 최신 <t:{rows[0]["created_at"]}:R>' if rows else '등록된 백업 없음',inline=False)
            jobs=self.db.execute('SELECT * FROM system_jobs ORDER BY name').fetchall()
            embed.add_field(name='공통 정기 작업',value='\n'.join(f'{r["name"]} · 다음 <t:{r["next_due"]}:R>'+(' · 오류 '+r['error_id'] if r['error_id'] else '') for r in jobs)[:1024] or '준비 중',inline=False)
            errors=self.db.execute('SELECT * FROM system_errors ORDER BY created_at DESC LIMIT 3').fetchall()
            if errors:embed.add_field(name='최근 운영 오류',value='\n'.join(f'{r["id"]} · {r["component"]} · {r["error_type"]}' for r in errors),inline=False)
            kwargs['view']=SystemView(self,interaction.user.id)
        await interaction.response.send_message(embed=embed,ephemeral=True,allowed_mentions=discord.AllowedMentions.none(),**kwargs)

    async def explain(self,interaction,error):
        """권한·입력 오류는 이해할 수 있게 안내하고 내부 예외는 추적 번호로 대체한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        text=str(error) if isinstance(error,ValueError) else '운영 처리 오류가 발생했습니다. 추적 번호: '+record_error(self.db,'system.ui',error)
        if interaction.response.is_done():await interaction.followup.send(text[:1900],ephemeral=True)
        else:await interaction.response.send_message(text[:1900],ephemeral=True)


async def setup(bot):
    """공식 명령 등록 전에 공통 운영 기능을 연결한다."""
    await bot.add_cog(System(bot))
