"""개인 계좌의 Nex 전액 몰수와 처벌 기록을 단일 거래로 확정한다."""

from util.db_utils import add_column,insert_data,update_data
from util.economy import active_account,change_balance,prior_request,save_request
from util.local_news import resolve_department
from util.moderation import audit_change,log_result,transaction
from util.punishment import require_authority,protect_target


def migrate_confiscation(db):
    """기존 처벌 기록을 보존하며 몰수액 표시용 열만 추가한다."""
    with transaction(db) as cursor:
        add_column(cursor,'moderation_actions','confiscated_amount','INTEGER NOT NULL DEFAULT 0')


def confiscation_quote(cursor,interaction,target,guild_id):
    """현재 권한·보호 대상·활성 계좌를 확인하고 확인 화면의 몰수액을 반환한다."""
    level=require_authority(cursor,interaction,guild_id,'confiscate')
    target_level=protect_target(cursor,interaction.user,target,'confiscate')
    amount=active_account(cursor,target.id)['balance']
    if amount<=0:raise ValueError('대상 계좌에 몰수할 Nex가 없습니다.')
    return amount,level,target_level


def confiscate(db,interaction,target,reason,expected_amount,request_id,stamp,guild_id):
    """확인한 잔액만 회수하고 거래·처벌·로그·중복 방지 영수증을 함께 저장한다."""
    key=f'confiscation:{request_id}'
    parameters=dict(target=target.id,reason=reason,amount=expected_amount)
    with transaction(db) as cursor:
        previous=prior_request(cursor,key,'confiscation',interaction.user.id,parameters)
        if previous is not None:return previous,False
        amount,level,target_level=confiscation_quote(cursor,interaction,target,guild_id)
        from util.legal_policy import require_legal_basis, bind_action
        require_legal_basis(cursor,interaction,target.id,'confiscate',0,reason,stamp)
        if amount!=expected_amount:raise ValueError('확인 이후 대상 잔액이 변경되었습니다. 재산몰수 명령을 다시 실행해주세요.')
        action=insert_data(cursor,'moderation_actions',dict(message_id=request_id,guild_id=guild_id,channel_id=interaction.channel_id,
            user_id=target.id,rule_ids='[]',punishment_type='confiscate',reason=reason,source='manual',executor_id=interaction.user.id,
            executor_level=level,target_level=target_level,department_id=resolve_department(cursor,target.id,[r.id for r in target.roles]),
            created_at=stamp,finished_at=stamp,sanction_status='success',status='success',notice_status='pending',confiscated_amount=amount))
        punishment=insert_data(cursor,'punishments',dict(user_id=target.id,admin_id=interaction.user.id,punishment_type='confiscate',
            reason=reason,confiscated_amount=amount,created_at=stamp,is_automatic=0))
        update_data(cursor,'moderation_actions',{'punishment_id':punishment},{'id':action})
        bind_action(cursor,reason,action)
        change_balance(cursor,f'user:{target.id}',-amount,stamp)
        insert_data(cursor,'transactions',dict(sender_id=target.id,receiver_id=None,amount=amount,tax=0,transaction_type='confiscation',
            description=f'재산몰수 #{action} · {reason}'[:300],created_at=stamp,source_account=f'user:{target.id}',
            destination_account='sink',effective_at=stamp,request_key=key))
        detail=f'재산몰수 #{action} / 계좌 Nex {amount:,} 전액 회수'
        audit_change(cursor,interaction.user.id,'재산몰수',detail,target.id)
        log_result(cursor,'집행 완료','success',detail,action,interaction.user.id)
        result=dict(action_id=action,amount=amount,balance=0)
        save_request(cursor,key,'confiscation',interaction.user.id,parameters,result,stamp)
        return result,True
