"""공식 정당 명령과 재시작 가능한 동의·해산 투표 화면을 연결한다."""

import asyncio
import json
import logging
import time

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.embed import create_embed
from util.economy import active_account
from util.election_schedule import load_elections
from util.parties import (migrate_parties,membership,party,propose_founding,propose_party,
    decide_request,finish_dissolutions,change_membership,edit_party,donate_party)

LOGGER=logging.getLogger(__name__)
KIND_NAMES={'found':'공동 창당 동의','invite':'정당 초대','transfer':'대표 권한 양도','dissolve':'정당 해산 투표'}


def safe(value):
    """사용자가 입력한 이름과 소개를 멘션·서식 효과 없이 표시한다."""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value or '없음')))


class PartyRequestView(discord.ui.View):
    """DB 요청 번호로 수신자별 동의를 재검사하는 영구 버튼이다."""

    def __init__(self,cog,ident):
        """수락·거절 버튼의 고유 ID를 요청 번호에 연결한다."""
        super().__init__(timeout=None)
        self.cog,self.ident=cog,ident
        for accept,label,style in ((True,'동의 / 찬성',discord.ButtonStyle.success),(False,'거절 / 반대',discord.ButtonStyle.danger)):
            button=discord.ui.Button(label=label,style=style,custom_id=f'nexus:party:{ident}:{int(accept)}')
            button.callback=self.accept if accept else self.reject
            self.add_item(button)

    async def accept(self,interaction):
        """본인의 수락 또는 찬성만 처리한다."""
        await self.cog.decide(interaction,self.ident,True)

    async def reject(self,interaction):
        """본인의 거절 또는 반대만 처리한다."""
        await self.cog.decide(interaction,self.ident,False)

    async def on_error(self,interaction,error,item):
        """동의 버튼의 오류를 기존 비공개 안내로 전달한다."""
        await self.cog.error(interaction,error)


