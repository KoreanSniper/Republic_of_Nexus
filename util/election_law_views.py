"""선거법 신고·증거 확인·최종 승인·이의제기 화면을 제공한다."""

import json
import time

import discord

from util.election_law import LAW_NAMES,report_violation,lodge_appeal,resolve_appeal
from util.moderation import transaction


class LawReportModal(discord.ui.Modal,title='선거법 위반 신고'):
    """선택한 조항에 관한 사유와 실제 증거 참조를 접수한다."""

    def __init__(self,cog,election,code):
        """선거·조항을 고정하고 대상 ID·설명·자료를 받는다."""
        super().__init__()
        self.cog,self.election,self.code=cog,election,code
        self.target=discord.ui.TextInput(label='신고 대상 사용자 ID',max_length=20)
        self.reason=discord.ui.TextInput(label=LAW_NAMES[code]+' · 신고 사유',style=discord.TextStyle.paragraph,max_length=2000)
        self.evidence=discord.ui.TextInput(label='전체 대화 화면 등 증거 HTTPS 참조',style=discord.TextStyle.paragraph,max_length=4000,
            placeholder='관련 없는 개인정보는 가릴 수 있습니다. 명령 변경·중복 클릭만으로 부정 투표라 단정하지 마세요.')
        for item in (self.target,self.reason,self.evidence):
            self.add_item(item)

    async def on_submit(self,interaction):
        """현재 시민의 신고를 접수하며 즉시 제재하지 않는다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.bot.get_cog('Parties').citizen(interaction.user.id)
        target=str(self.target).strip()
        if not target.isascii() or not target.isdigit():
            raise ValueError('대상 사용자 ID는 숫자로 입력하세요.')
        async with self.cog.lock:
            ident=report_violation(self.cog.db,self.election,interaction.user.id,int(target),self.code,
                str(self.reason),str(self.evidence),interaction.channel_id,int(time.time()))
        await self.cog.show_case(interaction,ident)

    async def on_error(self,interaction,error):
        """신고 입력 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class LawCodeSelect(discord.ui.View):
    """공식 조항 중 하나를 골라 신고 모달을 연다."""

    def __init__(self,cog,election):
        """새 명령 이름을 만들지 않고 조회 화면의 선택 목록으로 연결한다."""
        super().__init__(timeout=180)
        self.cog,self.election=cog,election
        select=discord.ui.Select(placeholder='신고할 선거법 조항',options=[discord.SelectOption(label=name,value=code) for code,name in LAW_NAMES.items()])
        select.callback=self.choose
        self.add_item(select)

    async def choose(self,interaction):
        """선택한 조항과 원래 선거에 한해 신고 입력을 받는다."""
        self.cog.require(interaction)
        code=interaction.data['values'][0]
        if code not in LAW_NAMES:
            raise ValueError('공식 선거법 조항을 선택하세요.')
        await interaction.response.send_modal(LawReportModal(self.cog,self.election,code))

    async def on_error(self,interaction,error,item):
        """조항 선택 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class LawHub(discord.ui.View):
    """기존 선거 정보에서 신고와 본인 사건·이의 목록을 연다."""

    def __init__(self,cog,election):
        """선거 ID를 영구 버튼에 고정하여 재시작 후 복원한다."""
        super().__init__(timeout=None)
        self.cog,self.election=cog,election
        for key,label,callback in (('report','선거법 신고',self.report),('cases','내 사건·처분·이의',self.cases)):
            button=discord.ui.Button(label=label,style=discord.ButtonStyle.secondary,custom_id=f'nexus:law-hub:{election}:{key}')
            button.callback=callback
            self.add_item(button)

    async def report(self,interaction):
        """신고만으로 자동 처벌하지 않는다는 안내와 조항 목록을 연다."""
        self.cog.require(interaction)
        await interaction.response.send_message('검토 후 사실이 확인되어야 처벌합니다. 증거 부족만으로 신고자를 처벌하지 않습니다.',
            view=LawCodeSelect(self.cog,self.election),ephemeral=True)

    async def cases(self,interaction):
        """본인 사건과 권한 있는 담당자의 전체 사건 목록을 표시한다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.list_cases(interaction,0)

    async def on_error(self,interaction,error,item):
        """허브 권한 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class CaseList(discord.ui.View):
    """열람자마다 접근 가능한 사건만 25개씩 선택한다."""

    def __init__(self,cog,user,rows,page,has_next):
        """조회자의 사건 ID만 임시 메뉴에 연결한다."""
        super().__init__(timeout=180)
        self.cog,self.user,self.page,self.has_next=cog,user,page,has_next
        if rows:
            select=discord.ui.Select(placeholder='선거법 사건 선택',options=[discord.SelectOption(
                label=f'#{r["id"]} · {LAW_NAMES[r["law_code"]]} · {r["status"]}'[:100],value=str(r['id'])) for r in rows])
            select.callback=self.choose
            self.add_item(select)

    async def interaction_check(self,interaction):
        """원래 조회자가 아닌 사용자는 목록을 조작하지 못하게 한다."""
        self.cog.require(interaction)
        if interaction.user.id!=self.user:
            await interaction.response.send_message('본인의 사건 목록에서 이용하세요.',ephemeral=True)
            return False
        return True

    async def choose(self,interaction):
        """사건을 열 때도 현재 열람 권한을 다시 검사한다."""
        await self.cog.show_case(interaction,int(interaction.data['values'][0]))

    @discord.ui.button(label='이전',style=discord.ButtonStyle.secondary,row=1)
    async def previous(self,interaction,button):
        """이전 사건 페이지를 조회한다."""
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.list_cases(interaction,max(0,self.page-1))

    @discord.ui.button(label='다음',style=discord.ButtonStyle.secondary,row=1)
    async def following(self,interaction,button):
        """다음 사건이 있는 경우에만 페이지를 이동한다."""
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.list_cases(interaction,self.page+1 if self.has_next else self.page)

    async def on_error(self,interaction,error,item):
        """사건 목록 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class VerdictModal(discord.ui.Modal,title='증거 검토 결과 작성'):
    """실제 검토 사실과 선택적 중대 처분을 최종 승인 전에 입력한다."""

    def __init__(self,cog,report,confirmed):
        """조항·검토 설명·추가 환수 대상을 명시적인 입력으로 받는다."""
        super().__init__()
        self.cog,self.ident,self.confirmed=cog,report['id'],confirmed
        self.clause=discord.ui.TextInput(label='최종 심사 조항',default=LAW_NAMES[report['law_code']],max_length=100)
        self.facts=discord.ui.TextInput(label='실제 확인한 사실·결정 이유',style=discord.TextStyle.paragraph,max_length=2000)
        self.evidence=discord.ui.TextInput(label='실제 검토한 증거 HTTPS 참조와 설명',style=discord.TextStyle.paragraph,max_length=4000)
        self.flags=discord.ui.TextInput(label='해당할 때만: 고의, 중대, 자격박탈',required=False,max_length=100)
        self.options=discord.ui.TextInput(label='추가 환수·권한·정당 대상 JSON (선택)',style=discord.TextStyle.paragraph,
            required=False,max_length=3000,placeholder='{"recovery_nex":100,"revoke_roles":["역할ID"]}')
        for item in (self.clause,self.facts,self.evidence,self.flags,self.options):
            self.add_item(item)

    async def on_submit(self,interaction):
        """소유자만 구체적인 처분 미리보기를 저장하며 아직 집행하지 않는다."""
        self.cog.require_owner(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        clause=str(self.clause).strip()
        code=next((key for key,value in LAW_NAMES.items() if clause in (key,value)),None)
        if code is None:
            raise ValueError('공식 선거법 조항 이름을 입력하세요.')
        flags={value.strip() for value in str(self.flags).replace('，',',').split(',') if value.strip()}
        if flags-{'고의','중대','자격박탈'}:
            raise ValueError('선택 표시는 고의, 중대, 자격박탈 중 해당 항목만 입력하세요.')
        try:
            options=json.loads(str(self.options)) if str(self.options).strip() else {}
        except ValueError as error:
            raise ValueError('추가 집행 자료는 JSON 객체로 입력하세요.') from error
        if not isinstance(options,dict):
            raise ValueError('추가 집행 자료는 JSON 객체여야 합니다.')
        options.update(law_code=code,intentional='고의' in flags,severe='중대' in flags,disqualify='자격박탈' in flags)
        await self.cog.prepare_verdict(interaction,self.ident,self.confirmed,str(self.facts),str(self.evidence),options)

    async def on_error(self,interaction,error):
        """검토 자료의 형식·권한 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class VerdictConfirm(discord.ui.View):
    """저장한 검토 자료의 최종 실행을 서버 소유자에게만 허용한다."""

    def __init__(self,cog,draft):
        """영구 승인 버튼을 초안 ID에 고정한다."""
        super().__init__(timeout=None)
        self.cog,self.draft=cog,draft
        button=discord.ui.Button(label='검토 결과 최종 승인',style=discord.ButtonStyle.danger,custom_id=f'nexus:law-verdict:{draft}')
        button.callback=self.confirm
        self.add_item(button)

    async def confirm(self,interaction):
        """현재 소유자와 원래 초안을 다시 확인하여 한 번만 집행한다."""
        await self.cog.confirm_verdict(interaction,self.draft)

    async def on_error(self,interaction,error,item):
        """승인 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class AppealModal(discord.ui.Modal,title='선거법 처분 이의제기'):
    """대상 본인의 사유와 추가 자료를 기존 이의제기 원장에 보존한다."""

    def __init__(self,cog,ident):
        """재심 대상 사건을 고정한다."""
        super().__init__()
        self.cog,self.ident=cog,ident
        self.reason=discord.ui.TextInput(label='이의제기 사유',style=discord.TextStyle.paragraph,max_length=2000)
        self.evidence=discord.ui.TextInput(label='추가 자료 참조와 설명',style=discord.TextStyle.paragraph,max_length=4000,required=False)
        self.add_item(self.reason)
        self.add_item(self.evidence)

    async def on_submit(self,interaction):
        """대상 본인임을 원장에서 검사하고 이의를 중복 접수하지 않는다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.cog.lock:
            lodge_appeal(self.cog.db,self.ident,interaction.user.id,str(self.reason),str(self.evidence),int(time.time()))
        await self.cog.show_case(interaction,self.ident)

    async def on_error(self,interaction,error):
        """이의제기 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class AppealReviewModal(discord.ui.Modal,title='선거법 이의제기 재심'):
    """소유자가 유지·취소를 명시하고 그 근거를 기록한다."""

    def __init__(self,cog,ident):
        """현재 처분에 관한 재심 입력란을 만든다."""
        super().__init__()
        self.cog,self.ident=cog,ident
        self.decision=discord.ui.TextInput(label='원처분 유지 또는 취소',placeholder='유지 / 취소',max_length=2)
        self.reason=discord.ui.TextInput(label='검토한 자료와 재심 이유',style=discord.TextStyle.paragraph,max_length=2000)
        self.add_item(self.decision)
        self.add_item(self.reason)

    async def on_submit(self,interaction):
        """소유자의 명시적 재심을 확정하고 환불·복원 의무를 저장한다."""
        self.cog.require_owner(interaction)
        choice=str(self.decision).strip()
        if choice not in ('유지','취소'):
            raise ValueError('원처분 유지 또는 취소를 입력하세요.')
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.cog.effect_lock:
            async with self.cog.lock:
                resolve_appeal(self.cog.db,self.ident,interaction.user.id,choice=='유지',str(self.reason),int(time.time()))
        await self.cog.flush_effects()
        await self.cog.show_case(interaction,self.ident)

    async def on_error(self,interaction,error):
        """재심 입력 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class LawCaseView(discord.ui.View):
    """사건별 본문·검토·이의 버튼을 재시작 후에도 복원한다."""

    def __init__(self,cog,ident):
        """사건 번호를 영구 버튼에 고정하며 권한은 클릭 때마다 검사한다."""
        super().__init__(timeout=None)
        self.cog,self.ident=cog,ident
        for key,label,callback,row in (('full','내역·심사 자료',self.full,0),('confirmed','위반 확인 심사',self.confirmed,1),
            ('dismissed','위반 미확인 심사',self.dismissed,1),('appeal','대상 본인 이의제기',self.appeal,2),('review','소유자 재심',self.review,2),
            ('repair','대기 집행 자료 보완',self.repair,3),('rerun','대상 선거 무효·재선거',self.rerun,3)):
            button=discord.ui.Button(label=label,style=discord.ButtonStyle.secondary,custom_id=f'nexus:law-case:{ident}:{key}',row=row)
            button.callback=callback
            self.add_item(button)

    async def full(self,interaction):
        """접근 가능한 범위의 자료만 기존 비공개 페이지로 보여준다."""
        await self.cog.show_details(interaction,self.ident)

    async def verdict(self,interaction,confirmed):
        """서버 소유자만 실제 심사 모달을 연다."""
        self.cog.require_owner(interaction)
        report=self.cog.read_case(interaction,self.ident)
        if report['verdict_at'] is not None:
            raise ValueError('이미 심사가 확정되었습니다. 이의 재심 절차를 사용하세요.')
        await interaction.response.send_modal(VerdictModal(self.cog,report,confirmed))

    async def confirmed(self,interaction):
        """위반 확인 근거와 처분 미리보기를 작성한다."""
        await self.verdict(interaction,True)

    async def dismissed(self,interaction):
        """증거 부족 기각 근거를 작성하며 신고자를 자동 처벌하지 않는다."""
        await self.verdict(interaction,False)

    async def appeal(self,interaction):
        """본인의 확정 처분에 관한 이의제기 창을 연다."""
        report=self.cog.read_case(interaction,self.ident)
        if report['target_id']!=interaction.user.id:
            raise ValueError('대상 본인만 이의제기할 수 있습니다.')
        await interaction.response.send_modal(AppealModal(self.cog,self.ident))

    async def review(self,interaction):
        """소유자만 접수된 이의에 관한 재심 창을 연다."""
        self.cog.require_owner(interaction)
        await interaction.response.send_modal(AppealReviewModal(self.cog,self.ident))

    async def repair(self,interaction):
        """소유자만 미완료 집행의 실제 메시지·역할·정당 자료를 보완한다."""
        self.cog.require_owner(interaction)
        await interaction.response.send_modal(EffectRepairModal(self.cog,self.ident))

    async def rerun(self,interaction):
        """소유자만 이 사건이 참조하는 원선거의 기록 보존 관리 화면을 연다."""
        self.cog.require_owner(interaction)
        report=self.cog.read_case(interaction,self.ident)
        await self.cog.show_rerun(interaction,report['election_id'])

    async def on_error(self,interaction,error,item):
        """사건 열람·처분 권한 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class EffectRepairModal(discord.ui.Modal,title='대기 집행 자료 보완'):
    """이미 확정한 금액·기간·대상은 바꾸지 않고 외부 집행 참조만 보완한다."""

    def __init__(self,cog,report):
        """담당자 자료 페이지의 집행 번호와 보완할 명시적 자료를 받는다."""
        super().__init__()
        self.cog,self.report=cog,report
        self.effect=discord.ui.TextInput(label='보완할 집행 번호',max_length=20)
        self.data=discord.ui.TextInput(label='보완 자료 JSON (links / roles / reference)',style=discord.TextStyle.paragraph,max_length=3000)
        self.reason=discord.ui.TextInput(label='실제 확인한 자료와 보완 이유',style=discord.TextStyle.paragraph,max_length=1000)
        for item in (self.effect,self.data,self.reason):
            self.add_item(item)

    async def on_submit(self,interaction):
        """현재 소유자·사건·집행 종류를 재검사하여 복구 자료만 수정한다."""
        self.cog.require_owner(interaction)
        value=str(self.effect).strip()
        if not value.isascii() or not value.isdigit():
            raise ValueError('집행 번호는 숫자로 입력하세요.')
        try:
            values=json.loads(str(self.data))
        except ValueError as error:
            raise ValueError('보완 자료를 JSON 객체로 입력하세요.') from error
        if not isinstance(values,dict):
            raise ValueError('보완 자료는 JSON 객체여야 합니다.')
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.repair_effect(interaction,self.report,int(value),values,str(self.reason))
        await self.cog.flush_effects()
        await self.cog.show_case(interaction,self.report)

    async def on_error(self,interaction,error):
        """자료 보완 권한·형식 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)
