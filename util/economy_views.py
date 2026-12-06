"""개인 계좌와 송금 확인 및 거래 조회에 쓰는 비공개 경제 화면을 제공한다."""

import time

import discord

from util.db_setup import db
from util.economy import active_account, nex, transfer


class PersonalView(discord.ui.View):
    """경제 화면의 사용자와 서버를 제한하고 처리 실패를 비공개로 전달한다."""

    def __init__(self, cog, user_id):
        """화면을 열었던 시민에게만 3분 동안 조작을 허용한다."""
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id

    async def interaction_check(self, interaction):
        """조회자와 지정 서버가 일치하는지 확인한다."""
        self.cog.require_guild(interaction)
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 경제 화면에서 사용하세요.", ephemeral=True)
            return False
        return True

    async def on_error(self, interaction, error, item):
        """버튼 처리 오류도 기존 경제 명령 오류 처리기로 전달한다."""
        await self.cog.cog_app_command_error(interaction, error)


class AccountView(PersonalView):
    """개인 계좌에서 송금과 거래내역 및 보유 주식 화면을 연다."""

    @discord.ui.button(label="송금하기", style=discord.ButtonStyle.success)
    async def remit(self, interaction: discord.Interaction, button: discord.ui.Button):
        """서버 내 송금 대상 선택 메뉴를 비공개로 표시한다."""
        await interaction.response.send_message("송금받을 시민을 선택하세요.", view=RecipientView(self.cog, self.user_id), ephemeral=True)

    @discord.ui.button(label="거래내역", style=discord.ButtonStyle.secondary)
    async def history(self, interaction: discord.Interaction, button: discord.ui.Button):
        """조회자의 거래내역을 페이지와 종류 필터로 표시한다."""
        await self.cog.show_history(interaction)

    @discord.ui.button(label="보유주식", style=discord.ButtonStyle.secondary)
    async def holdings(self, interaction: discord.Interaction, button: discord.ui.Button):
        """기존 DB에 기록된 본인의 보유 주식만 조회한다."""
        await self.cog.show_holdings(interaction)


