"""기존 거래와 제재를 연결하는 벌금 원장과 관리자 권한 검사를 제공한다."""

from discord import app_commands

from util.db_utils import add_column, insert_data, select_one, update_data
from util.economy import active_account, move_money, prior_request, save_request, validate_amount
from util.local_news import resolve_department
from util.moderation import audit_change, log_result, transaction
from util.punishment import protect_target, require_authority
from util.public_finance import treasury_retired


def migrate_fines(db):
    """기존 재산·처벌을 보존하며 신규 벌금의 부과·징수·감형·환불 원장을 추가한다."""
    with transaction(db) as cursor:
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS financial_fines ("
            "action_id INTEGER PRIMARY KEY REFERENCES moderation_actions(id),"
            "punishment_id INTEGER NOT NULL UNIQUE REFERENCES punishments(id),"
            "user_id INTEGER NOT NULL REFERENCES citizens(user_id),"
            "assessed INTEGER NOT NULL CHECK(assessed>0),"
            "paid INTEGER NOT NULL CHECK(paid>=0 AND paid<=assessed),"
            "reduced INTEGER NOT NULL DEFAULT 0 CHECK(reduced>=0 AND reduced<=assessed),"
            "refunded INTEGER NOT NULL DEFAULT 0 CHECK(refunded>=0 AND refunded<=paid),"
            "created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL)"
        )
        cursor.execute("CREATE INDEX IF NOT EXISTS financial_fines_user ON financial_fines(user_id,created_at,action_id)")
        for name in ("fine_amount", "fine_paid", "fine_due", "fine_refunded"):
            add_column(cursor, "moderation_actions", name, "INTEGER NOT NULL DEFAULT 0")


def require_fine_change(cursor, interaction, guild_id, fine):
    """취소·벌금 권한과 원래 집행자의 직급을 확인하여 상급 제재의 감형을 막는다."""
    level = require_authority(cursor, interaction, guild_id, "revoke")
    require_authority(cursor, interaction, guild_id, "fine", amount=fine["assessed"])
    if interaction.user.id == interaction.guild.owner_id:
        return
    if fine["target_level"] is not None and fine["target_level"] <= level:
        raise app_commands.CheckFailure("동급·상급 관리자 대상의 벌금을 감형할 수 없습니다.")
    if fine["executor_id"] != interaction.user.id and (fine["executor_level"] is None or fine["executor_level"] <= level):
        raise app_commands.CheckFailure("동급·상급 집행자의 벌금을 감형할 수 없습니다.")
    unresolved = cursor.execute("SELECT 1 FROM punishment_operations WHERE action_id=? AND status IN ('pending','interrupted') LIMIT 1", (fine["action_id"],)).fetchone()
    if unresolved:
        raise ValueError("기존 벌금 변경 결과가 불명확하여 수동 확인이 필요합니다.")


