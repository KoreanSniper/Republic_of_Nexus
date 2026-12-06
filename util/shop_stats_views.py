"""점주와 권한 있는 관리자의 기간별 매출·비용·그래프 화면이다."""

import time

import discord

from util.embed import create_embed
from util.economy import nex
from util.shops import require_shop
from util.shop_statistics import shop_statistics
from util.shop_ui import UIFrame
from util.chart_process import chart_image
from util.shop_views import safe


class StatisticsService:
    """기존 상점 거래·비용과 격리된 그래프 프로세스를 연결한다."""

    def __init__(self,portal,admin_service=None):
        """점주 또는 경제 관리자 조회 모드를 보관한다."""
        self.portal,self.cog,self.db,self.admin_service=portal,portal.cog,portal.db,admin_service

    def require(self,interaction,shop_id):
        """현재 점주나 경제 관리 권한을 매 조회 때 재검사한다."""
        if self.admin_service:
            self.admin_service.require(interaction)
        else:
            self.cog.require(interaction)
            require_shop(self.db.cursor(),shop_id,interaction.user.id,owner=True)

    async def show(self,interaction,shop_id,period=7,offset=0,edit=False):
        """순매출과 입고/기타 비용 차감 손익을 구분해서 표시한다."""
        self.require(interaction,shop_id)
        data=shop_statistics(self.db,shop_id,int(time.time()),period)
        label='전체 기간' if period=='all' else f'최근 {period}일'
        embed=create_embed('📊 상점 매출 통계',f'{label} · 한국 시간 기준',discord.Color(0x2ECC71))
        for name,value in [('총매출',data['gross']),('세후 순매출',data['net']),('납부 거래세',data['tax']),
                ('입고 비용',data['supply_cost']),('기타 운영비',data['other_cost']),('영업 손익',data['profit'])]:
            embed.add_field(name=name,value=nex(value))
        embed.add_field(name='총판매량',value=f"{data['quantity']:,}개",inline=False)
        rows=data['products'][offset:offset+5]
        embed.add_field(name='상품별 판매량',value='\n'.join(f"{safe(r['name'],60)} · {r['quantity']:,}개 · {nex(r['revenue'])}" for r in rows) or '판매 기록이 없습니다.',inline=False)
        embed.set_footer(text=f"Nexus | 손익 = 순매출 - 입고비 - 운영비 · 그래프 {data['interval_days']}일 간격")
        view=StatisticsView(self,interaction.user.id,shop_id,period,offset,offset+5<len(data['products']))
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)

    async def transactions(self,interaction,shop_id,offset=0,edit=False):
        """구매 당시 상품·대금·세금을 거래별로 페이지 조회한다."""
        self.require(interaction,shop_id)
        rows=self.db.execute('SELECT * FROM purchases WHERE shop_id=? ORDER BY id DESC LIMIT 6 OFFSET ?',(shop_id,offset)).fetchall()
        embed=create_embed('🧾 상점 판매·거래 내역','\n\n'.join(f"**{safe(r['product_name'] or '이전 상품',60)} {r['quantity']:,}개**\n구매 시민 <@{r['buyer_id']}> · 총 {nex(r['total_price'])} · 거래세 {nex(r['tax'])}\n순매출 {nex(r['total_price']-r['tax'])} · <t:{r['purchased_at']}:f>" for r in rows[:5]) or '판매 기록이 없습니다.')
        embed.set_footer(text=f'Nexus | 권한별 개인 조회 · {offset//5+1}페이지')
        view=TransactionView(self,interaction.user.id,shop_id,offset,len(rows)>5)
        if edit:
            await interaction.response.edit_message(embed=embed,view=view)
        else:
            await interaction.response.send_message(embed=embed,view=view,ephemeral=True)


class TransactionView(UIFrame):
    """점주와 관리자의 실제 거래 조사 페이지를 연결한다."""

    def __init__(self,service,user_id,shop_id,offset,more):
        """현재 상점과 페이지를 보관한다."""
        super().__init__(service.cog,user_id,require_citizen=service.admin_service is None)
        self.service,self.shop_id,self.offset=service,shop_id,offset
        for action,label,disabled in [('previous','이전',offset==0),('next','다음',not more),('back','돌아가기',False)]:
            button=discord.ui.Button(label=label,custom_id=action,disabled=disabled)
            button.callback=self.action
            self.add_item(button)

    async def interaction_check(self,interaction):
        """현재 점주·관리자 권한이 없으면 거래 열람을 차단한다."""
        if not await super().interaction_check(interaction):
            return False
        self.service.require(interaction,self.shop_id)
        return True

    async def action(self,interaction):
        """거래 페이지를 갱신하거나 원래 관리 화면으로 돌아간다."""
        action=interaction.data['custom_id'].split(':')[-1]
        if action=='back':
            if self.service.admin_service:
                await self.service.admin_service.detail(interaction,self.shop_id,True)
            else:
                await self.service.portal.manage(interaction,str(self.shop_id),True)
        else:
            await self.service.transactions(interaction,self.shop_id,max(0,self.offset+(-5 if action=='previous' else 5)),True)


class StatisticsView(UIFrame):
    """기간 선택과 상품별 페이지·최근 그래프를 한 화면에서 제어한다."""

    def __init__(self,service,user_id,shop_id,period,offset,more):
        """현재 조회 권한과 집계 기간을 연결한다."""
        super().__init__(service.cog,user_id,require_citizen=service.admin_service is None)
        self.service,self.shop_id,self.period,self.offset=service,shop_id,period,offset
        for action,label,disabled in [('7','최근 7일',period==7),('30','최근 30일',period==30),('all','전체 기간',period=='all'),
                ('previous','이전 상품',offset==0),('next','다음 상품',not more),('graph','매출 그래프',False),('back','돌아가기',False)]:
            button=discord.ui.Button(label=label,custom_id=action,disabled=disabled,row=0 if action in ('7','30','all') else 1)
            button.callback=self.action
            self.add_item(button)

    async def interaction_check(self,interaction):
        """관리 권한이 사라지면 통계 버튼도 사용하지 못하게 한다."""
        if not await super().interaction_check(interaction):
            return False
        self.service.require(interaction,self.shop_id)
        return True

    async def action(self,interaction):
        """동일 메시지 기간/페이지 변경 또는 별도 프로세스 PNG를 제공한다."""
        action=interaction.data['custom_id'].split(':')[-1]
        self.service.require(interaction,self.shop_id)
        if action=='graph':
            await interaction.response.defer(ephemeral=True,thinking=True)
            data=shop_statistics(self.service.db,self.shop_id,int(time.time()),self.period)
            image=await chart_image('shop',data['points'])
            file=discord.File(image,filename='shop-sales.png')
            try:
                self.service.require(interaction,self.shop_id)
                await interaction.followup.send(f"{'전체 기간' if self.period=='all' else f'최근 {self.period}일'} · {data['interval_days']}일 간격",file=file,ephemeral=True)
            finally:
                file.close()
        elif action=='back':
            if self.service.admin_service:
                await self.service.admin_service.detail(interaction,self.shop_id,edit=True)
            else:
                await self.service.portal.manage(interaction,str(self.shop_id),True)
        else:
            period=self.period if action in ('previous','next') else 'all' if action=='all' else int(action)
            offset=max(0,self.offset+(-5 if action=='previous' else 5)) if action in ('previous','next') else 0
            await self.service.show(interaction,self.shop_id,period,offset,True)
