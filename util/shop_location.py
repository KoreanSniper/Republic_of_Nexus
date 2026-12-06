"""시민의 실제 등록 위치와 이동 상태를 상점 작업 시 확인한다."""

from util.economy import active_account


def current_location(cursor, actor):
    """이동 중에는 위치를 확정하지 않고 현재 지역만 반환한다."""
    user=active_account(cursor,actor)
    if cursor.execute('SELECT 1 FROM travel WHERE user_id=?',(actor,)).fetchone():
        raise ValueError('이동 중에는 상점 운영·구매·상품 사용을 할 수 없습니다.')
    if not user['department']:
        raise ValueError('현재 위치가 등록되지 않았습니다.')
    return user['department']