def levy_automatic_fine(db,source_action,amount,bot_id,stamp):
    """기존 자동 감지 한 건에 벌금 원장을 연결하고 잔액 범위 징수·미납을 한 번만 기록한다."""
    validate_amount(amount)
    with transaction(db) as cursor:
        source=select_one(cursor,'moderation_actions',{'id':source_action})
        if not source or source['source'] not in ('automatic','spam') or source['is_false_positive'] or source['is_revoked']:
            raise ValueError('유효한 자동제재 기록에만 벌금을 연결할 수 있습니다.')
        previous=select_one(cursor,'moderation_actions',{'message_id':-source_action})
        if previous:
            if previous['source']!='automatic_fine' or previous['user_id']!=source['user_id']:raise ValueError('자동 벌금 요청이 충돌했습니다.')
            return dict(action_id=previous['id'],amount=previous['fine_amount'],paid=previous['fine_paid'],due=previous['fine_due']),False
        account=active_account(cursor,source['user_id']);paid=min(account['balance'],amount);due=amount-paid
        reason=f"자동제재 #{source_action} · {source['reason']}"
        action_id=insert_data(cursor,'moderation_actions',dict(message_id=-source_action,guild_id=source['guild_id'],
            channel_id=source['channel_id'],user_id=source['user_id'],source='automatic_fine',executor_id=bot_id,
            rule_ids=source['rule_ids'],matched_words=source['matched_words'],punishment_type='fine',reason=reason,
            department_id=source.get('department_id'),created_at=stamp,finished_at=stamp,sanction_status='success',
            status='success',notice_status='pending',fine_amount=amount,fine_paid=paid,fine_due=due))
        punishment_id=insert_data(cursor,'punishments',dict(user_id=source['user_id'],admin_id=bot_id,punishment_type='fine',
            reason=reason,fine=amount,created_at=stamp,is_automatic=1))
        update_data(cursor,'moderation_actions',{'punishment_id':punishment_id},{'id':action_id})
        insert_data(cursor,'financial_fines',dict(action_id=action_id,punishment_id=punishment_id,user_id=source['user_id'],
            assessed=amount,paid=paid,created_at=stamp,updated_at=stamp))
        move_money(cursor,f"user:{source['user_id']}",'treasury',paid,'fine',f'automatic-fine:{source_action}',stamp,reason)
        detail=f'원 제재 #{source_action} / 부과 {amount} / 납부 {paid} / 미납 {due} Nex'
        audit_change(cursor,bot_id,'자동 벌금 부과',detail,source['user_id'])
        log_result(cursor,'집행 완료','success',detail,action_id,bot_id)
        return dict(action_id=action_id,amount=amount,paid=paid,due=due),True


def unpaid_fines(cursor, user_id, guild_id):
    """지정 서버 본인의 유효한 미납 벌금을 오래된 순서로 반환한다."""
    from util.legal_policy import enabled
    legal_filter = " AND NOT EXISTS (SELECT 1 FROM legal_assessments l WHERE l.action_id=a.id AND l.appealed_at IS NOT NULL AND COALESCE(l.review_outcome,'')!='uphold')" if enabled(cursor) else ''
    return cursor.execute("""SELECT f.* FROM financial_fines f JOIN moderation_actions a ON a.id=f.action_id
        WHERE f.user_id=? AND a.guild_id=? AND a.is_revoked=0 AND a.is_false_positive=0
        AND a.sanction_status='success' AND f.assessed-f.reduced-f.paid+f.refunded>0
        """ + legal_filter + " ORDER BY f.created_at,f.action_id", (user_id,guild_id)).fetchall()


def pay_unpaid_fines(db, request_id, user_id, guild_id, stamp):
    """본인의 미납을 잔액 한도에서 납부하고 원장·국고·거래·영수증을 원자적으로 기록한다."""
    key = f"fine-payment:{request_id}"
    parameters = {"guild_id":guild_id}
    with transaction(db) as cursor:
        previous = prior_request(cursor,key,"fine_payment",user_id,parameters)
        if previous is not None:
            return previous,False
        account = active_account(cursor,user_id)
        budget = account["balance"]
        paid_total = 0
        actions = []
        for fine in unpaid_fines(cursor,user_id,guild_id):
            if budget <= 0:
                break
            unresolved = cursor.execute("SELECT 1 FROM punishment_operations WHERE action_id=? AND status IN ('pending','interrupted') LIMIT 1", (fine["action_id"],)).fetchone()
            if unresolved:
                raise ValueError("확인이 필요한 벌금 변경 기록이 있어 납부하지 않았습니다. 관리자에게 문의해주세요.")
            due = fine["assessed"]-fine["reduced"]-fine["paid"]+fine["refunded"]
            amount = min(due,budget)
            move_money(cursor,f"user:{user_id}","treasury",amount,"fine",f"{key}:{fine['action_id']}",stamp,
                       f"벌금 #{fine['action_id']} 미납액 자진 납부")
            update_data(cursor,"financial_fines",{"paid":fine["paid"]+amount,"updated_at":stamp},{"action_id":fine["action_id"]})
            update_data(cursor,"moderation_actions",{"fine_paid":fine["paid"]+amount-fine["refunded"],
                "fine_due":due-amount},{"id":fine["action_id"]})
            detail=f"벌금 #{fine['action_id']} / 자진 납부 {amount} / 남은 미납 {due-amount} Nex"
            log_result(cursor,"벌금 납부","success",detail,fine["action_id"],user_id)
            audit_change(cursor,user_id,"벌금 자진 납부",detail,user_id)
            paid_total += amount
            budget -= amount
            actions.append(fine["action_id"])
        remaining = sum(row["assessed"]-row["reduced"]-row["paid"]+row["refunded"]
                        for row in unpaid_fines(cursor,user_id,guild_id))
        result = {"paid":paid_total,"due":remaining,"balance":budget,"action_ids":actions}
        save_request(cursor,key,"fine_payment",user_id,parameters,result,stamp)
    return result,True