class FounderSelect(discord.ui.View):
    """창당자가 동의받을 시민들을 선택하는 준비 화면이다."""

    def __init__(self,cog,user,name,color,description):
        """공동 창당자 선택 전에는 재산이나 소속을 변경하지 않는다."""
        super().__init__(timeout=180)
        self.cog,self.user,self.name,self.color,self.description=cog,user,name,color,description

    async def interaction_check(self,interaction):
        """창당 준비 화면을 연 사용자만 선택할 수 있게 한다."""
        return interaction.user.id==self.user and interaction.guild_id==self.cog.bot.target_guild.id

    @discord.ui.select(cls=discord.ui.UserSelect,placeholder='함께 창당할 시민 선택',min_values=1,max_values=24)
    async def select_founders(self,interaction,select):
        """현재 시민권을 확인하고 전원 동의 요청을 기존 우편에 저장한다."""
        await interaction.response.defer(ephemeral=True,thinking=True)
        founders={self.user}|{member.id for member in select.values}
        for user in founders:
            await self.cog.citizen(user)
        async with self.cog.lock:
            ident=propose_founding(db,self.user,self.name,self.color,self.description,founders,f'party-found:{interaction.id}',int(time.time()),self.cog.rules())
        await interaction.followup.send(embed=self.cog.request_embed(ident),view=self.cog.request_view(ident),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def on_error(self,interaction,error,item):
        """선택 중 오류를 공개 채널에 노출하지 않는다."""
        await self.cog.error(interaction,error)


class FoundingModal(discord.ui.Modal,title='정당 창당 소개'):
    """공식 명령의 이름·색상을 유지하고 소개를 추가로 입력받는다."""

    def __init__(self,cog,user,name,color):
        """아직 비용을 차감하지 않는 소개 입력란을 만든다."""
        super().__init__()
        self.cog,self.user,self.name,self.color=cog,user,name,color
        self.description=discord.ui.TextInput(label='정당 소개',style=discord.TextStyle.paragraph,required=False,max_length=1000)
        self.add_item(self.description)

    async def on_submit(self,interaction):
        """소개 입력 후 공동 창당자 선택과 전원 동의 절차를 안내한다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.citizen(interaction.user.id)
        if interaction.user.id!=self.user:
            raise ValueError('본인의 창당 신청이 아닙니다.')
        await interaction.followup.send(embed=create_embed('🏛️ 공동 창당자 선택',
            f'**{safe(self.name)}**\n대표 포함 최소 {self.cog.rules()["minimum_founders"]}명의 동의가 필요합니다. 전원 동의 후 대표의 계좌에서 창당비 {self.cog.rules()["founding_fee"]:,} Nex를 소각합니다.\n\n요청은 상대방의 `/우편함 확인`에 보관됩니다.'),
            view=FounderSelect(self.cog,self.user,self.name,self.color,str(self.description)),ephemeral=True)

    async def on_error(self,interaction,error):
        """모달 제출 오류를 비공개로 설명한다."""
        await self.cog.error(interaction,error)


class TransferSelect(discord.ui.View):
    """대표가 같은 정당원에게 양도 동의를 요청하는 화면이다."""

    def __init__(self,cog,user):
        """공식 명령 추가 없이 대표 양도를 대시보드에 제공한다."""
        super().__init__(timeout=180)
        self.cog,self.user=cog,user

    @discord.ui.select(cls=discord.ui.UserSelect,placeholder='대표 권한을 양도할 정당원')
    async def recipient(self,interaction,select):
        """양도 대상 동의가 있기 전에는 대표를 변경하지 않는다."""
        if interaction.user.id!=self.user:
            raise ValueError('본인의 양도 화면에서 사용하세요.')
        await self.cog.propose(interaction,'transfer',select.values[0].id)

    async def on_error(self,interaction,error,item):
        """양도 제안 실패를 기존 안내로 전달한다."""
        await self.cog.error(interaction,error)


class IntroductionModal(discord.ui.Modal,title='정당 소개 수정'):
    """대표가 비용 없는 정당 소개만 수정하는 화면이다."""

    def __init__(self,cog,user):
        """현재 소개를 기본값으로 넣고 최대 길이를 제한한다."""
        super().__init__()
        self.cog,self.user=cog,user
        row=membership(db.cursor(),user)
        self.description=discord.ui.TextInput(label='정당 소개',default=(row['description'] or '') if row else '',required=False,max_length=1000,style=discord.TextStyle.paragraph)
        self.add_item(self.description)

    async def on_submit(self,interaction):
        """제출 시 현재 시민권과 대표 권한을 다시 검사한다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.citizen(interaction.user.id)
        if interaction.user.id!=self.user:
            raise ValueError('본인의 수정 화면에서 사용하세요.')
        async with self.cog.lock:
            edit_party(db,self.user,None,None,str(self.description),f'party-intro:{interaction.id}',int(time.time()),self.cog.rules())
        await interaction.followup.send('정당 소개를 수정했습니다.',ephemeral=True)

    async def on_error(self,interaction,error):
        """소개 수정 오류를 비공개로 전달한다."""
        await self.cog.error(interaction,error)


class PartyDashboard(discord.ui.View):
    """정당 정보와 대표 관리 진입점을 정적 영구 ID로 연결한다."""

    def __init__(self,cog):
        """재시작 후에도 동일 버튼을 현재 사용자의 소속에 연결한다."""
        super().__init__(timeout=None)
        self.cog=cog

    @discord.ui.select(placeholder='정당 정보 분야 선택',custom_id='nexus:party:dashboard:section',options=[
        discord.SelectOption(label='기본 정보',value='info'),discord.SelectOption(label='당원 목록',value='members'),discord.SelectOption(label='정당 재산',value='finance')])
    async def section(self,interaction,select):
        """현재 시민의 실제 소속을 기준으로 선택한 정보를 표시한다."""
        await self.cog.dashboard(interaction,select.values[0])

    @discord.ui.button(label='대표 권한 양도',custom_id='nexus:party:dashboard:transfer',style=discord.ButtonStyle.secondary)
    async def transfer(self,interaction,button):
        """대표 권한과 시민권을 확인하고 대상 선택 화면을 연다."""
        self.cog.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.cog.citizen(interaction.user.id)
        from util.parties import leader
        current=membership(db.cursor(),interaction.user.id)
        if current is None:
            raise ValueError('소속 정당이 없습니다.')
        leader(db.cursor(),current['id'],interaction.user.id)
        await interaction.followup.send('상대방 동의 후 대표 권한이 이전됩니다.',view=TransferSelect(self.cog,interaction.user.id),ephemeral=True)

    @discord.ui.button(label='정당 소개 수정',custom_id='nexus:party:dashboard:intro',style=discord.ButtonStyle.secondary)
    async def introduction(self,interaction,button):
        """대표에게만 소개 수정 모달을 연다."""
        self.cog.require(interaction)
        from util.parties import leader
        current=membership(db.cursor(),interaction.user.id)
        if current is None:
            raise ValueError('소속 정당이 없습니다.')
        leader(db.cursor(),current['id'],interaction.user.id)
        await interaction.response.send_modal(IntroductionModal(self.cog,interaction.user.id))

    async def on_error(self,interaction,error,item):
        """대시보드 권한 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class PartyMailbox(discord.ui.View):
    """자신에게 도착한 정당 우편을 여러 페이지로 안전하게 연다."""

    def __init__(self,cog,user,page=0):
        """기존 우편을 삭제하지 않고 정당 요청을 최신순으로 조회한다."""
        super().__init__(timeout=180)
        self.cog,self.user,self.page=cog,user,max(0,page)
        rows=db.execute('SELECT r.* FROM party_requests r JOIN party_consents c ON c.request_id=r.id WHERE c.user_id=? ORDER BY r.id DESC LIMIT 25 OFFSET ?',(user,self.page*25)).fetchall()
        if rows:
            select=discord.ui.Select(placeholder='확인할 정당 우편',options=[discord.SelectOption(label=f'#{r["id"]} {KIND_NAMES[r["kind"]]} · {r["status"]}',value=str(r['id'])) for r in rows])
            select.callback=self.open_request
            self.add_item(select)

    async def interaction_check(self,interaction):
        """우편 주인 외의 조회와 다른 서버 접근을 차단한다."""
        self.cog.require(interaction)
        return interaction.user.id==self.user

    async def open_request(self,interaction):
        """선택된 본인 우편을 현재 DB 상태로 표시한다."""
        ident=int(interaction.data['values'][0])
        if not db.execute('SELECT 1 FROM party_consents WHERE request_id=? AND user_id=?',(ident,self.user)).fetchone():
            raise ValueError('본인의 우편이 아닙니다.')
        await interaction.response.send_message(embed=self.cog.request_embed(ident),view=self.cog.request_view(ident),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label='이전',style=discord.ButtonStyle.secondary)
    async def previous(self,interaction,button):
        """이전 우편 페이지로 이동한다."""
        await interaction.response.edit_message(view=PartyMailbox(self.cog,self.user,max(0,self.page-1)))

    @discord.ui.button(label='다음',style=discord.ButtonStyle.secondary)
    async def following(self,interaction,button):
        """다음 우편이 있을 때만 페이지를 넘긴다."""
        count=db.execute('SELECT count(*) FROM party_consents WHERE user_id=?',(self.user,)).fetchone()[0]
        page=min(self.page+1,max(0,(count-1)//25))
        await interaction.response.edit_message(view=PartyMailbox(self.cog,self.user,page))

    async def on_error(self,interaction,error,item):
        """우편 조회 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class Parties(commands.Cog):
    """정당 명령의 권한·경제 잠금·투표 정산·영구 버튼을 관리한다."""

    def __init__(self,bot):
        """기존 경제 잠금을 공유하며 요청별 View 목록을 준비한다."""
        self.bot=bot
        self.lock=bot.get_cog('Economy').lock
        self.views={}
        self.home=PartyDashboard(self)

    async def cog_load(self):
        """보존형 마이그레이션 후 누락 해산 투표와 영구 버튼을 복구한다."""
        migrate_parties(db)
        finish_dissolutions(db,int(time.time()))
        self.bot.add_view(self.home)
        for row in db.execute('SELECT id FROM party_requests').fetchall():
            self.request_view(row['id'])
        self.worker.start()

    def cog_unload(self):
        """Cog 종료 시 소유 작업과 View만 정리한다."""
        self.worker.cancel()
        self.home.stop()
        for view in self.views.values():
            view.stop()

    def require(self,interaction):
        """지정 서버의 실제 사람에게만 정당 기능을 허용한다."""
        self.bot.get_cog('Economy').require_guild(interaction)

    def rules(self):
        """변경 가능한 공개 선거 설정에서 정당 정책을 읽는다."""
        return load_elections()['parties']

    async def citizen(self,user):
        """현재 서버 재적·실제 시민 역할과 활성 계좌를 확인한다."""
        guild=self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            raise ValueError('지정 서버를 찾을 수 없습니다.')
        member=await guild.fetch_member(user)
        if member.bot or self.bot.citizen_role_id not in {r.id for r in member.roles}:
            raise ValueError('현재 시민권을 보유한 시민만 이용할 수 있습니다.')
        active_account(db.cursor(),user)
        return member

    async def error(self,interaction,error):
        """기존 경제 오류 처리기를 통해 원인을 비공개로 설명한다."""
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    def request_view(self,ident):
        """동일 요청에는 한 영구 View만 등록한다."""
        if ident not in self.views:
            self.views[ident]=PartyRequestView(self,ident)
            self.bot.add_view(self.views[ident])
        return self.views[ident]

    def request_embed(self,ident):
        """저장된 동의 상태와 비용·마감·집계 결과를 제한 길이로 표시한다."""
        row=db.execute('SELECT * FROM party_requests WHERE id=?',(ident,)).fetchone()
        if row is None:
            raise ValueError('정당 요청이 없습니다.')
        data=json.loads(row['payload'])
        embed=create_embed(f'🏛️ {KIND_NAMES[row["kind"]]} · #{ident}',safe(data.get('name')),discord.Color(0x3498DB))
        embed.add_field(name='신청자',value=f'<@{row["actor_id"]}>',inline=True)
        names={'pending':'동의 대기 / 진행 중','accepted':'확정 / 가결','rejected':'거절 / 부결','cancelled':'취소'}
        embed.add_field(name='상태',value=names.get(row['status'],row['status']),inline=True)
        if row['kind']=='found':
            counts={r[0]:r[1] for r in db.execute('SELECT decision,count(*) FROM party_consents WHERE request_id=? GROUP BY decision',(ident,))}
            embed.add_field(name='창당 동의',value=f"동의 {counts.get('accepted',0)} / 전체 {sum(counts.values())}명\n전원 동의 후 대표 계좌에서 **{data['fee']:,} Nex 소각**",inline=False)
            embed.add_field(name='소개',value=safe(data.get('description'))[:1024],inline=False)
        if row['kind']=='dissolve':
            embed.add_field(name='투표 마감',value=f'<t:{row["due_at"]}:F> · <t:{row["due_at"]}:R>',inline=False)
            embed.add_field(name='가결 기준',value='투표 시작 시 전체 당원의 1/3 이상 찬성 · 마감까지 변경 가능\n해산 시 보관된 정당 재산과 이력은 유지하며 창당비는 반환하지 않습니다.',inline=False)
            if row['status']!='pending':
                result=json.loads(row['result'])
                embed.add_field(name='최종 집계',value=f"찬성 {result.get('yes',0)} / 전체 {result.get('total',0)}명",inline=False)
        if data.get('message'):
            embed.add_field(name='메시지',value=safe(data['message'])[:1024],inline=False)
        embed.set_footer(text='Nexus | 본인 동의만 처리 · 요청은 우편함에 보존')
        return embed

    async def decide(self,interaction,ident,accept):
        """신청 당사자들의 현재 시민 상태를 확인하고 동의를 확정한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.citizen(interaction.user.id)
        row=db.execute('SELECT * FROM party_requests WHERE id=?',(ident,)).fetchone()
        if row is None:
            raise ValueError('정당 요청이 없습니다.')
        if accept and row['status']=='pending' and row['kind']=='found':
            for person in db.execute('SELECT user_id FROM party_consents WHERE request_id=?',(ident,)).fetchall():
                await self.citizen(person['user_id'])
        if accept and row['status']=='pending' and row['kind'] in ('invite','transfer'):
            await self.citizen(row['actor_id'])
        async with self.lock:
            finish_dissolutions(db,int(time.time()))
            decide_request(db,ident,interaction.user.id,accept,int(time.time()),self.rules())
        await interaction.followup.send(embed=self.request_embed(ident),view=self.request_view(ident),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def propose(self,interaction,kind,target=None,message=''):
        """대표의 요청을 우편에 기록하고 다시 열 수 있는 화면을 반환한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.citizen(interaction.user.id)
        if target is not None:
            await self.citizen(target)
        async with self.lock:
            ident=propose_party(db,interaction.user.id,kind,target,f'party-{kind}:{interaction.id}',int(time.time()),self.rules(),message)
        await interaction.followup.send(embed=self.request_embed(ident),view=self.request_view(ident),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def member_action(self,interaction,kind,name=None,target=None):
        """가입·탈퇴·추방을 기존 시민 상태와 함께 확인한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        await self.citizen(interaction.user.id)
        async with self.lock:
            change_membership(db,interaction.user.id,kind,int(time.time()),name,target)
        await interaction.followup.send('정당 소속 변경을 처리했습니다.',ephemeral=True)

    async def dashboard(self,interaction,section='info'):
        """정보·당원·재산을 분리하고 많은 당원은 기존 페이지 처리기를 사용한다."""
        self.require(interaction)
        current=membership(db.cursor(),interaction.user.id)
        if current is None:
            raise ValueError('소속 정당이 없습니다. `/정당 순위`에서 정당을 확인하세요.')
        if section=='members':
            await interaction.response.defer(ephemeral=True,thinking=True)
            rows=db.execute('SELECT * FROM party_members WHERE party_id=? ORDER BY joined_at,user_id',(current['id'],)).fetchall()
            await self.bot.get_cog('Economy').send_pages(interaction,f'{current["name"]} · 당원',
                [f'<@{r["user_id"]}> · {r["position"]} · <t:{r["joined_at"]}:D>' for r in rows])
            return
        embed=create_embed(f'🏛️ {safe(current["name"])}',safe(current['description']),discord.Color(int(current['color'].lstrip('#'),16)))
        if section=='finance':
            embed.add_field(name='정당 재산',value=f'{current["balance"]:,} Nex',inline=False)
            embed.add_field(name='기부 원칙',value='당원의 개인 잔액에서 이전하며 신규 화폐를 생성하지 않습니다.',inline=False)
        else:
            count=db.execute('SELECT count(*) FROM party_members WHERE party_id=?',(current['id'],)).fetchone()[0]
            for name,value in [('정당 ID',str(current['id'])),('대표',f'<@{current["leader_id"]}>'),('당원 수',f'{count}명'),('설립일',f'<t:{current["created_at"]}:D>')]:
                embed.add_field(name=name,value=value,inline=True)
        embed.set_footer(text='Nexus | 관리 버튼은 대표만 실행할 수 있습니다.')
        await interaction.response.send_message(embed=embed,view=self.home,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    @tasks.loop(seconds=30)
    async def worker(self):
        """누락된 해산 투표를 예정 시각 순서대로 정산한다."""
        try:
            async with self.lock:
                finish_dissolutions(db,int(time.time()))
        except Exception:
            LOGGER.exception('정당 해산 투표 정산 실패')


async def setup(bot):
    """공식 명령 등록과 분리하여 정당 처리기와 영구 화면을 시작한다."""
    await bot.add_cog(Parties(bot))
