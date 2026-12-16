"""광고 문의·텍스트 신청·일일 결제·게시 삭제 화면을 제공한다."""

import time
import uuid

import discord

from util.ad_subscriptions import daily_price
from util.embed import create_embed

INQUIRY_FOOTER = 'Nexus | 광고 문의'
POLICY = ('디스코드 서버·게임·사이트 홍보를 신청할 수 있습니다.\n'
          'Discord 서비스 약관 위반, 계정 판매, 불법 광고, 로벅스 판매 및 관련 가이드라인·서버 규칙 위반 광고는 관리자가 삭제할 수 있습니다.')


def inquiry_embed():
    """즉시 차단 경고를 맨 위에 표시하고 광고 신청 조건을 안내한다."""
    warning = ('# ⛔ 절대 채팅 금지\n'
               '## 메시지 작성·채널 삭제 시 즉시 처형(서버 차단)\n'
               '**관리자도 제재 대상입니다. 한 글자·첨부파일·스티커도 보내지 마세요.**\n'
               '광고 신청은 아래 **버튼과 모달**로만 진행하세요. 버튼·모달 이용은 제재 대상이 아닙니다.\n\n')
    embed = create_embed('📢 광고 문의 · 광고 신청', warning + POLICY, discord.Colour(0xED4245))
    embed.add_field(name='이용 요금', value=f'하루 **{daily_price():,} Nex**\n신청 시 첫 요금 결제 · 이후 매일 00시(KST) 자동 결제', inline=False)
    embed.add_field(name='게시 및 종료', value='광고 카테고리에 전용 채팅 채널이 만들어집니다. 잔액 부족 시 게시가 중지되며, 신청자 본인 또는 관리자 권한 보유자는 광고의 삭제 버튼으로 종료할 수 있습니다.', inline=False)
    embed.set_footer(text=INQUIRY_FOOTER)
    return embed


def advertisement_embed(row):
    """광고 원문과 신청자를 표시하고 멘션 알림은 전송 단계에서 제한한다."""
    embed = create_embed('📢 광고', discord.utils.escape_mentions(row['content']))
    embed.add_field(name='신청자', value=f'<@{row["user_id"]}>', inline=False)
    embed.set_footer(text='Nexus | 광고 '+row['id'])
    return embed


class AdView(discord.ui.View):
    """광고 화면의 오류를 비공개 경제 안내로 전달한다."""

    async def on_error(self, interaction, error, item):
        """버튼 오류로 원문·잔액 등이 공개되지 않게 처리한다."""
        await self.cog.error(interaction, error)


class InquiryView(AdView):
    """재시작 후에도 같은 광고 신청 버튼을 사용한다."""

    def __init__(self, cog):
        """고정 식별자로 신청 모달 진입점을 등록한다."""
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label='광고 신청', emoji='📢', style=discord.ButtonStyle.primary, custom_id='advertising:inquiry:apply')
    async def apply(self, interaction, button):
        """시민권을 확인하고 텍스트 입력 모달을 연다."""
        self.cog.require(interaction)
        await interaction.response.send_modal(AdvertisingModal(self.cog))


class AdvertisingModal(discord.ui.Modal):
    """광고 문구만 입력받고 실제 결제는 다음 확인 버튼에서 처리한다."""

    content = discord.ui.TextInput(label='광고 내용', style=discord.TextStyle.paragraph, max_length=2000,
                                  placeholder='홍보할 내용과 링크를 입력하세요.')

    def __init__(self, cog):
        """현재 광고 서비스를 연결한다."""
        super().__init__(title='광고 신청')
        self.cog = cog

    async def on_submit(self, interaction):
        """입력 원문·금액·반복 결제 조건을 개인 확인 화면에 표시한다."""
        await self.cog.purchase_general(interaction, str(self.content))

    async def on_error(self, interaction, error):
        """모달 오류를 본인에게만 안내한다."""
        await self.cog.error(interaction, error)


class SubscriptionConfirmation(AdView):
    """표시된 일일 요금에 동의한 신청만 결제한다."""

    def __init__(self, cog, user, content, price):
        """신청 고유키와 확인한 요금을 고정한다."""
        super().__init__(timeout=180)
        self.cog, self.user, self.content, self.price = cog, user, content, price
        self.ident = uuid.uuid4().hex

    @discord.ui.button(label='결제하고 광고 신청', style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        """소유자·시민권·가격·잔액을 재확인해 최초 한 번만 결제한다."""
        self.cog.require(interaction)
        if interaction.user.id != self.user:
            raise ValueError('본인의 신청만 결제할 수 있습니다.')
        await interaction.response.defer()
        async with self.cog.lock:
            self.cog.subscriptions.purchase(self.ident, self.user, self.content, self.price, int(time.time()))
        await interaction.edit_original_response(embed=create_embed('광고 신청 완료',
            f'첫 이용료 **{self.price:,} Nex**를 결제했습니다. 광고 채널을 준비하고 있습니다.\n'
            f'게시 후 매일 00시(KST)에 {self.price:,} Nex가 자동 결제됩니다.'), view=None)


class AdvertisementView(AdView):
    """광고주 또는 최신 관리자 권한 보유자에게만 즉시 삭제를 허용한다."""

    def __init__(self, cog, ident):
        """광고별 영구 삭제 버튼을 구성한다."""
        super().__init__(timeout=None)
        self.cog, self.ident = cog, ident
        button = discord.ui.Button(label='삭제', style=discord.ButtonStyle.danger, custom_id='advertising:delete:'+ident)
        button.callback = self.delete
        self.add_item(button)

    async def delete(self, interaction):
        """삭제 의도를 DB에 먼저 보존하여 실패해도 결제 없이 삭제를 재시도한다."""
        if interaction.guild_id != self.cog.bot.target_guild.id or interaction.guild is None:
            raise ValueError('지정 서버에서만 사용할 수 있습니다.')
        member = await interaction.guild.fetch_member(interaction.user.id)
        admin = member.id == interaction.guild.owner_id or member.guild_permissions.administrator
        row = self.cog.subscriptions.get(self.ident)
        if not row or row['channel_id'] != interaction.channel_id:
            raise ValueError('이 광고의 게시 채널에서 사용하세요.')
        if not admin and member.id != row['user_id']:
            raise ValueError('신청자 본인 또는 관리자만 삭제할 수 있습니다.')
        await interaction.response.defer(ephemeral=True)
        async with self.cog.lock:
            self.cog.subscriptions.cancel(self.ident, member.id, int(time.time()), admin=admin)
            await interaction.followup.send('광고를 종료하고 채널을 삭제합니다. 이후 자동 결제는 진행되지 않습니다.', ephemeral=True)
            await self.cog.remove_subscription_channel(interaction.guild, self.cog.subscriptions.get(self.ident))