def levy_fine(db, interaction, target, amount, reason, stamp, guild_id):
    """가능한 금액 징수·국고 입금·미납·제재·감사·요청 영수증을 한 트랜잭션에 기록한다."""
    validate_amount(amount)
    request_key = f"fine:{interaction.id}"
    parameters = {"target": target.id, "amount": amount, "reason": reason}
    with transaction(db) as cursor:
        previous = prior_request(cursor, request_key, "fine", interaction.user.id, parameters)
        if previous is not None:
            return previous, False
        level = require_authority(cursor, interaction, guild_id, "fine", amount=amount)
        from util.legal_policy import require_legal_basis, bind_action
        require_legal_basis(cursor, interaction, target.id, 'fine', amount, reason, stamp)
        target_level = protect_target(cursor, interaction.user, target, "fine")
        account = active_account(cursor, target.id)
        paid = min(account["balance"], amount)
        due = amount - paid
        action_id = insert_data(cursor, "moderation_actions", {
            "message_id": interaction.id, "guild_id": guild_id, "channel_id": interaction.channel_id,
            "user_id": target.id, "rule_ids": "[]", "punishment_type": "fine", "reason": reason,
            "source": "manual", "executor_id": interaction.user.id, "executor_level": level, "target_level": target_level,
            "department_id": resolve_department(cursor, target.id, [role.id for role in target.roles]),
            "created_at": stamp, "finished_at": stamp, "sanction_status": "success", "status": "success",
            "notice_status": "pending", "fine_amount": amount, "fine_paid": paid, "fine_due": due,
        })
        punishment_id = insert_data(cursor, "punishments", {
            "user_id": target.id, "admin_id": interaction.user.id, "punishment_type": "fine", "reason": reason,
            "fine": amount, "created_at": stamp, "is_automatic": 0,
        })
        update_data(cursor, "moderation_actions", {"punishment_id": punishment_id}, {"id": action_id})
        bind_action(cursor, reason, action_id)
        insert_data(cursor, "financial_fines", {"action_id": action_id, "punishment_id": punishment_id, "user_id": target.id,
                    "assessed": amount, "paid": paid, "created_at": stamp, "updated_at": stamp})
        move_money(cursor, f"user:{target.id}", "treasury", paid, "fine", request_key, stamp, f"벌금 #{action_id} 징수 · {reason}")
        detail = f"벌금 #{action_id} / 부과 {amount} / 징수 {paid} / 미납 {due} Nex"
        audit_change(cursor, interaction.user.id, "벌금 부과", detail, target.id)
        log_result(cursor, "집행 완료", "success", detail, action_id, interaction.user.id)
        result = {"action_id": action_id, "amount": amount, "paid": paid, "due": due}
        save_request(cursor, request_key, "fine", interaction.user.id, parameters, result, stamp)
        return result, True