class RecipientView(PersonalView):
    """송금 대상 시민을 선택하고 금액 입력 화면으로 연결한다."""

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="송금받을 시민 선택", min_values=1, max_values=1)
    async def recipient(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        """선택한 수신자를 고정한 송금 입력 모달을 연다."""
        target = select.values[0]
        if target.bot or target.id == interaction.user.id:
            await interaction.response.send_message("봇이나 자신에게 송금할 수 없습니다.", ephemeral=True)
            return
        await interaction.response.send_modal(TransferModal(self.cog, self.user_id, target.id))


class TransferModal(discord.ui.Modal, title="Nex 송금"):
    """수신자를 고정하고 정수 금액과 선택 사유를 입력받는다."""

    amount = discord.ui.TextInput(label="보낼 금액 (정수 Nex)", placeholder="1000", max_length=13)
    note = discord.ui.TextInput(label="송금 사유", required=False, max_length=300)

    def __init__(self, cog, user_id, target_id):
        """입력 화면을 연 시민과 선택한 수신자를 저장한다."""
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.target_id = target_id

    async def on_submit(self, interaction):
        """금액을 정수로 읽고 실제 출금 전 확인 화면을 표시한다."""
        self.cog.require_guild(interaction)
        if interaction.user.id != self.user_id:
            raise ValueError("본인이 연 송금 화면만 사용할 수 있습니다.")
        raw = str(self.amount).strip()
        if not raw.isascii() or not raw.isdecimal():
            raise ValueError("금액에는 양의 정수만 입력하세요.")
        await self.cog.prepare_transfer(interaction, self.target_id, int(raw), str(self.note))

    async def on_error(self, interaction, error):
        """모달 입력 오류를 경제 명령의 비공개 오류 처리기로 전달한다."""
        await self.cog.cog_app_command_error(interaction, error)


class TransferConfirmation(PersonalView):
    """확정 전에는 자금을 움직이지 않고 원래 요청 ID로 송금을 한 번만 처리한다."""

    def __init__(self, cog, user_id, target_id, amount, tax, note, request_key):
        """확인한 금액·세금·수신자와 영구 중복 방지 키를 보관한다."""
        super().__init__(cog, user_id)
        self.target_id = target_id
        self.amount = amount
        self.tax = tax
        self.note = note
        self.request_key = request_key
        self.finished = False

    def disable(self):
        """완료되거나 취소된 확인 화면의 모든 버튼을 비활성화한다."""
        for item in self.children:
            item.disabled = True

    @discord.ui.button(label="송금 확인", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        """재적·시민권·현재 세금과 잔액을 다시 확인한 뒤 원자적으로 송금한다."""
        await interaction.response.defer(ephemeral=True)
        async with self.cog.lock:
            if self.finished:
                await interaction.followup.send("이미 처리되거나 취소된 송금입니다.", ephemeral=True)
                return
            await self.cog.catch_up()
            member = await interaction.guild.fetch_member(self.target_id)
            if member.bot:
                raise ValueError("봇에게 송금할 수 없습니다.")
            active_account(db.cursor(), interaction.user.id)
            result = transfer(db, self.user_id, self.target_id, self.amount, self.request_key,
                              int(time.time()), self.note, expected_tax=self.tax)
            self.finished = True
            self.disable()
        embed = discord.Embed(title="✅ Nex 송금 완료", color=0x2ECC71,
                              description=f"수신자: <@{self.target_id}>\n송금액: {nex(result['amount'])}\n"
                              f"송금세: {nex(result['tax'])}\n총 출금: {nex(result['total'])}\n"
                              f"처리 직후 잔액: {nex(result['balance'])}")
        await interaction.edit_original_response(embed=embed, view=self)
        self.stop()

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        """출금하지 않고 송금 요청을 종료하며 동시 확정과 취소를 직렬화한다."""
        await interaction.response.defer(ephemeral=True)
        async with self.cog.lock:
            if self.finished:
                await interaction.followup.send("이미 처리된 송금입니다.", ephemeral=True)
                return
            self.finished = True
            self.disable()
        await interaction.edit_original_response(embed=discord.Embed(title="송금 취소", description="출금 없이 취소했습니다."), view=self)
        self.stop()


class TransactionView(PersonalView):
    """본인 거래를 종류별로 필터링하고 처음부터 마지막까지 이동한다."""

    def __init__(self, cog, user_id, rows):
        """거래 원본을 보관하고 선택 가능한 거래 종류를 구성한다."""
        super().__init__(cog, user_id)
        self.rows = [dict(row) for row in rows]
        self.kind = "all"
        self.index = 0
        kinds = sorted({self.normalize(row["transaction_type"]) for row in self.rows})
        self.filter_kind.options = [discord.SelectOption(label="전체 거래", value="all", default=True)] + [
            discord.SelectOption(label=cog.transaction_name(kind)[:100], value=kind) for kind in kinds[:24]
        ]

    @staticmethod
    def normalize(kind):
        """기존 거래를 변경하지 않고 이전 내부 이름을 현재 분류에 대응시킨다."""
        return {"daily_allowance": "allowance", "transfer_tax": "tax", "mint": "issuance"}.get(kind, kind)

    def pages(self):
        """선택한 종류의 기록을 여섯 건 단위로 나눈다."""
        rows = [row for row in self.rows if self.kind == "all" or self.normalize(row["transaction_type"]) == self.kind]
        lines = self.cog.transaction_lines(rows, self.user_id)
        return ["\n\n".join(lines[start:start + 6]) for start in range(0, len(lines), 6)] or ["해당 거래 기록이 없습니다."]

    def embed(self):
        """선택한 거래 목록과 페이지 정보를 임베드로 만든다."""
        pages = self.pages()
        self.index = min(self.index, len(pages) - 1)
        embed = discord.Embed(title="📒 Nex 개인 거래내역", description=pages[self.index], color=0xD4AF37)
        embed.set_footer(text=f"{self.index + 1}/{len(pages)} · 최근 1,000건 · 세금 출금은 별도 행으로 표시")
        return embed

    @discord.ui.select(placeholder="거래 종류 선택")
    async def filter_kind(self, interaction: discord.Interaction, select: discord.ui.Select):
        """선택한 거래 종류로 필터링하고 첫 페이지로 돌아간다."""
        self.kind = select.values[0]
        self.index = 0
        for option in select.options:
            option.default = option.value == self.kind
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="처음", row=1)
    async def first(self, interaction: discord.Interaction, button: discord.ui.Button):
        """첫 거래 페이지로 이동한다."""
        self.index = 0
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="이전", row=1)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        """현재 필터의 이전 페이지로 이동한다."""
        self.index = max(0, self.index - 1)
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="다음", style=discord.ButtonStyle.primary, row=1)
    async def following(self, interaction: discord.Interaction, button: discord.ui.Button):
        """현재 필터의 다음 페이지로 이동한다."""
        self.index = min(len(self.pages()) - 1, self.index + 1)
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="마지막", row=1)
    async def last(self, interaction: discord.Interaction, button: discord.ui.Button):
        """현재 필터의 마지막 페이지로 이동한다."""
        self.index = len(self.pages()) - 1
        await interaction.response.edit_message(embed=self.embed(), view=self)
