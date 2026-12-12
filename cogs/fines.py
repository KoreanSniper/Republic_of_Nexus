"""수동 벌금과 감형을 기존 제재 권한·Nex 거래·로그에 연결한다."""

import time

import discord
from discord.ext import commands

from util.db_setup import db
from util.db_utils import update_data
from util.economy import nex, validate_amount
from util.fines import levy_fine, migrate_fines, pay_unpaid_fines, reduce_fines, unpaid_fines
from util.moderation import log_result, transaction
from util.punishment import clean_reason
from util.confiscation import migrate_confiscation,confiscation_quote,confiscate
from util.command_guide import require_admin
from util.embed import create_embed


class ConfiscationConfirmation(discord.ui.View):
    """집행자의 최종 확인 이후에만 계좌의 Nex 몰수를 확정한다."""

    def __init__(self,cog,actor,target,amount,reason,request):
        """집행자·대상·확인 금액과 최초 요청 번호를 고정한다."""
        super().__init__(timeout=120)
        self.cog,self.actor,self.target,self.amount,self.reason,self.request=cog,actor,target,amount,reason,request
        self.done=False

    async def interaction_check(self,interaction):
        """원래 집행자와 관리 채널의 확인만 허용한다."""
        require_admin(interaction,self.cog.bot.public_config,self.cog.bot.target_guild.id)
        if interaction.user.id!=self.actor:raise ValueError('이 재산몰수 요청을 확인할 권한이 없습니다.')
        return True

    @discord.ui.button(label='전액 몰수 확인',style=discord.ButtonStyle.danger)
    async def confirm(self,interaction:discord.Interaction,button:discord.ui.Button):
        """최신 멤버·권한·잔액을 재확인하고 최초 요청 번호로 한 번만 집행한다."""
        if self.done:raise ValueError('이미 처리 중이거나 종료된 요청입니다.')
        self.done=True
        await interaction.response.defer(ephemeral=True)
        try:
            target=await interaction.guild.fetch_member(self.target)
            async with self.cog.economy.lock:
                await self.cog.economy.catch_up()
                async with self.cog.punishments.lock:
                    result,created=confiscate(db,interaction,target,self.reason,self.amount,self.request,int(time.time()),self.cog.bot.target_guild.id)
            embed=create_embed('재산몰수 완료',f'대상: <@{target.id}>\n몰수액: **{nex(result["amount"])}**\n처벌 번호: #{result["action_id"]}')
            embed.add_field(name='사유',value=self.reason or '미입력',inline=False)
            embed.add_field(name='집행자',value=f'<@{self.actor}>')
            if created:
                status='success'
                try:await target.send(embed=embed,allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:status='failed'
                with transaction(db) as cursor:
                    update_data(cursor,'moderation_actions',{'notice_status':status},{'id':result['action_id']})
                    log_result(cursor,'재산몰수 안내',status,'대상 DM 전송 결과',result['action_id'],self.actor)
                if status=='failed':embed.add_field(name='통지 결과',value='몰수는 완료했으나 대상에게 DM을 전달하지 못했습니다.',inline=False)
            await interaction.edit_original_response(embed=embed,view=None,allowed_mentions=discord.AllowedMentions.none())
            await self.cog.punishments.flush_logs()
        finally:self.stop()

    @discord.ui.button(label='취소',style=discord.ButtonStyle.secondary)
    async def cancel(self,interaction:discord.Interaction,button:discord.ui.Button):
        """확인 대기만 취소하며 잔액과 처벌 기록을 변경하지 않는다."""
        if self.done:raise ValueError('이미 처리 중이거나 종료된 요청입니다.')
        self.done=True;self.stop()
        await interaction.response.edit_message(embed=create_embed('재산몰수 취소','집행하지 않았습니다.'),view=None)

    async def on_error(self,interaction,error,item):
        """확인 실패를 공통 비공개 오류 처리기로 안내한다."""
        await self.cog.economy.cog_app_command_error(interaction,error)


class FinePaymentView(discord.ui.View):
    """벌금 대상 본인의 미납 납부 버튼을 재시작 후에도 처리한다."""

    def __init__(self, cog, user_id, disabled=False):
        """대상자 ID를 고정하고 사용자가 직접 누를 때만 납부한다."""
        super().__init__(timeout=None)
        self.cog,self.user_id = cog,user_id
        button = discord.ui.Button(label="미납액 납부", style=discord.ButtonStyle.success,
            custom_id=f"nexus:fines:pay:{user_id}",disabled=disabled)
        button.callback = self.pay
        self.add_item(button)

    async def pay(self, interaction):
        """버튼의 고정 대상자 정보를 납부 처리기로 전달한다."""
        await self.cog.pay(interaction,self.user_id)

    async def on_error(self, interaction, error, item):
        """예상 가능한 잔액·계좌 오류는 대상자에게만 안내한다."""
        detail = str(error) if isinstance(error,ValueError) else "납부 처리 결과를 확인하지 못했습니다. 다시 누르기 전에 계좌 내역을 확인해주세요."
        if interaction.response.is_done():
            await interaction.followup.send(detail,ephemeral=True)
        else:
            await interaction.response.send_message(detail,ephemeral=True)


class Fines(commands.Cog):
    """DB 변경 완료 후에만 DM과 로그를 보내며 안내 실패로 돈을 다시 움직이지 않는다."""

    def __init__(self, bot):
        """기존 제재·경제 처리기와 잠금을 재사용한다."""
        self.bot = bot
        self.punishments = bot.get_cog("Punishments")
        self.economy = bot.get_cog("Economy")
        self.payment_views = {}

    async def cog_load(self):
        """기존 데이터 초기화 없이 벌금 원장을 추가한다."""
        migrate_fines(db)
        migrate_confiscation(db)
        for row in db.execute("SELECT DISTINCT user_id FROM financial_fines").fetchall():
            self.payment_view(row["user_id"])

    def cog_unload(self):
        """등록한 납부 버튼만 정리하고 벌금과 거래 데이터는 보존한다."""
        for view in self.payment_views.values():
            view.stop()

    def payment_view(self, user_id):
        """대상자별 영구 버튼을 한 번 등록하고 모든 벌금 DM에 재사용한다."""
        if user_id not in self.payment_views:
            self.payment_views[user_id] = FinePaymentView(self,user_id)
            self.bot.add_view(self.payment_views[user_id])
        return self.payment_views[user_id]

    def unpaid_total(self, user_id):
        """벌금 원장의 현재 부과액에서 순징수액을 제외한 미납 합계를 반환한다."""
        rows = unpaid_fines(db.cursor(),user_id,self.bot.target_guild.id)
        return sum(max(0, row["assessed"] - row["reduced"] - row["paid"] + row["refunded"]) for row in rows)

    async def pay(self, interaction, user_id):
        """DM 본인과 서버 재적을 확인한 뒤 최신 미납만 잔액 한도에서 납부한다."""
        if interaction.user.id != user_id or interaction.user.bot:
            raise ValueError("벌금 대상자 본인만 납부할 수 있습니다.")
        if interaction.guild_id not in (None,self.bot.target_guild.id):
            raise ValueError("지정 서버의 벌금만 납부할 수 있습니다.")
        await interaction.response.defer(ephemeral=True,thinking=True)
        guild = self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            raise ValueError("지정 서버를 확인할 수 없습니다. 잠시 후 다시 시도해주세요.")
        try:
            await guild.fetch_member(user_id)
        except discord.NotFound as error:
            raise ValueError("서버 재적 상태와 시민 계좌를 확인해주세요.") from error
        async with self.economy.lock:
            await self.economy.catch_up()
            async with self.punishments.lock:
                result,created = pay_unpaid_fines(db,interaction.id,user_id,self.bot.target_guild.id,int(time.time()))
        embed = discord.Embed(title="💰 벌금 미납액 납부 결과",color=0x2ECC71 if result["paid"] else 0xE67E22,
            description=f"이번 납부: {nex(result['paid'])}\n남은 미납: {nex(result['due'])}\n보유 잔액: {nex(result['balance'])}")
        if result["due"]:
            embed.set_footer(text="잔액 부족분은 미납으로 유지됩니다. Nex를 마련한 후 다시 납부할 수 있습니다.")
        else:
            embed.set_footer(text="현재 납부할 미납 벌금이 없습니다.")
        await interaction.followup.send(embed=embed,ephemeral=True)
        if result["due"] == 0 and interaction.message:
            try:
                await interaction.message.edit(view=FinePaymentView(self,user_id,disabled=True))
            except discord.HTTPException:
                pass
        await self.punishments.flush_logs()

    async def levy(self, interaction, target, amount, reason):
        """지원금을 정산한 후 가능한 잔액을 징수하고 미납을 보관한다."""
        self.punishments.require_guild(interaction)
        validate_amount(amount)
        reason = clean_reason(reason, allow_empty=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.economy.lock:
            await self.economy.catch_up()
            async with self.punishments.lock:
                result, created = levy_fine(db, interaction, target, amount, reason, int(time.time()), self.bot.target_guild.id)
        if created:
            embed = discord.Embed(title="💰 벌금 통지서", color=0xE67E22,
                                  description=f"대상: <@{target.id}>\n처벌 번호: #{result['action_id']}\n"
                                  f"부과 벌금: {nex(result['amount'])}\n징수액: {nex(result['paid'])}\n미납액: {nex(result['due'])}")
            embed.add_field(name="사유", value=reason or "미입력", inline=False)
            embed.add_field(name="집행자", value=f"<@{interaction.user.id}>")
            embed.timestamp = discord.utils.utcnow()
            await self.notify(interaction, target, embed, [result["action_id"]])
        await interaction.followup.send(f"{'벌금 부과' if created else '이미 처리한 벌금'} #{result['action_id']}\n"
                                        f"부과 {nex(result['amount'])} · 징수 {nex(result['paid'])} · 미납 {nex(result['due'])}", ephemeral=True)
        await self.punishments.flush_logs()

    async def confiscation(self,interaction,target,reason):
        """보유 Nex 전액과 몰수 범위를 집행자에게 보여주고 최종 확인을 받는다."""
        require_admin(interaction,self.bot.public_config,self.bot.target_guild.id)
        reason=clean_reason(reason,allow_empty=True)
        await interaction.response.defer(ephemeral=True)
        async with self.economy.lock:
            await self.economy.catch_up()
            async with self.punishments.lock:
                amount,_,_=confiscation_quote(db.cursor(),interaction,target,self.bot.target_guild.id)
        embed=create_embed('재산몰수 확인',f'대상: <@{target.id}>\n몰수 예정액: **{nex(amount)}**\n계좌의 보유 Nex 전액을 몰수합니다.')
        embed.add_field(name='사유',value=reason or '미입력',inline=False)
        embed.set_footer(text='2분 안에 확인하세요. 확정 시 권한과 잔액을 다시 확인합니다.')
        await interaction.followup.send(embed=embed,view=ConfiscationConfirmation(self,interaction.user.id,target.id,amount,reason,interaction.id),ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())

    async def reduce(self, interaction, target, count):
        """Count를 정수 Nex로 해석하고 생략하면 오래된 벌금부터 전부 해제한다."""
        self.punishments.require_guild(interaction)
        amount = None
        if count is not None:
            raw = count.strip()
            if not raw.isascii() or not raw.isdecimal():
                raise ValueError("벌금 Count는 차감할 양의 정수 Nex여야 합니다.")
            amount = validate_amount(int(raw))
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.economy.lock:
            await self.economy.catch_up()
            async with self.punishments.lock:
                result, created = reduce_fines(db, interaction, target, amount, int(time.time()), self.bot.target_guild.id)
        if created:
            embed = discord.Embed(title="벌금 감형 통지서", color=0x2ECC71,
                                  description=f"대상: <@{target.id}>\n감형: {nex(result['reduced'])}\n"
                                  f"환불 금액: {nex(result['refunded'])}\n미납액부터 감형하고 초과 납부금만 환불했습니다.")
            embed.add_field(name="집행자", value=f"<@{interaction.user.id}>")
            embed.timestamp = discord.utils.utcnow()
            await self.notify(interaction, target, embed, result["action_ids"], initial=False)
        await interaction.followup.send(f"벌금 {result['count']}건 · 감형 {nex(result['reduced'])} · 환불 {nex(result['refunded'])}", ephemeral=True)
        await self.punishments.flush_logs()

    async def notify(self, interaction, target, embed, action_ids, initial=True):
        """벌금 DM 결과를 기록하고 실패해도 징수·환불을 재실행하지 않는다."""
        status = "success"
        try:
            view = self.payment_view(target.id) if self.unpaid_total(target.id)>0 else None
            if view:
                embed.add_field(name="미납액 납부",value="아래 버튼으로 본인의 미납 벌금을 오래된 순서부터 납부할 수 있습니다. 잔액이 부족하면 가능한 금액만 납부합니다.",inline=False)
            await target.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            status = "failed"
        with transaction(db) as cursor:
            for action_id in action_ids:
                if initial:
                    update_data(cursor, "moderation_actions", {"notice_status": status, "status": "partial" if status == "failed" else "success"}, {"id": action_id})
                log_result(cursor, "벌금 안내" if initial else "벌금 감형 안내", status, "벌금 통지서 DM 전송 결과", action_id, interaction.user.id)
        if status == "failed":
            interaction.extras["audit_result"] = "partial"
            await interaction.followup.send("금액 처리는 완료했으나 대상의 DM 전송에 실패했습니다.", ephemeral=True)


async def setup(bot):
    """경제 처리기 뒤에 벌금 Cog를 연결한다."""
    await bot.add_cog(Fines(bot))