def reduce_fines(db, interaction, target, amount, stamp, guild_id):
    """오래된 벌금의 미납부터 감형하고 초과 납부금만 원본 거래를 보존하여 국고에서 환불한다."""
    if amount is not None:
        validate_amount(amount)
    key = f"fine-reduction:{interaction.id}"
    parameters = {"target": target.id, "amount": amount}
    with transaction(db) as cursor:
        previous = prior_request(cursor, key, "fine_reduction", interaction.user.id, parameters)
        if previous is not None:
            return previous, False
        require_authority(cursor, interaction, guild_id, "revoke")
        protect_target(cursor, interaction.user, target, "fine")
        rows = cursor.execute(
            "SELECT f.*,a.executor_id,a.executor_level,a.target_level FROM financial_fines f "
            "JOIN moderation_actions a ON a.id=f.action_id WHERE f.user_id=? AND f.assessed>f.reduced "
            "AND a.is_revoked=0 AND a.is_false_positive=0 AND a.sanction_status='success' ORDER BY f.created_at,f.action_id",
            (target.id,),
        ).fetchall()
        budget = amount
        changes = []
        for row in rows:
            if budget is not None and budget <= 0:
                break
            fine = dict(row)
            require_fine_change(cursor, interaction, guild_id, fine)
            remaining = fine["assessed"] - fine["reduced"]
            reduction = remaining if budget is None else min(remaining, budget)
            net_paid = fine["paid"] - fine["refunded"]
            unpaid = max(0, remaining - net_paid)
            refund = max(0, reduction - unpaid)
            changes.append((fine, reduction, refund))
            if budget is not None:
                budget -= reduction
        if not changes:
            raise ValueError("감형할 수 있는 벌금 기록이 없습니다.")
        refund_total = sum(item[2] for item in changes)
        if not treasury_retired(cursor) and cursor.execute("SELECT balance FROM treasury WHERE id=1").fetchone()[0] < refund_total:
            raise ValueError("국고 잔액이 환불액보다 부족합니다. 이번 감형 전체를 취소했습니다.")
        for fine, reduction, refund in changes:
            new_reduced = fine["reduced"] + reduction
            new_refunded = fine["refunded"] + refund
            current = fine["assessed"] - new_reduced
            paid = fine["paid"] - new_refunded
            due = max(0, current - paid)
            move_money(cursor, "treasury", f"user:{target.id}", refund, "refund", f"{key}:{fine['action_id']}", stamp,
                       f"벌금 #{fine['action_id']} 감형 환불")
            update_data(cursor, "financial_fines", {"reduced": new_reduced, "refunded": new_refunded, "updated_at": stamp}, {"action_id": fine["action_id"]})
            fields = {"fine_amount": current, "fine_paid": paid, "fine_due": due, "fine_refunded": new_refunded}
            punishment_fields = {"fine": current}
            if current == 0:
                revoke = {"is_revoked": 1, "revoked_by": interaction.user.id, "revoked_at": stamp, "revoke_reason": "/제재 감형 벌금 전체 해제"}
                fields.update(revoke)
                punishment_fields.update(revoke)
            update_data(cursor, "moderation_actions", fields, {"id": fine["action_id"]})
            update_data(cursor, "punishments", punishment_fields, {"id": fine["punishment_id"]})
            detail = f"벌금 #{fine['action_id']} / 감형 {reduction} / 환불 {refund} / 남은 벌금 {current} / 미납 {due} Nex"
            audit_change(cursor, interaction.user.id, "벌금 감형", detail, target.id)
            log_result(cursor, "처벌 취소" if current == 0 else "처벌 감형", "success", detail, fine["action_id"], interaction.user.id)
        result = {"count": len(changes), "reduced": sum(item[1] for item in changes), "refunded": refund_total,
                  "action_ids": [item[0]["action_id"] for item in changes]}
        save_request(cursor, key, "fine_reduction", interaction.user.id, parameters, result, stamp)
        return result, True
