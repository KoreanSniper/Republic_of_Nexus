"""처벌 한 건의 취소 권한과 금융 환불을 원자적으로 처리한다."""

from discord import app_commands
from util.db_utils import update_data,insert_data
from util.economy import change_balance,MAX_BALANCE
from util.moderation import transaction,log_result,audit_change
from util.punishment import require_authority

NAMES={'warn':'경고','fine':'벌금','timeout':'감옥','ban':'처형','confiscate':'재산몰수'}


def require_cancel(cursor,interaction,guild_id,action):
    """현재 취소·종류별 권한과 원래 집행자의 직급을 확인한다."""
    level=require_authority(cursor,interaction,guild_id,'revoke')
    kind=action['punishment_type']
    if action['guild_id']!=guild_id or kind not in NAMES or action['user_id'] in (interaction.guild.owner_id,interaction.user.id):
        raise ValueError('이 처벌을 취소할 수 없습니다.')
    if action['is_revoked'] or action['is_false_positive']:raise ValueError('이미 취소되거나 정정된 처벌입니다.')
    fine=cursor.execute('SELECT * FROM financial_fines WHERE action_id=?',(action['id'],)).fetchone() if kind=='fine' else None
    if kind=='fine' and not fine:raise ValueError('벌금 원장을 확인할 수 없습니다.')
    require_authority(cursor,interaction,guild_id,kind,seconds=max(1,action['timeout_seconds'] or 0),amount=fine['assessed'] if fine else 0)
    scheduled=cursor.execute("SELECT 1 FROM scheduled_executions WHERE action_id=? AND status IN ('preparing','scheduled')",(action['id'],)).fetchone() if kind=='ban' else None
    if not scheduled and (action['sanction_status']!='success' or action['status'] in ('pending','interrupted')):
        raise ValueError('결과 확인이 필요한 처벌은 먼저 실제 집행 상태를 확인해주세요.')
    if interaction.user.id!=interaction.guild.owner_id:
        if action['target_level'] is not None and action['target_level']<=level:raise app_commands.CheckFailure('동급·상급 대상의 처벌은 취소할 수 없습니다.')
        if action['source']=='manual' and action['executor_id']!=interaction.user.id and (action['executor_level'] is None or action['executor_level']<=level):
            raise app_commands.CheckFailure('동급·상급 집행자의 처벌은 취소할 수 없습니다.')
    if cursor.execute("SELECT 1 FROM punishment_operations WHERE action_id=? AND status IN ('pending','interrupted')",(action['id'],)).fetchone():
        raise ValueError('이미 변경 중이거나 확인이 필요한 처벌입니다.')


def cancel_financial(db,interaction,guild_id,ident,stamp):
    """선택한 벌금 또는 몰수 한 건만 취소하고 실제 회수한 금액을 한 번 환불한다."""
    with transaction(db) as cursor:
        row=cursor.execute('SELECT * FROM moderation_actions WHERE id=?',(ident,)).fetchone()
        if not row:raise ValueError('해당 처벌이 없습니다.')
        action=dict(row);require_cancel(cursor,interaction,guild_id,action)
        kind=action['punishment_type']
        if kind not in ('fine','confiscate'):raise ValueError('금융 처벌만 처리할 수 있습니다.')
        fine=cursor.execute('SELECT * FROM financial_fines WHERE action_id=?',(ident,)).fetchone() if kind=='fine' else None
        if kind=='fine' and not fine:raise ValueError('벌금 원장을 확인할 수 없습니다.')
        amount=fine['paid']-fine['refunded'] if fine else action['confiscated_amount']
        account=cursor.execute('SELECT balance FROM citizens WHERE user_id=?',(action['user_id'],)).fetchone()
        if not account or account[0]>MAX_BALANCE-amount:raise ValueError('환불 계좌 또는 최대 잔액을 확인해주세요.')
        if amount:
            change_balance(cursor,f'user:{action["user_id"]}',amount,stamp)
            insert_data(cursor,'transactions',dict(sender_id=None,receiver_id=action['user_id'],amount=amount,tax=0,transaction_type='refund',
                description=f'{NAMES[kind]} #{ident} 취소 환불',created_at=stamp,source_account='mint',destination_account=f'user:{action["user_id"]}',
                effective_at=stamp,request_key=f'sanction-cancel:{ident}'))
        fields=dict(is_revoked=1,revoked_by=interaction.user.id,revoked_at=stamp,revoke_reason='/제재 감형 · 선택한 처벌 취소')
        if fine:
            cursor.execute('UPDATE financial_fines SET reduced=assessed,refunded=paid,updated_at=? WHERE action_id=?',(stamp,ident))
            fields.update(fine_amount=0,fine_paid=0,fine_due=0,fine_refunded=fine['paid'])
        update_data(cursor,'moderation_actions',fields,{'id':ident})
        if action['punishment_id']:
            changes={k:v for k,v in fields.items() if k in ('is_revoked','revoked_by','revoked_at','revoke_reason')}
            if fine:changes['fine']=0
            update_data(cursor,'punishments',changes,{'id':action['punishment_id']})
        detail=f'{NAMES[kind]} #{ident} 취소 · 환불 {amount:,} Nex'
        log_result(cursor,'처벌 취소','success',detail,ident,interaction.user.id)
        audit_change(cursor,interaction.user.id,'처벌 취소',detail,action['user_id'])
        return amount


def cancel_sentence(db,interaction,guild_id,ident,stamp):
    """선택한 감옥 형기와 탈옥 중 보류 형기만 해제하고 역할 복구를 예약한다."""
    with transaction(db) as cursor:
        row=cursor.execute('SELECT * FROM moderation_actions WHERE id=?',(ident,)).fetchone()
        if not row:raise ValueError('해당 처벌이 없습니다.')
        action=dict(row);require_cancel(cursor,interaction,guild_id,action)
        if action['punishment_type']!='timeout':raise ValueError('감옥 제재가 아닙니다.')
        cursor.execute('UPDATE prison_sentences SET active=0,ends_at=? WHERE action_id=?',(stamp,ident))
        cursor.execute('UPDATE prison_escape_sentences SET remaining_seconds=0 WHERE action_id=?',(ident,))
        cursor.execute('UPDATE prison_states SET next_run=0 WHERE user_id=?',(action['user_id'],))
        fields=dict(is_revoked=1,revoked_by=interaction.user.id,revoked_at=stamp,revoke_reason='/제재 감형 · 선택한 처벌 취소')
        update_data(cursor,'moderation_actions',fields,{'id':ident})
        if action['punishment_id']:update_data(cursor,'punishments',fields,{'id':action['punishment_id']})
        detail=f'감옥 #{ident} 취소 · 다른 형기 보존'
        log_result(cursor,'처벌 취소','success',detail,ident,interaction.user.id)
        audit_change(cursor,interaction.user.id,'처벌 취소',detail,action['user_id'])
