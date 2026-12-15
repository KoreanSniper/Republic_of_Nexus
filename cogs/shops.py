"""기업 시스템 없이 상점·상품·양도 우편을 독립 운영한다."""

import json
import logging
from pathlib import Path
import time

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.economy import active_account
from util.moderation import transaction
from util.shops import require_shop,offer_shop,resolve_shop,shop_policy
from util.shop_catalog import register_goods,sync_catalog_metadata
from util.shop_schema import migrate_shops
from util.shop_views import ShopDashboard,shop_offer_embed,safe
from util.shop_mail import ShopOfferView,ShopInboxView
from util.embed import create_embed

LOGGER=logging.getLogger(__name__)
ROOT=Path(__file__).resolve().parents[1]


class Shops(commands.Cog):
    """상점 기능에 필요한 설정·권한·영구 버튼·전송 작업만 관리한다."""

    def __init__(self, bot):
        """기존 경제 잠금을 공유하고 상점 View를 보관한다."""
        self.bot=bot
        self.lock=bot.get_cog('Economy').lock
        self.policy=None
        self.shop_views,self.offer_views={},{}

    async def cog_load(self):
        """상점 전용 공개 설정과 보존형 스키마·버튼을 연결한다."""
        path=Path(self.bot.public_config.get('SHOP_CONFIG_PATH') or 'config/shops.json')
        self.policy=json.loads((path if path.is_absolute() else ROOT/path).read_text(encoding='utf-8-sig'))
        shop_policy(self.policy)
        with transaction(db) as cursor:
            migrate_shops(cursor)
            register_goods(cursor,self.policy.get('goods',[]))
            sync_catalog_metadata(cursor,self.policy.get('goods',[]))
            cursor.execute("INSERT INTO settings(key,value,description) VALUES ('shop.notifications',?,'신규 상점 공지 자격 설정') ON CONFLICT(key) DO UPDATE SET value=excluded.value",(json.dumps(self.policy.get('notifications',{})),))
        from util.shop_legacy import detach_legacy_shops
        detach_legacy_shops(db)
        for row in db.execute('SELECT id FROM shops'):
            self.shop_view(row['id'])
        for row in db.execute('SELECT id FROM shop_offers'):
            self.offer_view(row['id'])

    def cog_unload(self):
        """상점 작업과 View를 정리하고 보관 데이터는 유지한다."""
        self.worker.cancel()
        for view in (*self.shop_views.values(),*self.offer_views.values()):
            view.stop()

    @commands.Cog.listener()
    async def on_interaction(self,interaction):
        """재시작 전 또는 만료된 상점 개인 UI를 재실행하도록 안내한다."""
        from util.shop_ui import handle_expired_ui
        await handle_expired_ui(self,interaction)

    @commands.Cog.listener()
    async def on_ready(self):
        """재접속 시 우편·상점 로그 전송만 시작한다."""
        if not self.worker.is_running():
            self.worker.start()

    def require(self, interaction):
        """지정 서버의 사람 사용자에게만 상점 조작을 허용한다."""
        if interaction.guild_id!=self.bot.target_guild.id or not isinstance(interaction.user,discord.Member) or interaction.user.bot:
            raise ValueError('지정 서버에서 이용해주세요.')
        if not self.bot.citizen_role_id or self.bot.citizen_role_id not in {r.id for r in interaction.user.roles}:
            raise ValueError('현재 시민권을 가진 시민만 상점을 이용할 수 있습니다.')

    async def citizen(self, user_id):
        """현재 시민 역할과 활성 계좌를 실제 서버에서 확인한다."""
        guild=self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            raise ValueError('지정 서버를 찾을 수 없습니다.')
        member=await guild.fetch_member(user_id)
        if member.bot or not self.bot.citizen_role_id or self.bot.citizen_role_id not in {r.id for r in member.roles}:
            raise ValueError('현재 시민권을 가진 시민만 이용할 수 있습니다.')
        active_account(db.cursor(),user_id)
        return member

    async def error(self, interaction, error):
        """상점 처리 실패를 기록한 뒤 기존 비공개 경제 안내로 전달한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        from util.shop_logging import queue_shop_error
        from util.audit_logs import redact_content
        original=getattr(error,'original',error)
        try:
            token=getattr(getattr(self.bot,'http',None),'token',None)
            if not getattr(original,'_shop_logged',False):
                queue_shop_error(db,interaction.user.id,redact_content(str(original),token))
        except Exception:
            LOGGER.exception('상점 오류 로그 저장 실패')
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    def portal(self):
        """새 명세의 이름 선택형 개인 상점 화면을 반환한다."""
        from util.shop_portal import ShopPortal
        return ShopPortal(self,db)

    async def inventory(self,interaction):
        """상품명·지역 선택형 개인 보관함을 연다."""
        from util.shop_inventory_views import InventoryService
        await InventoryService(self.portal()).listing(interaction)

    def shop_view(self, shop_id):
        """기존 공개 상점 메뉴의 고정 식별자를 재등록한다."""
        if shop_id not in self.shop_views:
            self.shop_views[shop_id]=ShopDashboard(self,shop_id)
            self.bot.add_view(self.shop_views[shop_id])
        return self.shop_views[shop_id]

    def offer_view(self, offer_id):
        """새 양도 버튼과 삭제 전 상점 DM 버튼을 모두 연결한다."""
        if offer_id not in self.offer_views:
            for legacy in (False,True):
                view=ShopOfferView(self,offer_id,legacy)
                self.offer_views[(offer_id,legacy)]=view
                self.bot.add_view(view)
            self.offer_views[offer_id]=self.offer_views[(offer_id,False)]
        return self.offer_views[offer_id]

    async def shop_transfer(self, interaction, user_id, shop_id,request_key=None):
        """시민권을 확인하고 상대방 수락 전에는 양도 우편만 보관한다."""
        self.require(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.lock:
            await self.citizen(interaction.user.id)
            await self.citizen(user_id)
            result=offer_shop(db,shop_id,interaction.user.id,user_id,request_key or f'shop-offer:{interaction.id}',int(time.time()),self.policy)
        self.offer_view(result['offer_id'])
        await interaction.followup.send('상점 양도 제안을 우편함에 보관했습니다. 상대방 수락 시 소유권이 변경됩니다.',ephemeral=True)

    def offer_embed(self, offer_id, viewer):
        """본인의 상점 양도 제안만 조회한다."""
        return shop_offer_embed(db,offer_id,viewer)

    async def resolve(self, interaction, offer_id, accept):
        """DM 또는 우편함의 상점 양도를 현재 조건으로 재검사한다."""
        if interaction.guild_id not in (None,self.bot.target_guild.id) or interaction.user.bot:
            raise ValueError('지정 서버의 상점 양도만 처리할 수 있습니다.')
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.lock:
            from util.shop_operations import expire_shop_offers
            expire_shop_offers(db,int(time.time()))
            row=db.execute('SELECT * FROM shop_offers WHERE id=?',(offer_id,)).fetchone()
            if row is None or row['recipient_id']!=interaction.user.id:
                raise ValueError('본인의 상점 우편만 처리할 수 있습니다.')
            if accept and row['status']=='pending':
                await self.citizen(interaction.user.id)
                await self.citizen(row['sender_id'])
            state=resolve_shop(db,offer_id,interaction.user.id,accept,int(time.time()),self.policy)
        await interaction.followup.send(f"상점 양도: {dict(accepted='수락 완료',rejected='거절 완료',expired='만료됨',cancelled='취소됨').get(state,'처리 완료')}",ephemeral=True)

    def mail_rows(self, user_id, offset):
        """기업 우편을 처리하지 않고 상점 양도만 페이지 조회한다."""
        return db.execute('''SELECT s.id offer_id FROM mailbox_messages m JOIN shop_offers s ON s.id=m.shop_offer_id
            WHERE m.recipient_id=? ORDER BY m.id DESC LIMIT 20 OFFSET ?''',(user_id,offset)).fetchall()

    async def inbox(self, interaction):
        """기존 우편함 명령에서 상점 양도 화면을 연다."""
        self.require(interaction)
        view=ShopInboxView(self,interaction.user.id)
        await interaction.response.send_message(embed=view.embed(),view=view,ephemeral=True)

    @tasks.loop(seconds=15)
    async def worker(self):
        """기업 생산·운송 없이 상점 전송 대기 작업만 재시도한다."""
        try:
            from util.shop_operations import expire_shop_offers
            async with self.lock:
                expire_shop_offers(db,int(time.time()))
            if hasattr(self,'ui_deadlines'):
                cutoff=time.time()-900
                self.ui_deadlines={key:value for key,value in self.ui_deadlines.items() if value>=cutoff}
            await self.deliver_mail()
            await self.deliver_events()
            await self.deliver_notices()
        except Exception:
            LOGGER.exception('상점 우편·로그 전송 실패 · 다음 주기 재시도')

    async def deliver_mail(self):
        """미전송 상점 우편은 DM 실패 후에도 보관하고 재시도한다."""
        stamp=int(time.time())
        guild=self.bot.get_guild(self.bot.target_guild.id)
        if guild is None:
            return
        rows=db.execute('''SELECT m.* FROM mailbox_messages m JOIN shop_offers s ON s.id=m.shop_offer_id
            WHERE m.dm_message_id IS NULL AND s.status='pending' AND (m.dm_attempt_at IS NULL OR m.dm_attempt_at<=?)
            ORDER BY m.id LIMIT 10''',(stamp-300,)).fetchall()
        for row in rows:
            try:
                member=await guild.fetch_member(row['recipient_id'])
                with transaction(db) as cursor:
                    cursor.execute('UPDATE mailbox_messages SET dm_attempt_at=? WHERE id=?',(stamp,row['id']))
                message=await member.send(embed=self.offer_embed(row['shop_offer_id'],row['recipient_id']),view=self.offer_view(row['shop_offer_id']),allowed_mentions=discord.AllowedMentions.none())
            except (discord.HTTPException,ValueError) as error:
                with transaction(db) as cursor:
                    cursor.execute('UPDATE mailbox_messages SET dm_attempt_at=?,dm_error=? WHERE id=?',(stamp,type(error).__name__,row['id']))
            else:
                with transaction(db) as cursor:
                    cursor.execute('UPDATE mailbox_messages SET dm_message_id=?,dm_error=NULL WHERE id=?',(message.id,row['id']))

    async def deliver_events(self):
        """거래와 관리 기록을 전용 로그 채널에 전송하고 실패 시 재시도한다."""
        from util.shop_logging import log_embed
        channel_id=self.bot.public_config.get('SHOP_LOG_CHANNEL_ID') or self.bot.command_log_channel_id
        if not channel_id:
            return
        channel_id=int(channel_id)
        rows=db.execute('SELECT * FROM shop_events WHERE delivered_at IS NULL AND next_attempt<=? ORDER BY id LIMIT 10',(int(time.time()),)).fetchall()
        if not rows:
            return
        channel=self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if not isinstance(channel,(discord.TextChannel,discord.Thread)) or channel.guild.id!=self.bot.target_guild.id:
            raise ValueError('상점 로그 채널은 지정 서버의 채널이어야 합니다.')
        for row in rows:
            try:
                await channel.send(embed=log_embed(db,row),allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException as error:
                with transaction(db) as cursor:
                    cursor.execute('UPDATE shop_events SET error=?,next_attempt=? WHERE id=?',(type(error).__name__,int(time.time())+60,row['id']))
            else:
                with transaction(db) as cursor:
                    cursor.execute('UPDATE shop_events SET delivered_at=?,error=NULL WHERE id=?',(int(time.time()),row['id']))

    async def deliver_notices(self):
        """설정한 개설·폐점 공지만 전송하며 일반 거래는 국가 뉴스에 보내지 않는다."""
        from util.shop_logging import notice_embed
        channel_id=self.bot.public_config.get('SHOP_NOTIFICATION_CHANNEL_ID')
        flags=self.policy.get('notifications',{})
        events=[]
        if flags.get('creation'):
            events.append('상점 신설')
        if flags.get('closure'):
            events.extend(('상점 폐점','상점 강제 폐점'))
        if not channel_id or not events:
            return
        placeholders=','.join('?' for _ in events)
        rows=db.execute(f'SELECT * FROM shop_events WHERE notice_eligible=1 AND notice_sent_at IS NULL AND notice_next_attempt<=? AND event IN ({placeholders}) ORDER BY id LIMIT 10',(int(time.time()),*events)).fetchall()
        if not rows:
            return
        channel_id=int(channel_id)
        channel=self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if not isinstance(channel,(discord.TextChannel,discord.Thread)) or channel.guild.id!=self.bot.target_guild.id:
            raise ValueError('상점 공지 채널은 지정 서버의 채널이어야 합니다.')
        for row in rows:
            try:
                await channel.send(embed=notice_embed(row),allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException as error:
                with transaction(db) as cursor:
                    cursor.execute('UPDATE shop_events SET notice_error=?,notice_next_attempt=? WHERE id=?',(type(error).__name__,int(time.time())+60,row['id']))
            else:
                with transaction(db) as cursor:
                    cursor.execute('UPDATE shop_events SET notice_sent_at=?,notice_error=NULL WHERE id=?',(int(time.time()),row['id']))


async def setup(bot):
    """상점 전용 처리기를 등록한다."""
    await bot.add_cog(Shops(bot))
