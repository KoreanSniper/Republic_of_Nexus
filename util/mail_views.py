"""일반 우편의 작성·첨부·발송·조회 화면을 제공한다."""

import time

import discord

from util import mail
from util.db_setup import db
from util.economy import active_account, nex
from util.content import ContentService

MENTIONS = discord.AllowedMentions.none()


class MailView(discord.ui.View):
    """본인만 우편 화면을 조작하도록 제한한다."""

    def __init__(self, cog, user_id):
        """우편 화면의 사용자와 만료 시간을 설정한다."""
        super().__init__(timeout=300)
        self.cog = cog
        self.user_id = user_id

    async def interaction_check(self, interaction):
        """시민권과 화면 소유자를 확인한다."""
        self.cog.require(interaction)
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                '본인의 우편함에서 이용해주세요.',
                ephemeral=True
            )
            return False
        return True

    async def on_error(self, interaction, error, item):
        """처리 오류를 기존 비공개 안내로 전달한다."""
        await self.cog.error(interaction, error)


class RecipientView(MailView):
    """우편을 받을 시민을 선택한다."""

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder='우편을 받을 시민 선택',
        min_values=1,
        max_values=1
    )
    async def recipient(self, interaction, select):
        """수신 시민을 검증하고 우편 작성 화면을 연다."""
        target = select.values[0]

        if target.bot or target.id == self.user_id:
            raise ValueError('해당 사용자에게 우편을 보낼 수 없습니다.')

        await interaction.response.defer(ephemeral=True)
        await self.cog.citizen(target.id)

        view = ComposeView(
            self.cog, self.user_id,
            target.id, f'mail:{interaction.id}'
        )

        await interaction.edit_original_response(
            content=None,
            embed=view.embed(),
            view=view,
            allowed_mentions=MENTIONS
        )


class ComposeModal(discord.ui.Modal, title='우편 작성'):
    """제목과 본문 및 첨부 Nex를 입력받는다."""

    def __init__(self, draft):
        """현재 작성 내용을 입력란에 불러온다."""
        super().__init__(timeout=300)
        self.draft = draft

        self.subject = discord.ui.TextInput(
            label='제목',
            max_length=100,
            default=draft.subject
        )

        self.body = discord.ui.TextInput(
            label='본문',
            style=discord.TextStyle.paragraph,
            max_length=2000,
            required=False,
            default=draft.body
        )

        self.amount = discord.ui.TextInput(
            label='첨부 Nex',
            default=str(draft.amount),
            max_length=13
        )

        for item in (self.subject, self.body, self.amount):
            self.add_item(item)

    async def on_submit(self, interaction):
        """입력값을 검증하고 작성 중인 우편에 반영한다."""
        if not await self.draft.interaction_check(interaction):
            return

        if self.draft.finished:
            raise ValueError('이미 종료된 우편입니다.')

        raw = str(self.amount).strip()

        if not raw.isascii() or not raw.isdecimal():
            raise ValueError('Nex는 0 이상의 정수로 입력하세요.')

        amount = int(raw)
        mail.validate_amount(amount, allow_zero=True)

        from util.audit_logs import redact_content

        token = getattr(self.draft.cog.bot.http, 'token', None)

        self.draft.subject = redact_content(
            str(self.subject).strip(), token
        )[:100]

        self.draft.body = redact_content(
            str(self.body).strip(), token
        )[:2000]

        self.draft.amount = amount

        await interaction.response.edit_message(
            embed=self.draft.embed(),
            view=self.draft,
            allowed_mentions=MENTIONS
        )

    async def on_error(self, interaction, error):
        """작성 오류를 기존 오류 처리기로 전달한다."""
        await self.draft.cog.error(interaction, error)


class QuantityModal(discord.ui.Modal, title='첨부 수량'):
    """선택한 아이템의 발송 수량을 입력받는다."""

    quantity = discord.ui.TextInput(
        label='수량',
        default='1',
        max_length=10
    )

    def __init__(self, draft, item):
        """작성 화면과 선택한 아이템을 연결한다."""
        super().__init__(timeout=300)
        self.draft = draft
        self.item = item

    async def on_submit(self, interaction):
        """보유 수량 범위 안에서 첨부물을 지정한다."""
        if not await self.draft.interaction_check(interaction):
            return

        if self.draft.finished:
            raise ValueError('이미 종료된 우편입니다.')

        raw = str(self.quantity).strip()

        if not raw.isascii() or not raw.isdecimal():
            raise ValueError('수량은 양의 정수여야 합니다.')

        quantity = int(raw)

        if not 1 <= quantity <= self.item['quantity']:
            raise ValueError('보유 수량을 초과했습니다.')

        self.draft.item_id = self.item['id']
        self.draft.item_name = self.item['name']
        self.draft.quantity = quantity

        await interaction.response.edit_message(
            embed=self.draft.embed(),
            view=self.draft,
            allowed_mentions=MENTIONS
        )

    async def on_error(self, interaction, error):
        """첨부 오류를 비공개로 안내한다."""
        await self.draft.cog.error(interaction, error)


