"""시민의 지역별 상품과 자발적 식품 소비 기록을 표시한다."""

import math

import discord



def goods_fields(db, embed, user_id, category, page):
    """본인의 보유 상품 또는 소비 내역을 다섯 개씩 표시한다."""
    from cogs.citizens import safe
    table = 'citizen_inventory' if category=='goods' else 'goods_consumption'
    where = 'AND i.quantity>0' if category=='goods' else ''
    count = db.execute(f'SELECT COUNT(*) FROM {table} i WHERE i.user_id=? {where}',(user_id,)).fetchone()[0]
    pages = max(1,math.ceil(count/5))
    page = max(0,min(page,pages-1))
    order = 'i.department,i.product_id' if category=='goods' else 'i.id DESC'
    rows = db.execute(f'''SELECT i.*,g.name,d.name region FROM {table} i JOIN goods_catalog g ON g.id=i.product_id
        JOIN departments d ON d.id=i.department WHERE i.user_id=? {where} ORDER BY {order} LIMIT 5 OFFSET ?''',(user_id,page*5)).fetchall()
    for row in rows:
        stamp = f"\n소비일 <t:{row['created_at']}:f>" if category=='consumption' else ''
        embed.add_field(name=f"{safe(row['name'],80)} · {row['quantity']:,}개",value=f"{safe(row['region'],60)}{stamp}",inline=False)
    if not rows:
        embed.add_field(name='조회 결과',value='기록이 없습니다.',inline=False)
    if category=='goods':
        embed.add_field(name='자발적 식품 소비',value='현재 등록 지역의 감자·빵을 소비할 수 있습니다. 보상·미소비 불이익은 없습니다.',inline=False)
    return page,pages

