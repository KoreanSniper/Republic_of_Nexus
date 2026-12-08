"""선거 후보 등록·공동 공약·러닝메이트 우편과 동의 버튼을 제공한다."""

import asyncio
from datetime import datetime
import json
import logging
import time

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.embed import create_embed
from util.economy import KST
from util.election_schedule import KINDS,load_elections,upcoming_schedule
from util.election_candidates import (migrate_candidates,ensure_elections,select_contest,registration_open,
    candidate_eligible,OFFICES,propose_candidate,decide_candidate,own_candidate,withdraw_candidate,
    set_pledges,reconcile_candidates,refund_registration_fees,stop_candidate)
from cogs.parties import safe,KIND_NAMES

LOGGER=logging.getLogger(__name__)
STATUS={'pending':'동의 대기','accepted':'등록 완료','rejected':'거절 / 취소','expired':'등록 기한 만료'}


class CandidateConsent(discord.ui.View):
    """후보 조별 등록비 동의를 저장된 요청 번호에 연결한다."""

    def __init__(self,cog,ident):
        """재시작해도 같은 요청을 확인할 수 있는 고정 ID를 만든다."""
        super().__init__(timeout=None)
        self.cog,self.ident=cog,ident
        for accept,label,style in ((True,'동의하고 등록',discord.ButtonStyle.success),(False,'거절 / 신청 취소',discord.ButtonStyle.danger)):
            button=discord.ui.Button(label=label,style=style,custom_id=f'nexus:candidate:{ident}:{int(accept)}')
            button.callback=self.accept if accept else self.reject
            self.add_item(button)
        button=discord.ui.Button(label='공약 전문',style=discord.ButtonStyle.secondary,custom_id=f'nexus:candidate:{ident}:pledges',row=1)
        button.callback=self.pledges
        self.add_item(button)

    async def pledges(self,interaction):
        """긴 공약도 생략 없이 본인 동의 요청에서 확인할 수 있게 한다."""
        self.cog.require(interaction)
        row=db.execute('SELECT * FROM candidate_requests WHERE id=?',(self.ident,)).fetchone()
        if row is None or interaction.user.id not in (row['actor_id'],row['partner_id']):
            raise ValueError('본인의 후보 요청이 아닙니다.')
        await interaction.response.defer(ephemeral=True,thinking=True)
        content=safe(row['pledges']) if row['pledges'] else '공약 미제출'
        await self.cog.bot.get_cog('Economy').send_pages(interaction,'🗳️ 공동 공약 전문',[content[index:index+3000] for index in range(0,len(content),3000)])

    async def accept(self,interaction):
        """단독 후보 본인 또는 러닝메이트의 최종 동의를 처리한다."""
        await self.cog.decide(interaction,self.ident,True)

    async def reject(self,interaction):
        """당사자만 아직 결제하지 않은 요청을 거절할 수 있게 한다."""
        await self.cog.decide(interaction,self.ident,False)

    async def on_error(self,interaction,error,item):
        """동의 오류를 기존 경제 안내로 비공개 처리한다."""
        await self.cog.error(interaction,error)