class ItemView(MailView):
    """거래 가능한 보유 아이템을 페이지별로 선택한다."""

    def __init__(self, draft, page=0):
        """보유 아이템 중 전송 가능한 물품만 표시한다."""
        super().__init__(draft.cog, draft.user_id)

        self.draft = draft
        self.items = [
            item for item in ContentService(db).inventory(self.user_id)
            if item.get('tradable') and item['type'] != 'quest'
        ]

        self.page = max(
            0, min(page, max(0, (len(self.items)-1)//25))
        )

        rows = self.items[self.page*25:self.page*25+25]

        self.menu = discord.ui.Select(
            placeholder='첨부할 아이템 선택',
            options=[
                discord.SelectOption(
                    label=item['name'][:100],
                    value=item['id'],
                    description=f"보유 수량: {item['quantity']}"
                )
                for item in rows
            ] or [
                discord.SelectOption(
                    label='첨부 가능한 아이템 없음',
                    value='none'
                )
            ],
            disabled=not rows
        )

        self.menu.callback = self.choose
        self.add_item(self.menu)

        self.previous.disabled = self.page == 0
        self.following.disabled = (
            (self.page+1)*25 >= len(self.items)
        )

    def embed(self):
        """아이템 선택 화면과 페이지를 표시한다."""
        embed = discord.Embed(
            title='아이템 첨부',
            description='보유한 아이템을 선택해주세요.',
            color=0x3498DB
        )
        embed.set_footer(
            text=f'{self.page+1}/{max(1,(len(self.items)+24)//25)}'
        )
        return embed

    async def choose(self, interaction):
        """선택한 아이템의 수량 입력 화면을 연다."""
        item = next(
            (x for x in self.items
             if x['id'] == self.menu.values[0]),
            None
        )

        if item is None:
            raise ValueError('선택한 아이템이 없습니다.')

        await interaction.response.send_modal(
            QuantityModal(self.draft, item)
        )

    @discord.ui.button(label='이전', row=1)
    async def previous(self, interaction, button):
        """이전 아이템 목록을 표시한다."""
        view = ItemView(self.draft, self.page-1)
        await interaction.response.edit_message(
            embed=view.embed(), view=view
        )

    @discord.ui.button(label='다음', row=1)
    async def following(self, interaction, button):
        """다음 아이템 목록을 표시한다."""
        view = ItemView(self.draft, self.page+1)
        await interaction.response.edit_message(
            embed=view.embed(), view=view
        )

    @discord.ui.button(label='돌아가기', row=1)
    async def back(self, interaction, button):
        """우편 작성 화면으로 돌아간다."""
        await interaction.response.edit_message(
            embed=self.draft.embed(), view=self.draft
        )


class ComposeView(MailView):
    """우편 내용을 편집하고 최종 발송한다."""

    def __init__(self, cog, user_id, target_id, key):
        """발송 전까지 실제 재산을 변경하지 않는다."""
        super().__init__(cog, user_id)

        self.target_id = target_id
        self.key = key
        self.subject = ''
        self.body = ''
        self.amount = 0
        self.item_id = None
        self.item_name = None
        self.quantity = 0
        self.finished = False

    def embed(self):
        """현재 우편 내용과 예상 배송 시간을 표시한다."""
        sender = active_account(db.cursor(), self.user_id)
        target = active_account(db.cursor(), self.target_id)

        seconds = mail.duration(
            sender['department'], target['department']
        )

        embed = discord.Embed(
            title='✉️ 우편 작성',
            description=self.body or '본문을 입력해주세요.',
            color=0x3498DB
        )

        embed.add_field(
            name='받는 사람',
            value=f'<@{self.target_id}>',
            inline=False
        )

        embed.add_field(
            name='제목',
            value=self.subject or '제목 없음',
            inline=False
        )

        embed.add_field(
            name='첨부 Nex',
            value=nex(self.amount)
        )

        embed.add_field(
            name='보유 Nex',
            value=nex(sender['balance'])
        )

        embed.add_field(
            name='첨부 아이템',
            value=(
                f'{self.item_name} × {self.quantity}'
                if self.item_id else '없음'
            ),
            inline=False
        )

        embed.add_field(
            name='예상 배송 시간',
            value=f'{seconds//60}분 {seconds%60}초'
                  if seconds else '즉시'
        )

        embed.add_field(
            name='발송 비용',
            value='무료'
        )

        embed.set_footer(
            text='발송하면 첨부물이 차감되며 도착 시 지급됩니다.'
        )

        return embed

    @discord.ui.button(label='우편 작성', row=0)
    async def compose(self, interaction, button):
        """제목·본문·Nex 입력 화면을 연다."""
        await interaction.response.send_modal(ComposeModal(self))

    @discord.ui.button(label='아이템 첨부', row=0)
    async def attach(self, interaction, button):
        """보유 아이템 선택 화면을 연다."""
        view = ItemView(self)
        await interaction.response.edit_message(
            embed=view.embed(), view=view
        )

    @discord.ui.button(label='아이템 제거', row=0)
    async def remove_attachment(self, interaction, button):
        """작성 중인 아이템 첨부를 제거한다."""
        self.item_id = None
        self.item_name = None
        self.quantity = 0

        await interaction.response.edit_message(
            embed=self.embed(), view=self
        )

    @discord.ui.button(
        label='발송 확인',
        style=discord.ButtonStyle.success,
        row=1
    )
    async def confirm(self, interaction, button):
        """시민권과 재산을 다시 확인하고 우편을 발송한다."""
        await interaction.response.defer(ephemeral=True)

        async with self.cog.lock:
            if self.finished:
                raise ValueError('이미 종료된 우편입니다.')

            await self.cog.citizen(self.user_id)
            await self.cog.citizen(self.target_id)

            mail_id = mail.send(
                db, self.user_id, self.target_id,
                self.subject, self.body, self.amount,
                self.item_id, self.quantity, self.key
            )

            self.finished = True

        embed = discord.Embed(
            title='✅ 우편 발송 완료',
            description=f'우편 #{mail_id}가 발송되었습니다.',
            color=0x2ECC71
        )

        embed.set_footer(
            text='/우편함 확인에서 배송 상태를 확인할 수 있습니다.'
        )

        await interaction.edit_original_response(
            embed=embed, view=None
        )

        self.stop()

    @discord.ui.button(
        label='취소',
        style=discord.ButtonStyle.danger,
        row=1
    )
    async def cancel(self, interaction, button):
        """재산 변경 없이 작성 중인 우편을 취소한다."""
        await interaction.response.defer(ephemeral=True)

        async with self.cog.lock:
            if self.finished:
                raise ValueError('이미 종료된 우편입니다.')

            self.finished = True

        await interaction.edit_original_response(
            embed=discord.Embed(title='우편 작성 취소'),
            view=None
        )

        self.stop()


def mail_status(row):
    """배송 진행률과 실제 지급 상태를 구분하여 표시한다."""
    if row['delivered_at'] is not None:
        return '배송 완료 · 100%'

    remaining = max(0, row['arrival_at']-int(time.time()))

    if remaining == 0:
        return '도착 처리 대기'

    return (
        f'배송 중 · {mail.progress(row)}% · '
        f'{remaining//60}분 {remaining%60}초 남음'
    )


class InboxView(MailView):
    """받은 우편과 보낸 우편의 목록 및 상세 내용을 제공한다."""

    def __init__(self, cog, user_id, mode='received',
                 page=0, selected=None):
        """사용자 본인의 우편만 조회한다."""
        super().__init__(cog, user_id)

        self.mode = mode
        self.page = max(0, page)

        condition = (
            'recipient_id=? AND delivered_at IS NOT NULL'
            if mode == 'received' else 'sender_id=?'
        )

        self.total = db.execute(
            f'SELECT COUNT(*) FROM citizen_mail WHERE {condition}',
            (user_id,)
        ).fetchone()[0]

        self.page = min(
            self.page, max(0, (self.total-1)//10)
        )

        self.rows = db.execute(
            f'SELECT * FROM citizen_mail WHERE {condition} '
            'ORDER BY id DESC LIMIT 10 OFFSET ?',
            (user_id, self.page*10)
        ).fetchall()

        self.selected = selected

        self.menu = discord.ui.Select(
            placeholder='우편 상세 보기',
            options=[
                discord.SelectOption(
                    label=row['title'][:100],
                    value=str(row['id']),
                    description=mail_status(row)[:100],
                    default=row['id'] == selected
                )
                for row in self.rows
            ] or [
                discord.SelectOption(
                    label='우편 없음',
                    value='none'
                )
            ],
            disabled=not self.rows,
            row=1
        )

        self.menu.callback = self.choose
        self.add_item(self.menu)

        self.previous.disabled = self.page == 0
        self.following.disabled = (
            (self.page+1)*10 >= self.total
        )

    def embed(self):
        """우편 목록 또는 선택한 우편의 내용을 표시한다."""
        title = (
            '📥 받은 우편'
            if self.mode == 'received'
            else '📤 보낸 우편'
        )

        embed = discord.Embed(
            title=title,
            color=0x3498DB
        )

        row = next(
            (r for r in self.rows if r['id'] == self.selected),
            None
        )

        if row:
            rate = mail.progress(row)
            filled = rate//10
            bar = '█'*filled + '░'*(10-filled)

            embed.description = (
                f"**{discord.utils.escape_markdown(row['title'])}**"
                f"\n\n{row['body'] or '본문 없음'}"
            )

            embed.add_field(
                name='보낸 사람',
                value=f"<@{row['sender_id']}>"
            )

            embed.add_field(
                name='받는 사람',
                value=f"<@{row['recipient_id']}>"
            )

            embed.add_field(
                name='첨부 Nex',
                value=nex(row['nex'])
            )

            if row['item_id']:
                item = ContentService(db).item(
                    db.cursor(), row['item_id']
                )
                embed.add_field(
                    name='첨부 아이템',
                    value=f"{item['name']} × {row['quantity']}",
                    inline=False
                )

            embed.add_field(
                name='배송 상태',
                value=f'{bar} {rate}%\n{mail_status(row)}',
                inline=False
            )

            embed.add_field(
                name='발송 시각',
                value=f"<t:{row['sent_at']}:f>"
            )

            embed.add_field(
                name='도착 시각' if row['delivered_at']
                     else '도착 예정',
                value=(
                    f"<t:{row['delivered_at'] or row['arrival_at']}:f>"
                )
            )

        else:
            lines = []

            for r in self.rows:
                unread = (
                    '🔵 ' if self.mode == 'received'
                    and r['read_at'] is None else ''
                )

                subject = discord.utils.escape_markdown(r['title'])

                lines.append(
                    f"{unread}**#{r['id']} · {subject}**\n"
                    f"{mail_status(r)}"
                )

            embed.description = (
                '\n\n'.join(lines) or '우편이 없습니다.'
            )

        embed.set_footer(
            text=f'{self.page+1}/{max(1,(self.total+9)//10)}'
        )

        return embed

    async def update(self, interaction, mode=None,
                     page=None, selected=None):
        """최신 배송 상태를 조회하고 화면을 교체한다."""
        view = InboxView(
            self.cog, self.user_id,
            self.mode if mode is None else mode,
            self.page if page is None else page,
            selected
        )

        await interaction.response.edit_message(
            embed=view.embed(),
            view=view,
            allowed_mentions=MENTIONS
        )

    async def choose(self, interaction):
        """선택한 우편을 열고 받은 우편은 읽음 처리한다."""
        ident = int(self.menu.values[0])

        if self.mode == 'received':
            async with self.cog.lock:
                mail.mark_read(db, self.user_id, ident)

        await self.update(interaction, selected=ident)

    @discord.ui.button(label='받은 우편', row=0)
    async def received(self, interaction, button):
        """받은 우편 목록을 표시한다."""
        await self.update(interaction, 'received', 0)

    @discord.ui.button(label='보낸 우편', row=0)
    async def sent(self, interaction, button):
        """발송 우편과 배송 상태를 표시한다."""
        await self.update(interaction, 'sent', 0)

    @discord.ui.button(label='새로고침', row=0)
    async def refresh(self, interaction, button):
        """현재 배송 진행률을 다시 계산한다."""
        await self.update(
            interaction, selected=self.selected
        )

    @discord.ui.button(label='이전', row=2)
    async def previous(self, interaction, button):
        """이전 우편 목록으로 이동한다."""
        await self.update(interaction, page=self.page-1)

    @discord.ui.button(label='다음', row=2)
    async def following(self, interaction, button):
        """다음 우편 목록으로 이동한다."""
        await self.update(interaction, page=self.page+1)

    @discord.ui.button(label='목록', row=2)
    async def back(self, interaction, button):
        """상세 내용에서 우편 목록으로 돌아간다."""
        await self.update(interaction)

    @discord.ui.button(label='우편 작성', row=2)
    async def compose(self, interaction, button):
        """우편함에서 새로운 우편을 작성한다."""
        await interaction.response.edit_message(
            embed=discord.Embed(
                title='✉️ 우편 발송',
                description='받는 사람을 선택해주세요.'
            ),
            view=RecipientView(self.cog, self.user_id)
        )
