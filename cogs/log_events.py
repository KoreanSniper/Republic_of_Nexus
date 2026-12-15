"""서버·역할·멤버·음성 이벤트를 추가 네트워크 조회 없이 통합 로그에 저장한다."""

import time
import uuid
from types import SimpleNamespace

from discord.ext import commands

from util.log_store import append
from util.moderation import transaction


def channel_state(channel):
    """채널 종류·설정·권한 덮어쓰기의 공개 상태만 직렬화한다."""
    permissions=[]
    for target,overwrite in getattr(channel,'overwrites',{}).items():
        allow,deny=overwrite.pair()
        permissions.append({'대상':target.id,'허용':allow.value,'거부':deny.value})
    return dict(이름=channel.name,종류=str(channel.type),카테고리=getattr(channel,'category_id',None),
        설명=getattr(channel,'topic',None),위치=getattr(channel,'position',None),
        NSFW=getattr(channel,'nsfw',None),슬로우모드=getattr(channel,'slowmode_delay',None),
        인원제한=getattr(channel,'user_limit',None),비트레이트=getattr(channel,'bitrate',None),
        권한=sorted(permissions,key=lambda item:item['대상']))


def changed(before,after):
    """동일한 필드는 생략하고 실제 이전·이후 값만 표시한다."""
    return {key:{'이전':before.get(key),'이후':value} for key,value in after.items() if before.get(key)!=value}


