"""상점 개인 화면의 만료·재시작 안내와 서버·사용자 검사를 통일한다."""

import time
import uuid

import discord


def ensure_ui_state(cog):
    """현재 프로세스의 공개 UI 세션과 만료 시각 저장소를 준비한다."""
    if not hasattr(cog,'ui_session'):
        cog.ui_session=uuid.uuid4().hex[:16]
        cog.ui_deadlines={}
        cog.ui_expired_replies=set()


async def expired_notice(cog,interaction):
    """이중 콜백 응답 없이 만료된 화면의 재실행 방법을 알린다."""
    ensure_ui_state(cog)
    key=getattr(interaction,'id',id(interaction))
    if key in cog.ui_expired_replies:
        return
    cog.ui_expired_replies.add(key)
    if len(cog.ui_expired_replies)>2000:
        cog.ui_expired_replies={key}
    if not getattr(interaction.response,'is_done',lambda:False)():
        await interaction.response.send_message('만료되었거나 봇 재시작 전의 화면입니다. /상점 관리, /상점 방문 또는 /상품 보관함을 다시 실행해주세요.',ephemeral=True)


async def handle_expired_ui(cog,interaction):
    """재시작 전 또는 시간 만료 후 남은 버튼·모달에 안전한 안내만 반환한다."""
    data=getattr(interaction,'data',None) or {}
    custom=data.get('custom_id','')
    if not custom.startswith(('nexus:shop-ui:','nexus:shop-modal:')):
        return
    ensure_ui_state(cog)
    parts=custom.split(':')
    if interaction.guild_id!=cog.bot.target_guild.id or interaction.user.bot:
        return
    if len(parts)<4 or parts[2]!=cog.ui_session or cog.ui_deadlines.get(custom,0)<=time.time():
        await expired_notice(cog,interaction)


class UIFrame(discord.ui.View):
    """상점 개인 컴포넌트에 프로세스별 식별자와 만료 안내를 연결한다."""

    def __init__(self,cog,user_id,require_citizen=True):
        """조회자와 설정된 UI 수명을 보관한다."""
        ensure_ui_state(cog)
        self.cog,self.user_id,self.require_citizen=cog,user_id,require_citizen
        timeout=cog.policy['shop_policy']['confirmation_timeout_seconds']
        self.expires_at=time.time()+timeout
        self.session=cog.ui_session
        self.ui_nonce=uuid.uuid4().hex[:8]
        super().__init__(timeout=timeout)

    def add_item(self,item):
        """버튼·선택 메뉴의 원래 동작 이름을 유지하며 세션을 구분한다."""
        original=item.custom_id
        if not original.startswith('nexus:shop-ui:'):
            item.custom_id=f'nexus:shop-ui:{self.session}:{self.ui_nonce}:{original}'
        if len(item.custom_id)>100:
            raise ValueError('상점 UI 식별자가 너무 깁니다.')
        self.cog.ui_deadlines[item.custom_id]=self.expires_at
        return super().add_item(item)

    async def interaction_check(self,interaction):
        """현재 사용자·서버·자격과 화면 만료를 조작 전에 확인한다."""
        if interaction.user.id!=self.user_id:
            await interaction.response.send_message('본인의 개인 화면에서 이용해주세요.',ephemeral=True)
            return False
        if self.expires_at<=time.time() or self.session!=self.cog.ui_session:
            await expired_notice(self.cog,interaction)
            return False
        if self.require_citizen:
            self.cog.require(interaction)
        else:
            self.cog.bot.get_cog('Economy').require_guild(interaction)
        return True

    async def on_timeout(self):
        """타임아웃 이후의 컴포넌트 요청을 만료 안내로 처리한다."""
        for item in self.children:
            self.cog.ui_deadlines[item.custom_id]=0

    async def on_error(self,interaction,error,item):
        """화면 오류를 기존 개인 오류 안내에 전달한다."""
        await self.cog.error(interaction,error)


class UIModal(discord.ui.Modal):
    """재시작·시간 만료를 구분할 수 있는 상점 입력 양식이다."""

    def __init__(self,cog,title,require_citizen=True):
        """양식 세션과 만료 시각을 기록한다."""
        ensure_ui_state(cog)
        self.cog,self.require_citizen=cog,require_citizen
        timeout=cog.policy['shop_policy']['confirmation_timeout_seconds']
        self.expires_at=time.time()+timeout
        custom=f'nexus:shop-modal:{cog.ui_session}:{uuid.uuid4().hex}'
        cog.ui_deadlines[custom]=self.expires_at
        super().__init__(title=title,timeout=timeout,custom_id=custom)

    async def interaction_check(self,interaction):
        """만료된 입력은 처리하지 않고 재실행을 안내한다."""
        if self.expires_at<=time.time() or self.custom_id.split(':')[2]!=self.cog.ui_session:
            await expired_notice(self.cog,interaction)
            return False
        if self.require_citizen:
            self.cog.require(interaction)
        else:
            self.cog.bot.get_cog('Economy').require_guild(interaction)
        return True

    async def on_timeout(self):
        """유효 기간이 지난 모달을 만료 상태로 표시한다."""
        self.cog.ui_deadlines[self.custom_id]=0
