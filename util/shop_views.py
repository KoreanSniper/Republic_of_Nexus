"""상점 공통 표시와 삭제 전 공개 메뉴의 영속 연결을 유지한다."""

import time
import discord
from util.embed import create_embed
from util.shops import shop_row


def safe(value, length=800):
    """상품과 상점 이름의 멘션·서식을 이스케이프하고 표시 길이를 제한한다."""
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)))[:length] or '없음'


def shop_offer_embed(db, offer_id, viewer):
    """수신자에게 상점 양도 대상과 현재 상태를 표시한다."""
    row = db.execute('SELECT * FROM shop_offers WHERE id=? AND recipient_id=?',(offer_id,viewer)).fetchone()
    if row is None:
        raise ValueError('본인의 상점 양도 우편만 조회할 수 있습니다.')
    shop = shop_row(db.cursor(),row['shop_id'],False)
    states = {'pending':'응답 대기','accepted':'수락 완료','rejected':'거절 완료','expired':'만료됨','cancelled':'취소됨'}
    state='expired' if row['status']=='pending' and row['expires_at']<=int(time.time()) else row['status']
    return create_embed('✉️ 상점 양도 제안',
        f"**{safe(shop['name'])}**\n제안자 <@{row['sender_id']}>\n"
        f"상태: {states.get(state,state)}\n만료: <t:{row['expires_at']}:R>\n\n수락하면 본인 개인 소유 상점이 됩니다. 기존 설치 지역·상품 재고·판매 이력은 유지됩니다. 대금은 없습니다.",discord.Color(0x3498DB))


class ShopDashboard(discord.ui.View):
    """삭제 전 공개 상점 메뉴를 새 개인 화면으로 안전하게 연결한다."""

    def __init__(self,cog,shop_id):
        """기존 고정 선택 메뉴 ID를 재시작 후에도 등록한다."""
        super().__init__(timeout=None)
        self.cog,self.shop_id=cog,shop_id
        self.menu=discord.ui.Select(custom_id=f'nexus:shop:{shop_id}:pages',placeholder='상점 분야 선택',options=[discord.SelectOption(label=label,value=value) for value,label in [('info','정보'),('goods','상품 구매'),('stock','재고 관리'),('sales','판매 내역')]])
        self.menu.callback=self.select_page
        self.add_item(self.menu)

    async def select_page(self,interaction):
        """공개 메시지를 바꾸지 않고 조회자별 새 포털을 연다."""
        if self.menu.values[0] in ('info','goods'):
            await self.cog.portal().visit(interaction,str(self.shop_id))
        else:
            await self.cog.portal().manage(interaction,str(self.shop_id))

    async def on_error(self,interaction,error,item):
        """구형 메뉴 오류도 새 상점 오류 안내로 전달한다."""
        await self.cog.error(interaction,error)
