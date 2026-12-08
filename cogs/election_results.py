"""회차 개표·공직 임기와 재시작 가능한 역할 이전을 공식 명령에 연결한다."""

import asyncio
import json
import logging
import time

import discord
from discord.ext import commands, tasks

from util.db_setup import db
from util.embed import create_embed
from util.election_schedule import load_elections, KINDS
from util.election_residence import registered_region
from util.election_candidates import refund_registration_fees, reconcile_candidates, OFFICES
from util.election_results import (migrate_results, settle_contest, install_terms, vacate_member,
    create_by_election, role_for, role_desire, OFFICE_NAMES,sync_acting_roles,refresh_acting)
from util.moderation import transaction
from util.election_salary import migrate_salary,catch_up_salaries,salary_rates
from cogs.election_runtime import parse_range, parse_kst

LOGGER=logging.getLogger(__name__)


class ByElectionModal(discord.ui.Modal, title='공석 선거구 보궐선거 일정'):
    """미리 정하지 않은 보궐선거 시간을 서버 소유자가 직접 입력한다."""

    def __init__(self, cog, source):
        """원선거를 고정하고 다섯 입력란으로 일정 전체를 받는다."""
        super().__init__()
        self.cog,self.source=cog,source
        self.registration=discord.ui.TextInput(label='등록 시작 | 마감 (KST)',placeholder='2027-01-10 00:00 | 2027-01-12 00:00')
        self.debate=discord.ui.TextInput(label='토론회 날짜 (YYYY-MM-DD)')
        self.campaign=discord.ui.TextInput(label='선거운동 종료 (YYYY-MM-DD HH:MM)')
        self.voting=discord.ui.TextInput(label='투표 시작 | 마감 (KST)')
        self.result=discord.ui.TextInput(label='개표 발표 (YYYY-MM-DD HH:MM)')
        for item in (self.registration,self.debate,self.campaign,self.voting,self.result):
            self.add_item(item)

    async def on_submit(self, interaction):
        """소유자·현재 공석·잔여 임기를 다시 확인하여 보궐선거를 개설한다."""
        self.cog.require_owner(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        start,end=parse_range(str(self.registration))
        vote_start,vote_end=parse_range(str(self.voting))
        schedule=dict(registration_start=start,registration_end=end,debate=parse_kst(str(self.debate)+' 00:00'),
            campaign_end=parse_kst(str(self.campaign)),vote_start=vote_start,vote_end=vote_end,result=parse_kst(str(self.result)))
        async with self.cog.lock:
            ident=create_by_election(db,self.source,schedule,interaction.user.id,int(time.time()))
        await interaction.followup.send(f'보궐선거 #{ident}을 개설했습니다. 정기 선거와 같은 자격·등록비를 적용하고 원래 임기 종료일을 유지합니다.',ephemeral=True)

    async def on_error(self, interaction, error):
        """입력 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class RunoffScheduleModal(discord.ui.Modal, title='미확정 결선 시간 조정'):
    """장기 중단된 결선의 기존 표를 유지하며 마감 연장이나 빈 회차 이동을 받는다."""

    def __init__(self, cog, cycle):
        """원래 선거 월의 미확정 결선만 조정 대상으로 고정한다."""
        super().__init__()
        self.cog,self.cycle=cog,cycle
        self.period=discord.ui.TextInput(label='결선 시작 | 마감 (KST)',placeholder='2027-01-03 12:00 | 2027-01-04 12:00')
        self.add_item(self.period)

    async def on_submit(self, interaction):
        """이미 투표한 회차의 시작은 유지하고 기존 표나 확정 추첨을 지우지 않는다."""
        self.cog.require_owner(interaction)
        start,end=parse_range(str(self.period))
        stamp=int(time.time())
        if start>=end or end<=stamp:
            raise ValueError('결선 시작·마감과 현재 이후 마감을 확인하세요.')
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.cog.lock:
            with transaction(db) as cursor:
                rows=cursor.execute("SELECT * FROM elections WHERE cycle_key=? AND status='runoff'",(self.cycle,)).fetchall()
                if not rows:
                    raise ValueError('미확정 결선이 없습니다.')
                for row in rows:
                    cast=cursor.execute('SELECT 1 FROM votes WHERE election_id=? AND round_no=2',(row['id'],)).fetchone()
                    if cast and (start!=row['runoff_start'] or end<row['runoff_end']):
                        raise ValueError('이미 투표한 결선은 기존 시작 시각 유지·마감 연장만 가능합니다.')
                    if not cast and start<stamp:
                        raise ValueError('표가 없는 결선을 옮길 때는 현재 이후로 시작을 지정하세요.')
                    cursor.execute("UPDATE elections SET runoff_start=?,runoff_end=?,review_pending=0,review_reason=NULL WHERE id=?",(start,end,row['id']))
                    cursor.execute('UPDATE election_voting_rounds SET starts_at=?,ends_at=? WHERE election_id=? AND round_no=2',(start,end,row['id']))
                    from util.election_runtime import news
                    from util.moderation import audit_change
                    audit_change(cursor,interaction.user.id,'결선 시간 조정',f'선거 #{row["id"]} / {start}~{end} / 기존 표 유지')
                    news(cursor,f'runoff-adjust:{row["id"]}:{interaction.id}',row['cycle_key'],row['revision'],'🗳️ 결선 일정 변경',
                        f'{row["name"]}\n<t:{start}:F> ~ <t:{end}:F>\n기존 투표는 유지하며 추가 선거운동은 금지합니다.',stamp)
        await interaction.followup.send('미확정 결선 시간을 저장했습니다. 기존 명부·표·원래 임기 종료일을 유지합니다.',ephemeral=True)

    async def on_error(self, interaction, error):
        """결선 시간 조정 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class ResultManagement(discord.ui.View):
    """확정된 선거의 공석에 한해 소유자에게 보궐선거 개설 창을 제공한다."""

    def __init__(self, cog, ident):
        """원선거 ID를 영구 버튼에 고정한다."""
        super().__init__(timeout=None)
        self.cog,self.ident=cog,ident
        button=discord.ui.Button(label='공석 보궐선거 개설',style=discord.ButtonStyle.secondary,
            custom_id=f'nexus:by-election:{ident}')
        button.callback=self.open
        self.add_item(button)

    async def open(self, interaction):
        """관리자가 아닌 서버 소유자만 일정 모달을 열 수 있다."""
        self.cog.require_owner(interaction)
        await interaction.response.send_modal(ByElectionModal(self.cog,self.ident))

    async def on_error(self, interaction, error, item):
        """권한 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class ResignConfirmation(discord.ui.View):
    """동일 공직 임기에서만 효력이 있는 본인 사임 확인 버튼이다."""

    def __init__(self, cog, official):
        """기존 임기의 고유 ID를 사용하여 새 임기를 과거 버튼으로 사임하지 못하게 한다."""
        super().__init__(timeout=None)
        self.cog,self.official=cog,official
        button=discord.ui.Button(label='사임 확인',style=discord.ButtonStyle.danger,
            custom_id=f'nexus:office-resign:{official}')
        button.callback=self.confirm
        self.add_item(button)

    async def confirm(self, interaction):
        """본인의 여전히 유효한 임기만 종료하고 직무대행을 다시 계산한다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.cog.lock:
            row=db.execute('SELECT * FROM officials WHERE id=?',(self.official,)).fetchone()
            if row is None or row['user_id']!=interaction.user.id:
                raise ValueError('본인의 사임 확인이 아닙니다.')
            if not row['is_active']:
                raise ValueError('이 임기는 이미 종료되었습니다. 새 임기에는 새로 사임 명령을 사용하세요.')
            vacate_member(db,interaction.user.id,int(time.time()),'본인 사임')
        await interaction.followup.send('사임을 기록했습니다. 해당 직책 역할의 제거를 진행합니다.',ephemeral=True)

    async def on_error(self, interaction, error, item):
        """사임 오류를 기존 비공개 안내로 전달한다."""
        await self.cog.error(interaction,error)


class ElectionResults(commands.Cog):
    """개별 표를 노출하지 않고 마감 집계와 공직 역할을 복구한다."""

    def __init__(self, bot):
        """공유 경제 잠금과 중복 역할 전송 잠금을 분리한다."""
        self.bot,self.lock=bot,bot.get_cog('Economy').lock
        self.role_lock=asyncio.Lock()
        self.views={}
        self.errors={}

    def config(self):
        """토큰 없는 선거 공개 설정을 읽는다."""
        from util.election_schedule import with_public_roles
        return with_public_roles(load_elections(),getattr(self.bot,'public_config',{}))

    def require(self, interaction):
        """지정 단일 서버만 허용한다."""
        self.bot.get_cog('Economy').require_guild(interaction)

    def require_owner(self, interaction):
        """기존 일정 관리의 서버 소유자 전용 권한을 재사용한다."""
        self.bot.get_cog('ElectionRuntime').require_owner(interaction)

    async def error(self, interaction, error):
        """안전한 공직 오류를 기존 비공개 응답으로 전달한다."""
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    def management_view(self, ident):
        """이미 전송한 보궐선거 버튼을 재시작 때 다시 연결한다."""
        key=('result',ident)
        if key not in self.views:
            self.views[key]=ResultManagement(self,ident)
            self.bot.add_view(self.views[key])
        return self.views[key]

    def resign_view(self, ident):
        """사임 확인 버튼을 임기별로 영구 등록한다."""
        key=('resign',ident)
        if key not in self.views:
            self.views[key]=ResignConfirmation(self,ident)
            self.bot.add_view(self.views[key])
        return self.views[key]

    async def cog_load(self):
        """데이터를 보존형으로 확장하고 복원 가능한 관리 버튼을 등록한다."""
        migrate_results(db)
        migrate_salary(db,int(time.time()),self.config())
        for row in db.execute("SELECT id FROM elections WHERE status='finalized' AND cycle_key IS NOT NULL").fetchall():
            self.management_view(row['id'])
        for row in db.execute('SELECT id FROM officials WHERE election_id IS NOT NULL').fetchall():
            self.resign_view(row['id'])
        self.worker.start()

    def cog_unload(self):
        """해당 처리기의 작업과 소유 View만 종료한다."""
        self.worker.cancel()
        for view in self.views.values():
            view.stop()

    async def handle_clock_event(self, event):
        """기존 일정의 개표·취임 대기 효과를 반복 안전한 원장 처리에 연결한다."""
        config=self.config()
        if not config['enabled']:
            return False
        stamp=int(time.time())
        async with self.lock:
            rows=db.execute('SELECT * FROM elections WHERE cycle_key=? AND revision=?',
                (event['cycle_key'],event['revision'])).fetchall()
            if not rows or any(row['review_pending'] for row in rows):
                return False
            if event['phase']=='result_due':
                for row in rows:
                    settle_contest(db,row['id'],stamp,config)
                return True
            if event['phase']=='inauguration_due':
                install_terms(db,stamp,config)
                return not db.execute("SELECT 1 FROM elections WHERE cycle_key=? AND revision=? AND status='runoff'",
                    (event['cycle_key'],event['revision'])).fetchone()
            return True

    def public_result(self, election):
        """저장된 마감 결과만 Embed로 만들며 진행 중 득표는 조회하지 않는다."""
        result=db.execute('SELECT * FROM election_counts WHERE election_id=? AND revision=? ORDER BY round_no DESC LIMIT 1',
            (election['id'],election['revision'])).fetchone()
        if result is None:
            description='무효 확정된 선거입니다. 원래 표·등록비·이력은 보존합니다.' if election['status']=='void' else '발표 전입니다. 마감 전 득표수·득표율은 공개하지 않습니다.'
            return create_embed('🗳️ '+election['name'],description)
        data=json.loads(result['summary'])
        state={'elected':'당선 확정','lottery':'결선 동률 추첨 확정','vacant':'공석','runoff':'동률 · 결선 진행'}[result['outcome']]
        description=f'**{state}** · {data["round_no"]}회차\n유효투표 {data["valid_votes"]:,}표 · 선거인 {data["eligible_voters"]:,}명 · 투표율 {data["turnout"]:.2f}%'
        if election['status']=='void':
            description='⚠️ **선거 무효 확정 · 아래는 효력이 없는 과거 집계 기록입니다.**\n'+description
        if election['status']=='runoff':
            description+=f'\n결선: <t:{election["runoff_start"]}:F> ~ <t:{election["runoff_end"]}:F>\n추가 선거운동 금지 · 기존 공직자 임시 연임'
        if election['review_pending']:
            description+='\n⚠️ 일정 검토 중 · 현재 집계는 이미 마감한 회차의 기록입니다.'
        embed=create_embed('🗳️ '+election['name'],description,discord.Color(0x3498DB))
        for candidate in data['candidates'][:20]:
            public=candidate['public']
            ticket=f'<@{public["user_id"]}>'+(f' / <@{public["running_mate_id"]}>' if public['running_mate_id'] else '')
            embed.add_field(name=f'기호 {candidate["number"]}'+(' · 당선' if candidate['id']==data['winner'] else ''),
                value=f'{ticket}\n{candidate["votes"]:,}표 · {candidate["percentage"]:.2f}%'+(' · 무효 후보' if not candidate['valid'] else ''),inline=False)
        if data['mode']=='approval':
            embed.add_field(name='찬반',value=f'찬성 {data["yes"]:,}표 · 반대 {data["no"]:,}표',inline=False)
        if result['outcome']=='lottery':
            embed.add_field(name='추첨 기록',value='대상 ID: '+', '.join(map(str,data['tied']))+f'\n당선 ID: {data["winner"]} · 재추첨 불가',inline=False)
        if len(data['candidates'])>20:
            embed.add_field(name='전체 집계',value='`/선거 기록`에서 전체 후보 집계를 확인하세요.',inline=False)
        embed.set_footer(text=f'Nexus | 선거 #{election["id"]} · 개정 {election["revision"]} · 개별 투표 비공개')
        return embed

    async def results(self, interaction, kind):
        """최근 투표가 시작된 해당 유형과 고정 거주지 선거의 마감 결과를 표시한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        region=registered_region(db.cursor(),interaction.user.id) if kind=='governor' else 0
        election=db.execute('''SELECT e.* FROM elections e LEFT JOIN election_voter_roll r
            ON r.cycle_key=e.cycle_key AND r.revision=e.revision AND r.voter_id=?
            WHERE e.election_type=? AND e.vote_start<=? AND COALESCE(e.department,0)=
            CASE WHEN e.election_type='governor' THEN COALESCE(r.department,?) ELSE 0 END
            AND e.cycle_key IS NOT NULL ORDER BY e.vote_start DESC,e.id DESC LIMIT 1''',
            (interaction.user.id,kind,int(time.time()),region)).fetchone()
        if election is None:
            await interaction.followup.send('조회할 선거 기록이 없습니다.',ephemeral=True)
            return
        view=self.management_view(election['id']) if interaction.user.id==interaction.guild.owner_id and election['status']=='finalized' else None
        await interaction.followup.send(embed=self.public_result(election),view=view,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def records(self, interaction):
        """전체 선거의 마감된 공개 집계를 기존 페이지 UI로 보여준다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        lines=[]
        for row in db.execute('''SELECT c.*,e.name,e.status AS current_status FROM election_counts c JOIN elections e ON e.id=c.election_id
            ORDER BY c.counted_at DESC,c.election_id DESC,c.round_no DESC''').fetchall():
            data=json.loads(row['summary'])
            prefix='⚠️ 무효 확정 · 과거 집계\n' if row['current_status']=='void' else ''
            lines.append(prefix+f'**{row["name"]} · {row["round_no"]}회차**\n결과 {row["outcome"]} · 유효투표 {data["valid_votes"]:,} · 투표율 {data["turnout"]:.2f}%')
            for candidate in data['candidates']:
                lines.append(f'기호 {candidate["number"]} · <@{candidate["public"]["user_id"]}> · {candidate["votes"]:,}표 ({candidate["percentage"]:.2f}%)'
                    +(' · 당선' if candidate['id']==data['winner'] else '')+(' · 무효 후보' if not candidate['valid'] else ''))
            if data['mode']=='approval':
                lines.append(f'찬성 {data["yes"]:,} · 반대 {data["no"]:,}')
            if row['outcome']=='lottery':
                lines.append('추첨 대상 '+', '.join(map(str,data['tied']))+f' · 확정 후보 {data["winner"]} · 재추첨 불가')
        await self.bot.get_cog('Economy').send_pages(interaction,'🗳️ 선거 공개 기록',lines)

    async def government(self, interaction):
        """현재 공식 임기·임시 연임·직무대행을 공개 정보로 표시한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        rows=db.execute('SELECT * FROM officials WHERE is_active=1 AND election_office IS NOT NULL ORDER BY position,department').fetchall()
        lines=[]
        rates=salary_rates(self.config())
        for row in rows:
            label=row['position']+(f' · 지역 {row["department"]:02d}' if row['department'] else '')
            ending=f'<t:{row["term_end"]}:F>' if row['term_end'] else '결선 최종 확정까지 임시 연임'
            lines.append(f'**{label}** · <@{row["user_id"]}>\n시작 <t:{row["term_start"]}:F> · 종료 {ending}'
                +f'\n설정 일급 {rates[row["election_office"]]:,} Nex · 신규 발행 · 기본 지원금 별도')
        for row in db.execute('SELECT * FROM election_acting_officials WHERE user_id IS NOT NULL').fetchall():
            lines.append(f'{OFFICE_NAMES[row["office"]]} 직무대행 · <@{row["user_id"]}> · 원직 유지')
        await self.bot.get_cog('Economy').send_pages(interaction,'🏛️ 정부 선출직 정보',lines)

    async def resign(self, interaction):
        """본인 재직 임기의 사임 확인 화면을 표시한다."""
        self.require(interaction)
        row=db.execute('SELECT * FROM officials WHERE user_id=? AND is_active=1 AND election_id IS NOT NULL',
            (interaction.user.id,)).fetchone()
        if row is None:
            raise ValueError('현재 사임할 선출직 임기가 없습니다.')
        await interaction.response.send_message(embed=create_embed('🏛️ 사임 확인',
            f'{row["position"]} 직책에서 사임하시겠습니까?\n확인하면 공석이 되며 해당 직책 역할을 회수합니다.'),
            view=self.resign_view(row['id']),ephemeral=True)

    def protected_role(self, role, guild, config, desired):
        """국왕·시민·수감 등 보호 역할과 관리자 권한 역할은 직책 동기화에서 제외한다."""
        public=getattr(self.bot,'public_config',{})
        protected=set()
        for key,value in public.items():
            if any(word in key for word in ('CITIZEN_ROLE','PRISON_ROLE','FUGITIVE_ROLE','KING_ROLE','ADMIN_ROLE','MONARCH_ROLE','TRAVEL_ROLE','REGION_ROLE')):
                values=value if isinstance(value,list) else [value]
                protected.update(int(v) for v in values if str(v).isdigit())
        assigned=[]
        for office in OFFICE_NAMES:
            for region in (range(1,11) if office=='governor' else [None]):
                ident=role_for(config,office,region)
                if ident:
                    assigned.append(ident)
        dangerous=any(getattr(role.permissions,key) for key in ('administrator','manage_roles','manage_guild','ban_members'))
        return role.is_default() or role.managed or dangerous or role.id in protected or assigned.count(role.id)>1 or (desired and assigned.count(role.id)!=1)

    async def sync_roles(self, config):
        """현재 DB 의도와 실제 역할을 비교하고 실패는 다음 실행에 재시도한다."""
        async with self.role_lock:
            guild=self.bot.target_guild
            if guild is None:
                return
            rows=db.execute("SELECT * FROM election_role_sync WHERE status!='done' AND next_run<=? ORDER BY user_id,role_id LIMIT 10",(int(time.time()),)).fetchall()
            for row in rows:
                error=None
                try:
                    member=guild.get_member(row['user_id']) or await guild.fetch_member(row['user_id'])
                    role=guild.get_role(row['role_id'])
                    if role is None and not row['desired']:
                        async with self.lock:
                            with transaction(db) as cursor:
                                cursor.execute("UPDATE election_role_sync SET status='done',error=NULL WHERE user_id=? AND role_id=? AND version=?",
                                    (row['user_id'],row['role_id'],row['version']))
                        continue
                    if role is None or self.protected_role(role,guild,config,bool(row['desired'])):
                        raise ValueError('직책 역할이 없거나 보호/중복 역할입니다. config/elections.json의 roles를 확인하세요.')
                    if member.id==guild.owner_id:
                        raise ValueError('국왕의 역할은 선거 동기화로 변경하지 않습니다.')
                    if not guild.me.guild_permissions.manage_roles or role>=guild.me.top_role:
                        raise ValueError('봇의 역할 관리 권한 또는 역할 순서가 부족합니다.')
                    if row['desired'] and role not in member.roles:
                        await member.add_roles(role,reason='선거 당선 직책 이전',atomic=True)
                    elif not row['desired'] and role in member.roles:
                        await member.remove_roles(role,reason='선출직 임기 종료',atomic=True)
                except discord.NotFound:
                    if row['desired']:
                        error='대상이 서버에 없어 역할 부여를 보류합니다.'
                except Exception as exc:
                    error=str(exc)[:300] if isinstance(exc,ValueError) else type(exc).__name__
                async with self.lock:
                    with transaction(db) as cursor:
                        cursor.execute('''UPDATE election_role_sync SET status=?,error=?,next_run=?
                            WHERE user_id=? AND role_id=? AND version=?''',
                            ('pending' if error else 'done',error,int(time.time())+120 if error else 0,row['user_id'],row['role_id'],row['version']))
                if error and self.errors.get((row['user_id'],row['role_id']))!=error:
                    LOGGER.warning('선거 역할 이전 보류 · 사용자 %s · 역할 %s · %s',row['user_id'],row['role_id'],error)
                self.errors[(row['user_id'],row['role_id'])]=error

    async def reconcile_roles(self, config):
        """역할 ID 설정 변경과 서버에서 삭제된 직책 역할을 현재 재직 상태로 복구한다."""
        guild=self.bot.target_guild
        if guild is None:
            return
        async with self.lock:
            with transaction(db) as cursor:
                for row in cursor.execute('SELECT * FROM officials WHERE is_active=1 AND election_id IS NOT NULL').fetchall():
                    role=role_for(config,row['election_office'],row['department'])
                    if role is None and ('missing-role',row['election_office'],row['department']) not in self.errors:
                        LOGGER.warning('선거 직책 역할 미설정 · %s · 지역 %s · config/elections.json roles 확인',row['election_office'],row['department'])
                        self.errors[('missing-role',row['election_office'],row['department'])]='미설정'
                    if role!=row['role_id']:
                        role_desire(cursor,row['user_id'],row['role_id'],False)
                        cursor.execute('UPDATE officials SET role_id=? WHERE id=?',(role,row['id']))
                    role_desire(cursor,row['user_id'],role,True)
                    member=guild.get_member(row['user_id'])
                    if role and member and not any(r.id==role for r in member.roles):
                        cursor.execute("UPDATE election_role_sync SET status='pending' WHERE user_id=? AND role_id=? AND status='done'",(row['user_id'],role))
                refresh_acting(cursor,int(time.time()))
                sync_acting_roles(cursor,config)
                for acting in cursor.execute('SELECT * FROM election_acting_officials WHERE user_id IS NOT NULL AND role_id IS NOT NULL').fetchall():
                    member=guild.get_member(acting['user_id'])
                    if member and not any(role.id==acting['role_id'] for role in member.roles):
                        cursor.execute("UPDATE election_role_sync SET status='pending' WHERE user_id=? AND role_id=? AND status='done'",(acting['user_id'],acting['role_id']))

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        """해외 이주한 시민의 현재 공직을 종료하며 시민 재산과 번호는 보존한다."""
        if self.bot.target_guild and member.guild.id==self.bot.target_guild.id:
            async with self.lock:
                vacate_member(db,member.id,int(time.time()),'국외 이주')

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        """감옥 중 역할 임시 회수와 구분하여 시민권 상실 시 공직을 종료한다."""
        if not self.bot.target_guild or after.guild.id!=self.bot.target_guild.id or after.bot:
            return
        account=db.execute('SELECT is_active FROM citizens WHERE user_id=?',(after.id,)).fetchone()
        if account and not account[0]:
            async with self.lock:
                vacate_member(db,after.id,int(time.time()),'시민권 상실')

    @tasks.loop(seconds=30)
    async def worker(self):
        """정상 연결 중에만 결선·임기·반환·공석·역할 이전의 미처리를 복구한다."""
        if not self.bot.is_ready():
            return
        try:
            config=self.config()
            if not config['enabled']:
                return
            stamp=int(time.time())
            # 일정 효과가 먼저 처리되어야 취임일 자정 급여가 이전 공직자에게 지급되지 않는다.
            await self.bot.get_cog('ElectionRuntime').run_effects()
            async with self.lock:
                reconcile_candidates(db,stamp)
                for row in db.execute("SELECT id FROM elections WHERE status='runoff' AND review_pending=0 AND runoff_end<=? ORDER BY runoff_end,id",(stamp,)).fetchall():
                    settle_contest(db,row['id'],stamp,config)
                install_terms(db,stamp,config)
                for row in db.execute("SELECT id FROM elections WHERE status='finalized' AND finalized_at IS NOT NULL").fetchall():
                    refund_registration_fees(db,row['id'],stamp)
                for row in db.execute('''SELECT DISTINCT o.user_id FROM officials o JOIN citizens c ON c.user_id=o.user_id
                    WHERE o.is_active=1 AND o.election_id IS NOT NULL AND c.is_active=0''').fetchall():
                    vacate_member(db,row['user_id'],stamp,'시민권 상실')
                catch_up_salaries(db,stamp,config)
            await self.reconcile_roles(config)
            await self.sync_roles(config)
        except Exception:
            LOGGER.exception('선거 개표·임기 복구 실패')


async def setup(bot):
    """공식 명령과 분리된 개표·공직 복구 처리기를 등록한다."""
    await bot.add_cog(ElectionResults(bot))
