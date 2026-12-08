"""선거법 외부 집행을 원장 상태와 절대 만료 시각으로 복구한다."""

from datetime import datetime,timezone
import json
import re
import time

import discord

from util.embed import create_embed
from util.election_law import record_penalty,invalidate_election
from util.election_results import vacate_member
from util.moderation import transaction,log_result,audit_change


async def save_effect_payload(cog,ident,payload):
    """외부 호출 전후 복구에 필요한 역할·메시지 스냅샷을 보존한다."""
    async with cog.lock:
        with transaction(cog.db) as cursor:
            cursor.execute('UPDATE election_law_effects SET payload=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),ident))


async def remove_roles(cog,row,payload):
    """입증된 관련 역할만 제거하고 취소 시 복구할 원래 소유 목록을 저장한다."""
    if not payload.get('roles') and not payload.get('applied_roles'):
        return
    guild=cog.bot.target_guild
    try:
        member=guild.get_member(payload['user']) or await guild.fetch_member(payload['user'])
    except discord.NotFound:
        return
    if member.id==guild.owner_id or member.bot:
        raise ValueError('국왕·봇의 역할은 이 절차로 변경하지 않습니다.')
    if 'applied_roles' not in payload:
        requested={int(value) for value in payload.get('roles',[])}
        payload['applied_roles']=[role.id for role in member.roles if role.id in requested]
        payload['role_permissions']={str(role.id):role.permissions.value for role in member.roles if role.id in requested}
        await save_effect_payload(cog,row['id'],payload)
    for ident in payload['applied_roles']:
        role=guild.get_role(ident)
        if role is None or role not in member.roles:
            continue
        if role.is_default() or role.managed or role>=guild.me.top_role or not guild.me.guild_permissions.manage_roles:
            raise ValueError('관련 역할 회수 권한·순서를 확인하세요.')
        await member.remove_roles(role,reason=payload['reason'][:500],atomic=True)


def change_party_activity(cog,row,payload,restore=False):
    """입증된 정당 요청의 효과만 원본·회원 스냅샷과 함께 무효 또는 복구한다."""
    with transaction(cog.db) as cursor:
        if restore:
            original=cursor.execute("SELECT * FROM election_law_effects WHERE report_id=? AND kind='void_party_activity' AND status='done'",(row['report_id'],)).fetchone()
            if not original:
                return
            previous=json.loads(original['payload'])
            snapshot=previous.get('snapshot')
            if not snapshot:
                return
            request_id=previous['reference']['request_id']
            party=snapshot.get('party')
            if party:
                current=cursor.execute('SELECT * FROM parties WHERE id=?',(party['id'],)).fetchone()
                if party['is_active'] and current and not current['is_active']:
                    maximum=cog.config()['parties']['maximum']
                    if cursor.execute('SELECT COUNT(*) FROM parties WHERE is_active=1').fetchone()[0]>=maximum:
                        raise ValueError('정당 복구 시 최대 정당 수를 넘습니다. 소유자 조정이 필요합니다.')
                request=cursor.execute('SELECT * FROM party_requests WHERE id=?',(request_id,)).fetchone()
                members=snapshot['members']
                if request and request['kind']=='invite':
                    members=[m for m in members if m['user_id']==request['target_id']]
                for member in members:
                    other=cursor.execute('SELECT party_id FROM party_members WHERE user_id=?',(member['user_id'],)).fetchone()
                    if other and other[0]!=member['party_id']:
                        raise ValueError('원래 당원이 다른 정당에 가입하여 자동 복구를 보류했습니다.')
                if request and request['kind']!='invite':
                    cursor.execute('UPDATE parties SET is_active=? WHERE id=?',(party['is_active'],party['id']))
                if not party['is_active'] and request and request['kind']!='invite':
                    cursor.execute('DELETE FROM party_members WHERE party_id=?',(party['id'],))
                for member in members:
                    cursor.execute('INSERT OR IGNORE INTO party_members(user_id,party_id,position,joined_at) VALUES (?,?,?,?)',
                        (member['user_id'],member['party_id'],member['position'],member['joined_at']))
            cursor.execute('UPDATE party_requests SET status=? WHERE id=?',(snapshot['request_status'],request_id))
            return
        reference=payload['reference']
        request=cursor.execute('SELECT * FROM party_requests WHERE id=?',(reference['request_id'],)).fetchone()
        if not request:
            raise ValueError('무효로 할 정당 요청이 없습니다.')
        if request['status']=='void':
            return
        result=json.loads(request['result'])
        party_id=request['party_id'] or result.get('party_id')
        party=cursor.execute('SELECT * FROM parties WHERE id=?',(party_id,)).fetchone() if party_id else None
        members=[dict(r) for r in cursor.execute('SELECT * FROM party_members WHERE party_id=?',(party_id,))] if party else []
        payload['snapshot']=dict(request_status=request['status'],party=dict(party) if party else None,members=members)
        if request['status']=='accepted' and party:
            if request['kind']=='found':
                cursor.execute('UPDATE parties SET is_active=0 WHERE id=?',(party_id,))
                cursor.execute('DELETE FROM party_members WHERE party_id=?',(party_id,))
                cursor.execute("UPDATE party_requests SET status='cancelled' WHERE party_id=? AND status='pending'",(party_id,))
            elif request['kind']=='dissolve':
                original=result.get('members_before') or reference.get('members_before')
                if not original:
                    raise ValueError('기존 해산의 회원 스냅샷이 없습니다. 입증된 원래 회원/직책/가입일 자료를 지정하세요.')
                if any(not isinstance(m,dict) or type(m.get('user_id')) is not int or type(m.get('joined_at')) is not int
                    or not 0<m['joined_at']<=(request['due_at'] or 2**63-1) or not isinstance(m.get('position'),str)
                    or not cursor.execute('SELECT 1 FROM citizens WHERE user_id=?',(m['user_id'],)).fetchone() for m in original):
                    raise ValueError('입증된 원래 회원의 실제 ID·직책·가입 시각을 확인하세요.')
                if len({m['user_id'] for m in original})!=len(original):
                    raise ValueError('복구 회원 자료에 중복 시민이 있습니다.')
                if cursor.execute('SELECT COUNT(*) FROM parties WHERE is_active=1').fetchone()[0]>=cog.config()['parties']['maximum']:
                    raise ValueError('정당 수 제한으로 해산 무효 복구를 보류했습니다.')
                for member in original:
                    other=cursor.execute('SELECT 1 FROM party_members WHERE user_id=?',(member['user_id'],)).fetchone()
                    if other:
                        raise ValueError('당시 회원이 현재 다른 정당에 가입하여 해산 복구를 보류했습니다.')
                cursor.execute('UPDATE parties SET is_active=1 WHERE id=?',(party_id,))
                for member in original:
                    cursor.execute('INSERT INTO party_members(user_id,party_id,position,joined_at) VALUES (?,?,?,?)',
                        (member['user_id'],party_id,member['position'],member['joined_at']))
            elif request['kind']=='invite':
                cursor.execute('DELETE FROM party_members WHERE user_id=? AND party_id=? AND joined_at>=?',(request['target_id'],party_id,request['created_at']))
        cursor.execute("UPDATE party_requests SET status='void' WHERE id=?",(request['id'],))
        cursor.execute('UPDATE election_law_effects SET payload=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),row['id']))
        audit_change(cursor,0,'부정 정당 활동 무효',f'선거법 사건 #{row["report_id"]} / 정당 요청 #{request["id"]} / 원장·재산 보존')


async def law_notice(cog,row,payload,report):
    """우편을 먼저 보존하고 DM은 응답 유실 확인 뒤 중복 없이 전송한다."""
    kind='law_appeal' if row['kind']=='appeal_notice' else 'law_notice'
    stamp=int(time.time())
    text=(('원처분 취소' if payload['accepted'] else '원처분 유지')+'\n'+payload['reason']) if kind=='law_appeal' else (
        payload['law']+'\n'+('위반 확인' if payload['confirmed'] else '위반 미확인')+'\n'+payload['facts'])
    if payload.get('result',{}).get('plan'):
        text+='\n\n'+cog.plan_text(payload['result']['plan'])
    text+='\n\n이의제기: 서버에서 `/선거 정보` → 내 사건·처분·이의 → 대상 본인 이의제기'
    embed=create_embed(f'⚖️ 선거법 사건 #{row["report_id"]} 통지',discord.utils.escape_mentions(text)[:3900],discord.Color(0xE67E22))
    marker=f'Nexus | 선거법 통지 #{row["id"]}'
    embed.set_footer(text=marker)
    async with cog.lock:
        with transaction(cog.db) as cursor:
            cursor.execute('INSERT OR IGNORE INTO mailbox_messages(recipient_id,kind,payload,created_at,law_report_id) VALUES (?,?,?,?,?)',
                (payload['user'],kind,json.dumps(dict(report_id=row['report_id'],text=text),ensure_ascii=False),stamp,row['report_id']))
    try:
        target=cog.bot.get_user(payload['user']) or await cog.bot.fetch_user(payload['user'])
        channel=target.dm_channel or await target.create_dm()
        if row['status']=='uncertain':
            async for message in channel.history(limit=None,after=datetime.fromtimestamp(row['attempt_at']-30,timezone.utc),
                before=datetime.fromtimestamp(row['attempt_at']+120,timezone.utc),oldest_first=True):
                if message.author.id==cog.bot.user.id and any(e.footer.text==marker for e in message.embeds):
                    await record_notice_status(cog,row,True)
                    return True
            if stamp<row['attempt_at']+120:
                raise ValueError('이전 통지 응답 확인 중입니다.')
        fines=cog.bot.get_cog('Fines')
        unpaid=fines.unpaid_total(payload['user']) if fines else 0
        view=fines.payment_view(payload['user']) if unpaid>0 else None
        if unpaid>0:
            embed.add_field(name='현재 전체 미납 벌금',value=f'{unpaid:,} Nex · 아래 버튼으로 가능한 잔액만큼 납부할 수 있습니다.',inline=False)
        async with cog.lock:
            with transaction(cog.db) as cursor:
                cursor.execute("UPDATE election_law_effects SET status='uncertain',attempt_at=? WHERE id=?",(stamp,row['id']))
        message=await target.send(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
        async with cog.lock:
            with transaction(cog.db) as cursor:
                cursor.execute('UPDATE election_law_effects SET message_id=? WHERE id=?',(message.id,row['id']))
        await record_notice_status(cog,row,True)
        return True
    except discord.Forbidden:
        async with cog.lock:
            with transaction(cog.db) as cursor:
                cursor.execute('UPDATE election_law_effects SET error=? WHERE id=?',('DM 거부 · 우편 통지는 보존됨',row['id']))
        await record_notice_status(cog,row,False)
        return True


async def record_notice_status(cog,row,success):
    """기존 제재 원장의 실제 DM 결과를 한 번 기록하고 금융을 재실행하지 않는다."""
    if row['kind']!='notice':
        return
    async with cog.lock:
        with transaction(cog.db) as cursor:
            actions=cursor.execute('SELECT a.* FROM election_law_actions x JOIN moderation_actions a ON a.id=x.action_id WHERE x.report_id=? AND a.notice_status=\'pending\'',(row['report_id'],)).fetchall()
            for action in actions:
                status='success' if success else 'failed'
                cursor.execute('UPDATE moderation_actions SET notice_status=? WHERE id=?',(status,action['id']))
                log_result(cursor,'벌금 안내' if action['punishment_type']=='fine' else '관리자 검토 확인',status,
                    f'선거법 사건 #{row["report_id"]} 통지 · 우편 보존',action['id'],action['executor_id'])


async def apply_law_effect(cog,row):
    """한 확정 집행의 현재 상태를 확인하고 이미 수행한 부분을 반복하지 않는다."""
    payload=json.loads(row['payload'])
    kind=row['kind']
    report=cog.db.execute('SELECT * FROM reports WHERE id=?',(row['report_id'],)).fetchone()
    stamp=int(time.time())
    guild=cog.bot.target_guild
    if kind in ('notice','appeal_notice'):
        return await law_notice(cog,row,payload,report)
    if kind=='vacate_ticket':
        async with cog.lock:
            for user in payload['users']:
                vacate_member(cog.db,user,stamp,payload['reason'])
    elif kind=='void_election':
        async with cog.lock:
            invalidate_election(cog.db,payload['election'],report['verdict_actor'],payload['reason'],stamp)
    elif kind in ('void_party_activity','restore_party_activity'):
        async with cog.lock:
            change_party_activity(cog,row,payload,kind=='restore_party_activity')
    elif kind=='timeout':
        async with cog.lock:
            with transaction(cog.db) as cursor:
                action=record_penalty(cursor,report,report['verdict_actor'],guild.id,report['channel_id'],'timeout',payload['reason'],
                    report['verdict_at'],seconds=payload['until']-report['verdict_at'],purpose='timeout')
        if payload['until']<=stamp:
            async with cog.lock:
                with transaction(cog.db) as cursor:
                    cursor.execute("UPDATE moderation_actions SET status='expired',sanction_status='expired',finished_at=? WHERE id=?",(stamp,action))
            return True
        member=guild.get_member(payload['user']) or await guild.fetch_member(payload['user'])
        if member.id==guild.owner_id or member.bot or member.guild_permissions.administrator or not guild.me.guild_permissions.moderate_members or member.top_role>=guild.me.top_role:
            raise ValueError('선거법 타임아웃 대상 보호·관리 권한·역할 순서를 확인하세요.')
        until=datetime.fromtimestamp(payload['until'],timezone.utc)
        current=member.timed_out_until
        if current is None or current<until:
            await member.timeout(until,reason=payload['reason'][:500])
        async with cog.lock:
            with transaction(cog.db) as cursor:
                cursor.execute("UPDATE moderation_actions SET status='success',sanction_status='success',timeout_applied_until=?,finished_at=? WHERE id=?",(payload['until'],stamp,action))
                cursor.execute('INSERT OR IGNORE INTO punishment_timeout_history VALUES (?,?,?)',(action,payload['until'],stamp))
                log_result(cursor,'집행 완료','success',f'선거법 전용 타임아웃 / 사건 #{report["id"]}',action,report['verdict_actor'])
    elif kind=='delete_messages':
        links=payload.get('links',[])
        targets=[]
        for link in links:
            match=re.fullmatch(r'https://(?:www\.)?(?:discord\.com|discordapp\.com)/channels/(\d+)/(\d+)/(\d+)',link)
            if match and int(match[1])==guild.id:
                targets.append((int(match[2]),int(match[3])))
        if not targets:
            raise ValueError('삭제 대상의 실제 서버 메시지 HTTPS 링크가 필요합니다. 증거 이미지 주소만으로 삭제하지 않습니다.')
        done=set(payload.get('deleted',[]))
        for channel_id,message_id in targets[:100]:
            if str(message_id) in done:
                continue
            channel=guild.get_channel_or_thread(channel_id) or await guild.fetch_channel(channel_id)
            try:
                await channel.get_partial_message(message_id).delete()
            except discord.NotFound:
                pass
            done.add(str(message_id))
            payload['deleted']=sorted(done)
            await save_effect_payload(cog,row['id'],payload)
    elif kind=='revoke_authority':
        await remove_roles(cog,row,payload)
    elif kind=='recover_goods_roles':
        await remove_roles(cog,row,payload)
        pending=False
        async with cog.lock:
            with transaction(cog.db) as cursor:
                for item in cursor.execute('SELECT * FROM election_law_goods WHERE report_id=?',(report['id'],)).fetchall():
                    missing=item['assessed']-item['collected']
                    stock=cursor.execute('SELECT quantity FROM citizen_inventory WHERE user_id=? AND product_id=? AND department=?',(payload['user'],item['product_id'],item['department'])).fetchone()
                    take=min(missing,stock[0] if stock else 0)
                    if take:
                        cursor.execute('UPDATE citizen_inventory SET quantity=quantity-? WHERE user_id=? AND product_id=? AND department=?',(take,payload['user'],item['product_id'],item['department']))
                        cursor.execute('UPDATE election_law_goods SET collected=collected+? WHERE report_id=? AND product_id=? AND department=?',(take,report['id'],item['product_id'],item['department']))
                    pending=pending or missing>take
        if pending:
            raise ValueError('입증된 상품 환수 중 일부 수량이 없어 미환수 원장을 보존했습니다.')
    elif kind=='restore_roles_timeout':
        member=guild.get_member(payload['user']) or await guild.fetch_member(payload['user'])
        if member.id==guild.owner_id or member.bot:
            raise ValueError('보호 대상의 역할을 자동 복원하지 않습니다.')
        effects=cog.db.execute("SELECT payload FROM election_law_effects WHERE report_id=? AND kind IN ('revoke_authority','recover_goods_roles')",(report['id'],)).fetchall()
        other=cog.db.execute("SELECT e.payload FROM election_law_effects e JOIN reports r ON r.id=e.report_id WHERE e.report_id!=? AND r.status='confirmed' AND r.overturned_at IS NULL AND e.kind IN ('revoke_authority','recover_goods_roles')",(report['id'],)).fetchall()
        still_blocked=set()
        for entry in other:
            data=json.loads(entry[0])
            if data.get('user')==payload['user']:
                still_blocked.update(data.get('roles',[]))
        for entry in effects:
            data=json.loads(entry[0])
            for ident in data.get('applied_roles',[]):
                if ident in still_blocked:
                    continue
                role=guild.get_role(ident)
                if role and role not in member.roles:
                    if role.permissions.value!=data.get('role_permissions',{}).get(str(ident)):
                        raise ValueError('회수 당시와 역할 권한이 달라 자동 복원을 보류했습니다.')
                    if role.is_default() or role.managed or role>=guild.me.top_role or not guild.me.guild_permissions.manage_roles:
                        raise ValueError('재심 역할 복원 권한·순서를 확인하세요.')
                    await member.add_roles(role,reason='선거법 재심 원처분 취소',atomic=True)
        from util.moderation import remaining_timeout
        actions=cog.db.execute("SELECT a.* FROM election_law_actions x JOIN moderation_actions a ON a.id=x.action_id WHERE x.report_id=? AND a.punishment_type='timeout'",(report['id'],)).fetchall()
        for action in actions:
            current=member.timed_out_until
            if current and int(current.timestamp())==action['timeout_applied_until']:
                until=remaining_timeout(cog.db.cursor(),dict(action),stamp)
                await member.timeout(datetime.fromtimestamp(until,timezone.utc) if until else None,reason='선거법 재심 타임아웃 취소')
    elif kind=='restore_candidate':
        async with cog.lock:
            from util.election_law_recovery import restore_law_candidate
            restore_law_candidate(cog.db,report,stamp)
    else:
        raise ValueError('지원하지 않는 선거법 집행 종류입니다.')
    return True


async def flush_law_effects(cog):
    """승인된 의무를 순서대로 재시도하며 금융 확정을 반복하지 않는다."""
    async with cog.effect_lock:
        stamp=int(time.time())
        rows=cog.db.execute("SELECT * FROM election_law_effects WHERE status IN ('pending','uncertain') AND next_run<=? ORDER BY id LIMIT 10",(stamp,)).fetchall()
        for row in rows:
            try:
                await apply_law_effect(cog,row)
                async with cog.lock:
                    with transaction(cog.db) as cursor:
                        cursor.execute("UPDATE election_law_effects SET status='done',finished_at=? WHERE id=? AND status!='cancelled'",(int(time.time()),row['id']))
            except Exception as error:
                detail=str(error)[:300] if isinstance(error,ValueError) else type(error).__name__
                async with cog.lock:
                    with transaction(cog.db) as cursor:
                        cursor.execute("UPDATE election_law_effects SET next_run=?,attempts=attempts+1,error=? WHERE id=? AND status!='cancelled'",(stamp+120,detail,row['id']))
