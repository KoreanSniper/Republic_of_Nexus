"""선거 채널의 관리 대상 권한만 스냅샷·적용·복원한다."""

import discord

from util.moderation import transaction

CAMPAIGN_FLAGS=('send_messages','send_messages_in_threads','create_public_threads','create_private_threads')


def encoded(value):
    """삼중 상태 권한을 SQLite 정수 또는 NULL로 표현한다."""
    return None if value is None else int(value)


def decoded(value):
    """보관된 삼중 상태 권한을 원래 값으로 되돌린다."""
    return None if value is None else bool(value)


async def policy_target(guild,ident,kind):
    """권한 스냅샷의 역할 또는 멤버만 조회하며 없는 대상을 만들지 않는다."""
    if kind=='role':
        return guild.get_role(ident)
    member=guild.get_member(ident)
    if member is None:
        try:
            member=await guild.fetch_member(ident)
        except discord.NotFound:
            return None
    return member


async def set_policy(db,channel,target,changes):
    """현재 덮어쓰기의 다른 권한을 유지하며 바뀐 관리 권한만 한 번 적용한다."""
    kind='role' if isinstance(target,discord.Role) else 'member'
    current=channel.overwrites_for(target)
    with transaction(db) as cursor:
        for flag,value in changes.items():
            old=cursor.execute('SELECT * FROM election_channel_policies WHERE channel_id=? AND target_id=? AND target_kind=? AND permission=?',(channel.id,target.id,kind,flag)).fetchone()
            if old is None or not old['active']:
                cursor.execute('''INSERT INTO election_channel_policies(channel_id,target_id,target_kind,permission,baseline,installed,active)
                    VALUES (?,?,?,?,?,?,1) ON CONFLICT(channel_id,target_id,target_kind,permission) DO UPDATE
                    SET baseline=excluded.baseline,installed=excluded.installed,active=1''',
                    (channel.id,target.id,kind,flag,encoded(getattr(current,flag)),encoded(value)))
            else:
                cursor.execute('UPDATE election_channel_policies SET installed=? WHERE channel_id=? AND target_id=? AND target_kind=? AND permission=?',(encoded(value),channel.id,target.id,kind,flag))
    changed=any(getattr(current,flag)!=value for flag,value in changes.items())
    if changed:
        for flag,value in changes.items():
            setattr(current,flag,value)
        await channel.set_permissions(target,overwrite=None if current.is_empty() else current,reason='Nexus 선거 일정 권한 동기화')


async def restore_policies(db,guild,channel_id,keep_active=False):
    """저장한 원래 권한만 복원하고 관리하지 않는 현재 권한은 유지한다."""
    rows=db.execute('SELECT * FROM election_channel_policies WHERE channel_id=? AND active=1',(channel_id,)).fetchall()
    if not rows:
        return
    channel=guild.get_channel(channel_id)
    if channel is None:
        try:
            channel=await guild.fetch_channel(channel_id)
        except discord.NotFound:
            with transaction(db) as cursor:
                cursor.execute('UPDATE election_channel_policies SET active=0 WHERE channel_id=?',(channel_id,))
            return
    grouped={}
    for row in rows:
        grouped.setdefault((row['target_kind'],row['target_id']),[]).append(row)
    for (kind,ident),records in grouped.items():
        target=await policy_target(guild,ident,kind)
        if target is not None:
            current=channel.overwrites_for(target)
            changed=False
            for row in records:
                value=decoded(row['baseline'])
                if getattr(current,row['permission'])!=value:
                    setattr(current,row['permission'],value)
                    changed=True
            if changed:
                await channel.set_permissions(target,overwrite=None if current.is_empty() else current,reason='Nexus 선거 이전 권한 복원')
        if not keep_active:
            with transaction(db) as cursor:
                cursor.execute('UPDATE election_channel_policies SET active=0 WHERE channel_id=? AND target_id=? AND target_kind=?',(channel_id,ident,kind))


async def sync_election_permissions(db,guild,ballot,campaign,citizen,voting,campaigning):
    """현재 일정으로 투표함을 열고 선거운동 종료 시 명시적 전송 허용도 차단한다."""
    if ballot is not None and campaign is not None and ballot.id==campaign.id:
        raise ValueError('투표함과 홍보 채널은 서로 다른 채널이어야 합니다.')
    managed={row[0] for row in db.execute('SELECT DISTINCT channel_id FROM election_channel_policies WHERE active=1')}
    selected={channel.id for channel in (ballot,campaign) if channel is not None}
    for ident in managed-selected:
        await restore_policies(db,guild,ident)
    if voting is None:
        for ident in selected:
            await restore_policies(db,guild,ident)
        return
    if citizen is None or citizen.is_default() or citizen.managed:
        raise ValueError('시민 역할 설정을 확인하세요. 선거 채널 권한을 변경하지 않았습니다.')
    if ballot is not None:
        if voting:
            await set_policy(db,ballot,guild.default_role,{'view_channel':False})
            await set_policy(db,ballot,citizen,{'view_channel':True,'read_message_history':True})
        else:
            await restore_policies(db,guild,ballot.id)
    if campaign is not None:
        me=getattr(guild,'me',None)
        if campaigning:
            # 선거운동 종료 때 보관한 권한으로 직접 복구하여 매 주기 재설정을 피한다.
            desired={}
            for row in db.execute('SELECT * FROM election_channel_policies WHERE channel_id=? AND active=1',(campaign.id,)):
                desired.setdefault((row['target_kind'],row['target_id']),{})[row['permission']]=decoded(row['baseline'])
            for (kind,ident),changes in desired.items():
                target=await policy_target(guild,ident,kind)
                if target is not None:
                    if ident==citizen.id and kind=='role':
                        changes['send_messages']=True
                    if me is not None and ident==me.id and kind=='member':
                        changes.update(send_messages=True,view_channel=True)
                    await set_policy(db,campaign,target,changes)
            await set_policy(db,campaign,citizen,{'send_messages':True})
        else:
            targets={('role',guild.default_role.id):guild.default_role,('role',citizen.id):citizen}
            for target,overwrite in campaign.overwrites.items():
                if target.id in (getattr(me,'id',None),guild.owner_id) or (isinstance(target,discord.Role) and target.permissions.administrator):
                    continue
                if any(getattr(overwrite,flag) is True for flag in CAMPAIGN_FLAGS):
                    targets[('role' if isinstance(target,discord.Role) else 'member',target.id)]=target
            for row in db.execute('SELECT target_kind,target_id FROM election_channel_policies WHERE channel_id=? AND active=1',(campaign.id,)):
                key=(row['target_kind'],row['target_id'])
                if row['target_kind']=='member' and row['target_id'] in (getattr(me,'id',None),guild.owner_id):
                    continue
                if key not in targets:
                    target=await policy_target(guild,row['target_id'],row['target_kind'])
                    if target is not None:
                        targets[key]=target
            for target in targets.values():
                await set_policy(db,campaign,target,{flag:False for flag in CAMPAIGN_FLAGS})
        if me is not None:
            await set_policy(db,campaign,me,{'view_channel':True,'send_messages':True})
