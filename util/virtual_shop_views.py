"""지역 상점에서 가상 수집품을 조회하고 기존 원장으로 구매한다."""

import copy
import time
import uuid

import discord

from util.content import configuration,TYPES
from util.economy import active_account,nex
from util.embed import create_embed
from util.state_shops import REGIONS


def available_products(region,stamp):
    """설정된 상품 중 현재 지역과 판매 기간에 해당하는 항목만 반환한다."""
    config=configuration();items={item['id']:item for item in config['items']}
    return [dict(product,item=items[product['item_id']]) for product in config.get('virtual_shop_products',[])
        if region in product.get('regions',list(range(1,11)))
        and product.get('starts_at',0)<=stamp<product.get('ends_at',2**63-1)]


def safe(value):
    """상품 이름을 임의 멘션이나 서식 없이 표시한다."""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)))


class VirtualShopView(discord.ui.View):
    """가상 상품의 개인 목록·페이지·최종 결제 확인 화면이다."""

    def __init__(self,cog,user,region):
        """구매 전 확인에 필요한 지역·소유자·유효 시간만 메모리에 보관한다."""
        super().__init__(timeout=300)
        self.cog,self.user,self.region=cog,user,region
        self.page=0;self.quote=None;self.expires_at=int(time.time())+300
        self.key='virtual-shop:'+uuid.uuid4().hex

    def service(self):
        """이미 로드된 수집품 서비스와 경제 잠금을 재사용한다."""
        content=self.cog.bot.get_cog('Content')
        if content is None:raise ValueError('수집품 상점을 준비 중입니다. 잠시 후 다시 이용해주세요.')
        return content.service

    async def interaction_check(self,interaction):
        """화면 소유자와 현재 서버·상점·시민권을 다시 확인한다."""
        if interaction.user.id!=self.user:
            await interaction.response.send_message('본인의 상품 목록에서 이용해주세요.',ephemeral=True)
            return False
        purchase=self.cog.purchases();purchase.require_channel(interaction,self.region)
        member=await purchase.guild().fetch_member(self.user);purchase.require_citizen(member)
        if int(time.time())>=self.expires_at:raise ValueError('구매 화면이 만료되었습니다. 상점에서 다시 선택해주세요.')
        return True

    def render(self):
        """열 개씩 상품을 나누고 등록되지 않은 상품은 임의로 만들지 않는다."""
        self.clear_items();entries=available_products(self.region,int(time.time()))
        self.page=max(0,min(self.page,max(0,(len(entries)-1)//10)))
        visible=entries[self.page*10:(self.page+1)*10]
        embed=create_embed(f'🎁 가상 수집품 | {REGIONS[self.region-1]}','상품을 선택하면 결제 전에 가격과 지급 내용을 확인할 수 있습니다.')
        for product in visible:
            item=product['item']
            embed.add_field(name=safe(item['name'])[:80],value=f"{TYPES[item['type']]} · {safe(item['rarity'])[:20]}\n**{nex(product['price'])}**\n{safe(item.get('description',''))[:100]}",inline=False)
        if visible:
            menu=discord.ui.Select(placeholder='구매할 수집품을 선택하세요',options=[discord.SelectOption(
                label=product['item']['name'][:100],value=str(index),description=nex(product['price'])[:100]) for index,product in enumerate(visible)])
            menu.callback=self.select;self.entries=visible;self.add_item(menu)
        else:embed.description='현재 이 지역에서 판매 중인 가상 수집품이 없습니다.'
        if self.page:
            button=discord.ui.Button(label='이전');button.callback=self.previous;self.add_item(button)
        if (self.page+1)*10<len(entries):
            button=discord.ui.Button(label='다음');button.callback=self.next_page;self.add_item(button)
        embed.set_footer(text=f'Nexus | 가상 수집품 · {self.page+1}/{max(1,(len(entries)+9)//10)} · 5분 내 확인')
        return embed

    async def previous(self,interaction):
        """개인 목록의 이전 페이지로 이동한다."""
        self.page-=1;await interaction.response.edit_message(embed=self.render(),view=self)

    async def next_page(self,interaction):
        """개인 목록의 다음 페이지로 이동한다."""
        self.page+=1;await interaction.response.edit_message(embed=self.render(),view=self)

    async def select(self,interaction):
        """상품 정의를 고정하고 보유 잔액과 결제 가격을 비공개로 표시한다."""
        index=int(interaction.data['values'][0])
        if not 0<=index<len(self.entries):raise ValueError('상품 목록에서 다시 선택해주세요.')
        selected=self.entries[index];self.quote=copy.deepcopy({key:value for key,value in selected.items() if key!='item'})
        balance=active_account(self.service().db.cursor(),self.user)['balance']
        embed=create_embed('🛒 수집품 구매 확인',f"**{safe(selected['item']['name'])}**\n지역: {REGIONS[self.region-1]}\n결제 금액: **{nex(selected['price'])}**\n보유 잔액: {nex(balance)}\n\n구매한 수집품은 인벤토리에 보관됩니다.")
        self.clear_items();button=discord.ui.Button(label='구매 확인',style=discord.ButtonStyle.success)
        button.callback=self.confirm;self.add_item(button)
        button=discord.ui.Button(label='목록으로');button.callback=self.back;self.add_item(button)
        await interaction.response.edit_message(embed=embed,view=self)

    async def back(self,interaction):
        """결제 없이 최신 상품 목록으로 돌아간다."""
        self.quote=None;await interaction.response.edit_message(embed=self.render(),view=self)

    async def confirm(self,interaction):
        """가격·판매 조건을 재확인하고 차감과 지급을 한 번만 처리한다."""
        if self.quote is None:raise ValueError('상품을 먼저 선택해주세요.')
        await interaction.response.defer()
        async with self.cog.purchases().lock:
            self.service().purchase_virtual(self.user,self.quote['id'],self.region,self.quote['price'],self.key,int(time.time()),quoted_product=self.quote)
        self.clear_items();self.stop()
        await interaction.edit_original_response(embed=create_embed('✅ 구매 완료','구매한 수집품을 인벤토리에 보관했습니다.'),view=None,allowed_mentions=discord.AllowedMentions.none())

    async def on_error(self,interaction,error,item):
        """기존 경제 오류 안내를 통해 잔액·설정·판매 조건 변경을 설명한다."""
        await self.cog.purchases().error(interaction,error)
