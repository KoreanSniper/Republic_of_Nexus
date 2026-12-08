"""기존 선거 조회에서 원장 보존 무효·명시적 반환·재선거 일정을 관리한다."""

import time

import discord

from util.embed import create_embed
from util.election_law import invalidate_election
from util.election_law_recovery import create_rerun


class InvalidateElectionModal(discord.ui.Modal,title='기존 원장 보존 선거 무효 확인'):
    """확정된 소유자 판단으로만 진행 중 투표와 관련 직책을 무효 처리한다."""

    def __init__(self,cog,election):
        """대상 선거와 명시적인 확인 문구·사유를 받는다."""
        super().__init__()
        self.cog,self.election=cog,election
        self.confirm=discord.ui.TextInput(label='확인 문구: 무효',max_length=2)
        self.reason=discord.ui.TextInput(label='실제 확인한 무효·재선거 필요 사유',style=discord.TextStyle.paragraph,max_length=1000)
        self.add_item(self.confirm)
        self.add_item(self.reason)

    async def on_submit(self,interaction):
        """표·결과·추첨·납부를 보존하고 선거 무효 및 관련 임기 종료를 확정한다."""
        self.cog.require_owner(interaction)
        if str(self.confirm).strip()!='무효' or not str(self.reason).strip():
            raise ValueError('무효 확인 문구와 확인한 사유를 입력하세요.')
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.cog.effect_lock:
            async with self.cog.lock:
                invalidate_election(self.cog.db,self.election,interaction.user.id,str(self.reason).strip(),int(time.time()))
        await self.cog.show_rerun(interaction,self.election)

    async def on_error(self,interaction,error):
        """무효 확정 권한·입력 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class RerunScheduleModal(discord.ui.Modal,title='원래 잔여 임기 재선거 일정'):
    """반환 선택 이후 명시적인 다섯 일정 입력으로 재선거를 개설한다."""

    def __init__(self,cog,election,refund):
        """원선거·기존 미반환금 처리 선택을 입력 창에 고정한다."""
        super().__init__()
        self.cog,self.election,self.refund=cog,election,refund
        self.registration=discord.ui.TextInput(label='후보 등록 시작 | 마감 (KST)')
        self.debate=discord.ui.TextInput(label='토론회 날짜 (YYYY-MM-DD)')
        self.campaign=discord.ui.TextInput(label='선거운동 종료 (YYYY-MM-DD HH:MM)')
        self.voting=discord.ui.TextInput(label='투표 시작 | 마감 (KST)')
        self.result=discord.ui.TextInput(label='개표 발표 (YYYY-MM-DD HH:MM)')
        for item in (self.registration,self.debate,self.campaign,self.voting,self.result):
            self.add_item(item)

    async def on_submit(self,interaction):
        """소유자·무효 원선거·새 일정·중복을 재검사하고 명시한 반환만 정산한다."""
        from cogs.election_runtime import parse_range,parse_kst
        self.cog.require_owner(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        start,end=parse_range(str(self.registration))
        vote_start,vote_end=parse_range(str(self.voting))
        schedule=dict(registration_start=start,registration_end=end,debate=parse_kst(str(self.debate)+' 00:00'),
            campaign_end=parse_kst(str(self.campaign)),vote_start=vote_start,vote_end=vote_end,result=parse_kst(str(self.result)))
        async with self.cog.lock:
            ident=create_rerun(self.cog.db,self.election,schedule,self.refund,interaction.user.id,int(time.time()))
        await interaction.followup.send(f'재선거 #{ident}을 개설했습니다. 새 등록·동의·등록비 절차를 사용하며 원래 임기 종료일을 유지합니다.',ephemeral=True)
        await self.cog.show_rerun(interaction,self.election)

    async def on_error(self,interaction,error):
        """재선거 일정·정산 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class RerunFeeChoice(discord.ui.View):
    """기존 등록비 정산을 자동 추정하지 않고 소유자가 명시적으로 선택한다."""

    def __init__(self,cog,election):
        """선택하지 않은 정산 기본값을 적용하지 않는다."""
        super().__init__(timeout=180)
        self.cog,self.election=cog,election
        menu=discord.ui.Select(placeholder='기존 유효 후보 등록비 처리 선택',options=[
            discord.SelectOption(label='미반환액 전액 신규 발행 정산',value='refund',description='이미 반환한 금액 제외, 사퇴·박탈·공약 미제출 제외'),
            discord.SelectOption(label='기존 금융 원장 유지',value='preserve',description='지금 추가 환급하지 않고 기존 납부·반환 기록 유지')])
        menu.callback=self.choose
        self.add_item(menu)

    async def choose(self,interaction):
        """실제 선택과 원래 선거를 고정한 일정 입력 창을 연다."""
        self.cog.require_owner(interaction)
        value=interaction.data['values'][0]
        if value not in ('refund','preserve'):
            raise ValueError('기존 금융 처리 방식을 선택하세요.')
        await interaction.response.send_modal(RerunScheduleModal(self.cog,self.election,value=='refund'))

    async def on_error(self,interaction,error,item):
        """반환 선택 권한 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class ElectionRerunView(discord.ui.View):
    """원선거별 무효·새 일정·후속 조회 버튼을 재시작 후 복원한다."""

    def __init__(self,cog,election):
        """원선거 ID를 버튼에 고정한다."""
        super().__init__(timeout=None)
        self.cog,self.election=cog,election
        for key,label,callback in (('void','원장 보존 무효 확정',self.invalidate),('rerun','재선거 일정 설정',self.schedule),('current','후속 재선거 조회',self.current)):
            button=discord.ui.Button(label=label,style=discord.ButtonStyle.danger if key=='void' else discord.ButtonStyle.secondary,
                custom_id=f'nexus:election-rerun:{election}:{key}')
            button.callback=callback
            self.add_item(button)

    async def invalidate(self,interaction):
        """무효 사유와 확인 문구를 입력받는다."""
        self.cog.require_owner(interaction)
        await interaction.response.send_modal(InvalidateElectionModal(self.cog,self.election))

    async def schedule(self,interaction):
        """무효 상태와 잔여 임기를 확인한 뒤 명시적 금융 선택을 받는다."""
        self.cog.require_owner(interaction)
        row=self.cog.db.execute('SELECT * FROM elections WHERE id=?',(self.election,)).fetchone()
        if not row or row['status']!='void' or row['term_end']<=int(time.time()):
            raise ValueError('무효 확정되어 원래 임기가 남은 선거만 재실시할 수 있습니다.')
        await interaction.response.send_message('새 선거에는 새 후보 동의·등록비 절차를 적용합니다. 기존 유효 후보의 미반환액 처리를 선택하세요.',
            view=RerunFeeChoice(self.cog,self.election),ephemeral=True)

    async def current(self,interaction):
        """후속 선거를 별도의 현재 일정·버튼으로 조회한다."""
        self.cog.require_owner(interaction)
        row=self.cog.db.execute("SELECT * FROM elections WHERE source_election_id=? AND contest_kind='rerun' ORDER BY id DESC LIMIT 1",(self.election,)).fetchone()
        if row is None:
            raise ValueError('아직 후속 재선거가 없습니다.')
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.bot.get_cog('ElectionRuntime').info_cycle(interaction,row['election_type'],row['cycle_key'])

    async def on_error(self,interaction,error,item):
        """대상 선거·권한 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class RerunElectionPicker(discord.ui.View):
    """선거 주기 안의 대상 선거를 명확히 고르는 소유자 화면이다."""

    def __init__(self,cog,rows):
        """득표는 읽지 않고 선거 이름·상태만 선택 목록에 넣는다."""
        super().__init__(timeout=180)
        self.cog=cog
        select=discord.ui.Select(placeholder='무효·재선거 관리 대상 선거',options=[
            discord.SelectOption(label=f'#{r["id"]} {r["name"]}'[:100],description=f'현재 상태: {r["status"]}',value=str(r['id'])) for r in rows[:25]])
        select.callback=self.choose
        self.add_item(select)

    async def choose(self,interaction):
        """현재 소유자에게만 해당 선거의 원장 보존 관리 화면을 연다."""
        self.cog.require_owner(interaction)
        await self.cog.show_rerun(interaction,int(interaction.data['values'][0]))

    async def on_error(self,interaction,error,item):
        """관리 대상 선택 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)