class ServerLogEvents:
    """AuditLogs Cog가 사용하는 상태 변화 수집 리스너 묶음이다."""

    def server_record(self,guild,title,target,details,*,channel=None,actor=None,kinds=None,key=None):
        """지정 서버 사건만 기록하고 불명확한 실행자는 임의로 추정하지 않는다."""
        if guild.id != self.bot.target_guild.id:return
        with transaction(self.db) as cursor:
            append(cursor,key or f'gateway:{uuid.uuid4().hex}',kinds or ['server'],title,
                actor=actor,target=target,channel=channel,details=details,result='기록',token=getattr(self.bot.http,'token',None))

    @commands.Cog.listener()
    async def on_guild_channel_create(self,channel):
        """텍스트·음성·포럼·카테고리 생성을 기록한다."""
        self.server_record(channel.guild,'채널·카테고리 생성',channel.id,channel_state(channel),channel=channel.id)

    @commands.Cog.listener()
    async def on_guild_channel_update(self,before,after):
        """채널 이름·종류·설정·권한 변경만 기록한다."""
        differences=changed(channel_state(before),channel_state(after))
        if differences:self.server_record(after.guild,'채널·권한 변경',after.id,differences,channel=after.id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self,channel):
        """삭제 시점에 알고 있는 채널 설정을 보존한다."""
        self.server_record(channel.guild,'채널·카테고리 삭제',channel.id,channel_state(channel),channel=channel.id)

    @commands.Cog.listener()
    async def on_thread_create(self,thread):
        """포럼 게시물과 스레드 생성을 기록한다."""
        self.server_record(thread.guild,'게시물·스레드 생성',thread.id,{'이름':thread.name,'상위 채널':thread.parent_id},channel=thread.id,actor=thread.owner_id)

    @commands.Cog.listener()
    async def on_thread_update(self,before,after):
        """스레드 제목·보관·잠금 설정 변화를 기록한다."""
        differences=changed({key:getattr(before,key,None) for key in ('name','archived','locked','slowmode_delay')},
                            {key:getattr(after,key,None) for key in ('name','archived','locked','slowmode_delay')})
        if differences:self.server_record(after.guild,'게시물·스레드 변경',after.id,differences,channel=after.id)

    @commands.Cog.listener()
    async def on_thread_delete(self,thread):
        """스레드 삭제를 기록하고 본문을 다시 수집하지 않는다."""
        self.server_record(thread.guild,'게시물·스레드 삭제',thread.id,{'이름':thread.name},channel=thread.id)

    def role_state(self,role):
        """역할의 이름·색상·권한·계층·멘션 가능 여부를 읽는다."""
        return dict(이름=role.name,색상=role.colour.value,권한=role.permissions.value,
                    위치=role.position,분리표시=role.hoist,멘션가능=role.mentionable)

    @commands.Cog.listener()
    async def on_guild_role_create(self,role):
        """역할 생성을 기록한다."""
        self.server_record(role.guild,'역할 생성',role.id,self.role_state(role))

    @commands.Cog.listener()
    async def on_guild_role_update(self,before,after):
        """역할 권한과 설정의 실제 변경을 기록한다."""
        differences=changed(self.role_state(before),self.role_state(after))
        if differences:self.server_record(after.guild,'역할·권한 변경',after.id,differences)
        if after.guild.id==self.bot.target_guild.id:await self.restrict_views(after.guild)

    @commands.Cog.listener()
    async def on_guild_role_delete(self,role):
        """역할 삭제 직전 설정을 보존한다."""
        self.server_record(role.guild,'역할 삭제',role.id,self.role_state(role))
        if role.guild.id==self.bot.target_guild.id:await self.restrict_views(role.guild)

    @commands.Cog.listener()
    async def on_member_join(self,member):
        """멤버 입국을 기록한다."""
        self.server_record(member.guild,'멤버 입장',member.id,{'이름':member.display_name,'봇':member.bot},actor=member.id)

    @commands.Cog.listener()
    async def on_raw_member_remove(self,payload):
        """멤버 캐시 유무와 관계없이 퇴장을 기록하되 자발적 퇴장으로 단정하지 않는다."""
        if payload.guild_id != self.bot.target_guild.id:return
        self.server_record(SimpleNamespace(id=payload.guild_id),'멤버 퇴장',payload.user.id,{},
                           key=f'member-leave:{payload.guild_id}:{payload.user.id}:{time.time_ns()}')
        for panel in list(self.views):
            if panel.user==payload.user.id:await panel.revoke()

    @commands.Cog.listener()
    async def on_member_update(self,before,after):
        """닉네임·역할 변경과 Discord 타임아웃 변화를 한 사건으로 기록한다."""
        old=dict(닉네임=before.nick,역할=[role.id for role in before.roles],타임아웃=str(before.timed_out_until) if before.timed_out_until else None)
        new=dict(닉네임=after.nick,역할=[role.id for role in after.roles],타임아웃=str(after.timed_out_until) if after.timed_out_until else None)
        differences=changed(old,new)
        if differences:self.server_record(after.guild,'멤버 닉네임·역할·제한 변경',after.id,differences,
            kinds=['server','punishment'] if '타임아웃' in differences else ['server'])
        if after.guild.id==self.bot.target_guild.id:await self.restrict_views(after.guild,after.id)

    @commands.Cog.listener()
    async def on_member_ban(self,guild,user):
        """밴 사건을 처벌·서버변경 양쪽에서 조회 가능하게 기록한다."""
        self.server_record(guild,'서버 밴',user.id,{},kinds=['punishment','server'])

    @commands.Cog.listener()
    async def on_member_unban(self,guild,user):
        """밴 해제 사건을 한 번 기록한다."""
        self.server_record(guild,'서버 밴 해제',user.id,{},kinds=['punishment','server'])

    @commands.Cog.listener()
    async def on_voice_state_update(self,member,before,after):
        """음성 입장·퇴장·이동과 서버 음소거·스피커 차단을 기록한다."""
        old=dict(채널=before.channel.id if before.channel else None,서버음소거=before.mute,서버스피커차단=before.deaf)
        new=dict(채널=after.channel.id if after.channel else None,서버음소거=after.mute,서버스피커차단=after.deaf)
        differences=changed(old,new)
        if not differences:return
        title='음성채널 상태 변경'
        if old['채널']!=new['채널']:
            title='음성채널 입장' if old['채널'] is None else '음성채널 퇴장·연결 해제' if new['채널'] is None else '음성채널 이동'
        self.server_record(member.guild,title,member.id,differences,channel=new['채널'] or old['채널'],
            actor=member.id if old['채널'] is None else None,kinds=['voice'])

    @commands.Cog.listener()
    async def on_guild_update(self,before,after):
        """운영에 영향을 주는 공개 서버 설정 변화를 기록한다."""
        keys=('name','description','verification_level','default_notifications','explicit_content_filter','afk_timeout','preferred_locale')
        differences=changed({key:str(getattr(before,key,None)) for key in keys},{key:str(getattr(after,key,None)) for key in keys})
        if differences:self.server_record(after,'서버 설정 변경',after.id,differences)
        if after.id==self.bot.target_guild.id:await self.restrict_views(after)

    @commands.Cog.listener()
    async def on_disconnect(self):
        """개발용 연결 중단은 별도 콘솔·파일 로그에만 남긴다."""
        import logging
        logging.getLogger(__name__).warning('Discord 연결 중단 · 기존 DB 로그는 보존됩니다.')