class CandidateModal(discord.ui.Modal,title='후보 등록 신청'):
    """필수 슬래시 인자를 추가하지 않고 분담금과 초기 공약을 입력받는다."""

    def __init__(self,cog,user,election,partner=None):
        """러닝메이트가 있는 경우 본인이 직접 분담금을 결정하도록 한다."""
        super().__init__()
        self.cog,self.user,self.election,self.partner=cog,user,election['id'],partner
        self.fee=cog.config()['fees'][election['election_type']]
        self.share=None
        if partner is not None:
            self.share=discord.ui.TextInput(label=f'총 등록비 {self.fee:,} Nex 중 본인 분담금',placeholder='0 이상의 정수 Nex',max_length=13)
            self.add_item(self.share)
        self.pledges=discord.ui.TextInput(label='공동 공약 (추후 /선거 공약으로 제출 가능)',required=False,max_length=3000,style=discord.TextStyle.paragraph)
        self.add_item(self.pledges)

    async def on_submit(self,interaction):
        """실제 두 시민을 다시 조회한 뒤 아직 결제하지 않은 요청을 저장한다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        if interaction.user.id!=self.user:
            raise ValueError('본인의 등록 신청이 아닙니다.')
        await self.cog.citizen(self.user)
        if self.partner is not None:
            await self.cog.citizen(self.partner)
        if self.share is not None and (not str(self.share).isascii() or not str(self.share).isdecimal()):
            raise ValueError('분담금은 0 이상의 정수로 입력하세요.')
        share=int(str(self.share)) if self.share is not None else self.fee
        async with self.cog.lock:
            ident=propose_candidate(db,self.election,self.user,self.partner,share,str(self.pledges),f'candidate-proposal:{interaction.id}',int(time.time()),self.cog.config())
        await interaction.followup.send(embed=self.cog.request_embed(ident),view=self.cog.request_view(ident),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def on_error(self,interaction,error):
        """모달 오류도 결제 없이 이해하기 쉬운 안내로 반환한다."""
        await self.cog.error(interaction,error)


class RunningMateSelect(discord.ui.View):
    """주후보가 상대방을 지정하고 비용 합의를 요청하는 준비 화면이다."""

    def __init__(self,cog,user,election):
        """미제출 선택 화면은 짧게 유지하고 제출 후 요청은 DB에 저장한다."""
        super().__init__(timeout=180)
        self.cog,self.user,self.election=cog,user,election

    async def interaction_check(self,interaction):
        """본인과 지정 서버만 준비 화면을 조작할 수 있게 한다."""
        self.cog.require(interaction)
        return interaction.user.id==self.user

    @discord.ui.select(cls=discord.ui.UserSelect,placeholder='러닝메이트 시민 선택',min_values=1,max_values=1)
    async def partner(self,interaction,select):
        """러닝메이트 선택 후 분담금 입력 모달을 연다."""
        member=select.values[0]
        if member.bot or member.id==self.user:
            raise ValueError('봇이나 자신을 러닝메이트로 지정할 수 없습니다.')
        await interaction.response.send_modal(CandidateModal(self.cog,self.user,self.election,member.id))

    async def on_error(self,interaction,error,item):
        """대상 선택 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class WithdrawConfirmation(discord.ui.View):
    """특정 후보 조의 사퇴만 확정하는 영구 확인 버튼이다."""

    def __init__(self,cog,user,candidate,election):
        """이전 화면으로 새 후보를 사퇴시키지 않도록 고유 후보 번호를 고정한다."""
        super().__init__(timeout=None)
        self.cog,self.user,self.candidate,self.election=cog,user,candidate,election
        button=discord.ui.Button(label='조 전체 사퇴 확정',style=discord.ButtonStyle.danger,custom_id=f'nexus:candidate:withdraw:{candidate}:{user}')
        button.callback=self.confirm
        self.add_item(button)

    async def confirm(self,interaction):
        """본인 사퇴로 조 전체가 해제되며 등록비는 반환하지 않는다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        if interaction.user.id!=self.user:
            raise ValueError('본인의 사퇴 화면이 아닙니다.')
        await self.cog.citizen(self.user)
        async with self.cog.lock:
            withdraw_candidate(db,self.election,self.user,f'candidate-withdraw:{self.candidate}:{self.user}',int(time.time()),self.candidate)
        await interaction.followup.send('해당 후보 조 전체가 사퇴했습니다. 등록비는 반환하지 않습니다.',ephemeral=True)

    async def on_error(self,interaction,error,item):
        """사퇴 확인 오류를 비공개로 전달한다."""
        await self.cog.error(interaction,error)


class ElectionInbox(discord.ui.View):
    """기존 정당 우편과 후보 동의 우편을 하나의 개인 목록으로 보여준다."""

    def __init__(self,cog,user,page=0):
        """우편을 최신순 25개로 나누며 기존 우편 기록을 변경하지 않는다."""
        super().__init__(timeout=180)
        self.cog,self.user,self.page=cog,user,max(0,page)
        law_mail=bool(db.execute("SELECT 1 FROM pragma_table_info('mailbox_messages') WHERE name='law_report_id'").fetchone())
        law_union=" UNION ALL SELECT 'l',law_report_id,'law_notice','notice',MAX(created_at) FROM mailbox_messages WHERE recipient_id=? AND law_report_id IS NOT NULL GROUP BY law_report_id" if law_mail else ''
        parameters=[user,user,user]+([user] if law_mail else [])+[self.page*25]
        rows=db.execute('''SELECT 'p' AS source,r.id AS number,r.kind AS label,r.status,r.created_at
            FROM party_requests r JOIN party_consents c ON c.request_id=r.id WHERE c.user_id=?
            UNION ALL SELECT 'c',r.id,'candidate',r.status,r.created_at FROM candidate_requests r
            WHERE r.actor_id=? OR r.partner_id=?'''+law_union+' ORDER BY created_at DESC,number DESC LIMIT 25 OFFSET ?',parameters).fetchall()
        if rows:
            labels={**KIND_NAMES,'law_notice':'선거법 통지','candidate':'후보 등록 동의'}
            select=discord.ui.Select(placeholder='정당·후보·선거법 우편',options=[discord.SelectOption(label=f'#{r["number"]} {labels.get(r["label"],"우편")} · {STATUS.get(r["status"],r["status"])}'[:100],value=f'{r["source"]}:{r["number"]}') for r in rows])
            select.callback=self.open_request
            self.add_item(select)

    async def interaction_check(self,interaction):
        """우편 수신자와 서버를 검사한다."""
        self.cog.require(interaction)
        return interaction.user.id==self.user

    async def open_request(self,interaction):
        """수신자가 맞는 요청만 현재 DB 상태로 표시한다."""
        source,value=interaction.data['values'][0].split(':',1)
        ident=int(value)
        if source=='l':
            if not db.execute('SELECT 1 FROM mailbox_messages WHERE recipient_id=? AND law_report_id=?',(self.user,ident)).fetchone():
                raise ValueError('본인의 선거법 통지가 아닙니다.')
            await self.cog.bot.get_cog('ElectionLaw').show_case(interaction,ident)
            return
        if source=='p':
            if not db.execute('SELECT 1 FROM party_consents WHERE request_id=? AND user_id=?',(ident,self.user)).fetchone():
                raise ValueError('본인 우편이 아닙니다.')
            service=self.cog.bot.get_cog('Parties')
        elif source=='c':
            if not db.execute('SELECT 1 FROM candidate_requests WHERE id=? AND (actor_id=? OR partner_id=?)',(ident,self.user,self.user)).fetchone():
                raise ValueError('본인 우편이 아닙니다.')
            service=self.cog
        else:
            raise ValueError('알 수 없는 우편입니다.')
        await interaction.response.send_message(embed=service.request_embed(ident),view=service.request_view(ident),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label='이전',style=discord.ButtonStyle.secondary)
    async def previous(self,interaction,button):
        """이전 정당·후보 우편 페이지를 연다."""
        await interaction.response.edit_message(view=ElectionInbox(self.cog,self.user,max(0,self.page-1)))

    @discord.ui.button(label='다음',style=discord.ButtonStyle.secondary)
    async def following(self,interaction,button):
        """우편이 존재하는 범위에서만 다음 페이지로 이동한다."""
        count=db.execute('SELECT count(*) FROM party_consents WHERE user_id=?',(self.user,)).fetchone()[0]
        count+=db.execute('SELECT count(*) FROM candidate_requests WHERE actor_id=? OR partner_id=?',(self.user,self.user)).fetchone()[0]
        if db.execute("SELECT 1 FROM pragma_table_info('mailbox_messages') WHERE name='law_report_id'").fetchone():
            count+=db.execute('SELECT COUNT(DISTINCT law_report_id) FROM mailbox_messages WHERE recipient_id=?',(self.user,)).fetchone()[0]
        await interaction.response.edit_message(view=ElectionInbox(self.cog,self.user,min(self.page+1,max(0,(count-1)//25))))

    async def on_error(self,interaction,error,item):
        """우편 오류를 기존 경제 안내에 연결한다."""
        await self.cog.error(interaction,error)


class ElectionCandidates(commands.Cog):
    """후보 처리기를 경제 잠금·기존 시민권·영구 View와 연결한다."""

    def __init__(self,bot):
        """프로세스 안의 공유 경제 잠금과 소유 View를 준비한다."""
        self.bot,self.lock=bot,bot.get_cog('Economy').lock
        self.views={}
        self.withdraw_views={}
        self.cycle=None

    def config(self):
        """공개 선거 설정을 필요 시 다시 읽는다."""
        return load_elections()

    def require(self,interaction):
        """지정 서버의 실제 사용자만 명령과 버튼을 사용할 수 있게 한다."""
        self.bot.get_cog('Economy').require_guild(interaction)

    async def citizen(self,user):
        """기존 정당 처리기의 현재 시민권·재적·계좌 확인을 재사용한다."""
        return await self.bot.get_cog('Parties').citizen(user)

    async def error(self,interaction,error):
        """후보 기능의 오류도 기존 경제 안내로 전달한다."""
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    async def cog_load(self):
        """마이그레이션·기한 복구·버튼 재등록 후 주기 작업을 시작한다."""
        migrate_candidates(db)
        self.cycle=ensure_elections(db,int(time.time()),self.config())
        reconcile_candidates(db,int(time.time()))
        for row in db.execute('SELECT id FROM candidate_requests').fetchall():
            self.request_view(row['id'])
        for row in db.execute('SELECT * FROM candidates WHERE protocol_version=1').fetchall():
            for user in (row['user_id'],row['running_mate_id']):
                if user is not None:
                    self.withdraw_view(user,row['id'],row['election_id'])
        self.worker.start()

    def cog_unload(self):
        """소유 작업과 View만 종료한다."""
        self.worker.cancel()
        for view in [*self.views.values(),*self.withdraw_views.values()]:
            view.stop()

    def request_view(self,ident):
        """후보 동의 요청을 영구 View로 한 번만 등록한다."""
        if ident not in self.views:
            self.views[ident]=CandidateConsent(self,ident)
            self.bot.add_view(self.views[ident])
        return self.views[ident]

    def withdraw_view(self,user,candidate,election):
        """동일 후보·시민의 사퇴 버튼을 재시작 후에도 다시 연결한다."""
        key=(user,candidate)
        if key not in self.withdraw_views:
            self.withdraw_views[key]=WithdrawConfirmation(self,user,candidate,election)
            self.bot.add_view(self.withdraw_views[key])
        return self.withdraw_views[key]

    def request_embed(self,ident):
        """각 후보의 직책·분담금·공약·미결제 상태를 명확히 보여준다."""
        row=db.execute('SELECT r.*,e.name,e.election_type,e.registration_end FROM candidate_requests r JOIN elections e ON e.id=r.election_id WHERE r.id=?',(ident,)).fetchone()
        if row is None:
            raise ValueError('후보 등록 요청이 없습니다.')
        embed=create_embed(f'🗳️ 후보 등록 동의 · #{ident}',safe(row['name']),discord.Color(0x3498DB))
        if row['election_type']=='president':
            labels=('대통령','부통령')
        elif row['election_type']=='parliament':
            labels=('국회의장','국회부의장')
        else:
            labels=('도지사',)
        embed.add_field(name=labels[0],value=f'<@{row["actor_id"]}>\n분담금 **{row["actor_fee"]:,} Nex**',inline=True)
        if row['partner_id'] is not None:
            embed.add_field(name=labels[1],value=f'<@{row["partner_id"]}>\n분담금 **{row["total_fee"]-row["actor_fee"]:,} Nex**',inline=True)
        embed.add_field(name='상태',value=STATUS.get(row['status'],row['status']),inline=False)
        if row['candidate_id'] is not None:
            candidate=db.execute('SELECT candidate_status FROM candidates WHERE id=?',(row['candidate_id'],)).fetchone()
            state={'registered':'등록 유지','withdrawn':'조 전체 사퇴','disqualified':'자격 상실','no_pledge':'공약 미제출 사퇴','winner':'당선','loser':'낙선'}
            embed.add_field(name='현재 후보 상태',value=state.get(candidate['candidate_status'],candidate['candidate_status']),inline=False)
            payments=db.execute('SELECT * FROM candidate_fee_payments WHERE candidate_id=? ORDER BY user_id',(row['candidate_id'],)).fetchall()
            lines=[]
            for payment in payments:
                suffix='최종 결과 전 반환 대기'
                if payment['refunded_tenths'] is not None:
                    whole,fraction=divmod(payment['refunded_tenths'],10)
                    suffix=f'반환 확정 {whole}.{fraction} Nex · 계좌 지급 {payment["paid_refund"]:,} Nex'
                lines.append(f'<@{payment["user_id"]}> · 납부 {payment["amount"]:,} Nex\n{suffix}')
            embed.add_field(name='납부자별 정산',value='\n'.join(lines) or '납부 내역 없음',inline=False)
        embed.add_field(name='등록 기한',value=f'<t:{row["registration_end"]}:F>',inline=False)
        embed.add_field(name='등록비 처리',value='최종 동의 후 각자의 계좌에서 소각합니다.\n당선 100% · 정상 완주 낙선 50% 신규 발행 반환\n사퇴·공약 미제출·자격 박탈은 반환하지 않습니다.',inline=False)
        content=safe(row['pledges']) if row['pledges'] else '미제출 · 선거운동 종료까지 최소 1개 필요'
        embed.description+='\n\n**공동 공약**\n'+content[:3000]+('\n… 아래 공약 전문 버튼에서 전체 내용을 확인하세요.' if len(content)>3000 else '')
        embed.set_footer(text='Nexus | 신청자는 제출 시 동의 · 러닝메이트는 본인 우편에서 최종 동의')
        return embed

    async def begin(self,interaction,kind):
        """주후보 자격과 기간을 확인한 후 러닝메이트 또는 단독 신청을 받는다."""
        self.require(interaction)
        config=self.config()
        election=select_contest(db,kind,interaction.user.id,int(time.time()),config)
        registration_open(election,int(time.time()))
        candidate_eligible(db.cursor(),interaction.user.id,election,OFFICES[kind][0],int(time.time()),config)
        if kind=='governor':
            await interaction.response.send_modal(CandidateModal(self,interaction.user.id,election))
        else:
            await interaction.response.send_message(embed=create_embed('🗳️ 러닝메이트 선택',
                f'{KINDS[kind]} 선거입니다. 본인은 앞 직책, 상대방은 뒤 직책으로 등록됩니다.\n두 시민 모두 출마 자격과 같은 정당 또는 무소속 조건을 충족해야 합니다.\n아직 결제하지 않으며 상대방의 우편 동의 후 등록합니다.'),
                view=RunningMateSelect(self,interaction.user.id,dict(election)),ephemeral=True)

    async def decide(self,interaction,ident,accept):
        """수신자와 두 시민의 현재 역할을 확인한 뒤 실제 등록을 확정한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        row=db.execute('SELECT * FROM candidate_requests WHERE id=?',(ident,)).fetchone()
        if row is None or interaction.user.id not in (row['actor_id'],row['partner_id']):
            raise ValueError('본인에게 도착한 후보 요청이 아닙니다.')
        if row['status']=='pending':
            for user in ((row['actor_id'],row['partner_id']) if accept else (interaction.user.id,)):
                if user is not None:
                    await self.citizen(user)
        async with self.lock:
            decide_candidate(db,ident,interaction.user.id,accept,int(time.time()),self.config())
        await interaction.followup.send(embed=self.request_embed(ident),view=self.request_view(ident),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def withdraw(self,interaction,kind):
        """등록비 미반환과 조 전체 사퇴를 먼저 확인하도록 한다."""
        self.require(interaction)
        election=select_contest(db,kind,interaction.user.id,int(time.time()),self.config(),purpose='active')
        row=own_candidate(db.cursor(),election['id'],interaction.user.id)
        await interaction.response.send_message(embed=create_embed('⚠️ 후보 조 사퇴 확인',
            '한 명이 사퇴하면 러닝메이트 조 전체가 사퇴합니다. 등록비는 반환하지 않습니다.\n계속하려면 아래 버튼으로 확정하세요.'),
            view=self.withdraw_view(interaction.user.id,row['id'],election['id']),ephemeral=True)

    async def pledge(self,interaction,kind,message):
        """현재 시민권을 재검사하고 한국 날짜당 한 번 공동 공약을 저장한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.citizen(interaction.user.id)
        election=select_contest(db,kind,interaction.user.id,int(time.time()),self.config())
        async with self.lock:
            set_pledges(db,election['id'],interaction.user.id,message,f'candidate-pledge:{interaction.id}',int(time.time()))
        await interaction.followup.send('공동 공약을 저장했습니다. 최초 제출과 별도로 실제 내용 수정은 KST 기준 하루 한 번 가능합니다.',ephemeral=True)

    async def candidates(self,interaction,kind):
        """득표 정보를 포함하지 않고 후보 기호·정당·조·공약만 페이지로 보여준다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        election=select_contest(db,kind,interaction.user.id,int(time.time()),self.config(),purpose='active')
        rows=db.execute('SELECT c.*,p.name AS party_name FROM candidates c LEFT JOIN parties p ON p.id=c.party_id WHERE c.election_id=? AND c.is_active=1 ORDER BY c.candidate_number',(election['id'],)).fetchall()
        if election['status']=='runoff':
            finalists={r[0] for r in db.execute('SELECT candidate_id FROM election_ballot_options WHERE election_id=? AND round_no=2',(election['id'],))}
            rows=[r for r in rows if r['id'] in finalists]
        lines=[]
        for row in rows:
            ticket=f'<@{row["user_id"]}>'+(f' · <@{row["running_mate_id"]}>' if row['running_mate_id'] else '')
            lines.append(f'**기호 {row["candidate_number"]}** · {safe(row["party_name"] or "무소속")}\n{ticket}')
            content=safe(row['pledges']) if row['pledges'] else '공약 미제출'
            lines.extend(content[index:index+3000] for index in range(0,len(content),3000))
        await self.bot.get_cog('Economy').send_pages(interaction,f'🗳️ {election["name"]} 후보',lines)

    @commands.Cog.listener()
    async def on_member_update(self,before,after):
        """시민 역할을 상실한 등록 후보의 조를 자동 자격 상실 처리한다."""
        if after.guild.id!=self.bot.target_guild.id or after.bot:
            return
        if self.bot.citizen_role_id in {r.id for r in before.roles} and self.bot.citizen_role_id not in {r.id for r in after.roles}:
            await self.invalidate_member(after.id,'실제 시민 역할 상실')

    @commands.Cog.listener()
    async def on_member_remove(self,member):
        """국외 이주로 시민 자격을 상실하면 후보 조를 해제한다."""
        if member.guild.id==self.bot.target_guild.id and not member.bot:
            await self.invalidate_member(member.id,'국외 이주로 후보 자격 상실')

    async def invalidate_member(self,user,reason):
        """해당 시민이 포함된 미마감 후보 조만 보존형으로 비활성화한다."""
        from util.moderation import transaction
        async with self.lock:
            with transaction(db) as cursor:
                has_runoff=cursor.execute("SELECT 1 FROM pragma_table_info('elections') WHERE name='runoff_end'").fetchone()
                deadline='COALESCE(e.runoff_end,e.vote_end)' if has_runoff else 'e.vote_end'
                extra=''
                if cursor.execute("SELECT 1 FROM sqlite_master WHERE name='election_ballot_options' AND type='table'").fetchone():
                    extra=" AND (e.status!='runoff' OR EXISTS(SELECT 1 FROM election_ballot_options o WHERE o.election_id=e.id AND o.round_no=2 AND o.candidate_id=c.id))"
                rows=cursor.execute(f'''SELECT c.id FROM candidates c JOIN elections e ON e.id=c.election_id
                    WHERE c.is_active=1 AND c.protocol_version=1 AND (c.user_id=? OR c.running_mate_id=?)
                    AND {deadline}>? AND e.finalized_at IS NULL'''+extra,(user,user,int(time.time()))).fetchall()
                for row in rows:
                    stop_candidate(cursor,row['id'],'disqualified',reason,user,int(time.time()))

    @tasks.loop(seconds=30)
    async def worker(self):
        """누락 공약·동의 만료와 최종 확정 선거의 등록비 반환을 복구한다."""
        try:
            async with self.lock:
                config=self.config()
                schedule=upcoming_schedule(int(time.time()),config)
                cycle=datetime.fromtimestamp(schedule['vote_start'],KST).strftime('%Y-%m')
                if self.cycle!=cycle:
                    self.cycle=ensure_elections(db,int(time.time()),config)
                reconcile_candidates(db,int(time.time()))
                for row in db.execute("SELECT id FROM elections WHERE cycle_key IS NOT NULL AND status='finalized' AND finalized_at IS NOT NULL").fetchall():
                    refund_registration_fees(db,row['id'],int(time.time()))
        except Exception:
            LOGGER.exception('후보 자격·등록비 반환 복구 실패')


async def setup(bot):
    """후보 기능과 영구 동의를 공식 슬래시 등록과 분리하여 시작한다."""
    await bot.add_cog(ElectionCandidates(bot))
