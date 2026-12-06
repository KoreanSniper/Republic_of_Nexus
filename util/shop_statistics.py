"""한국 날짜 기준 상점 매출·실제 비용과 영업 손익을 집계한다."""

import math

from util.economy import midnight


def shop_statistics(db,shop_id,stamp,period=7):
    """최근 7일·30일·전체 기간의 거래와 비용을 분리해 반환한다."""
    if period not in (7,30,'all'):
        raise ValueError('최근 7일·30일·전체 기간 중 선택해주세요.')
    shop=db.execute('SELECT created_at FROM shops WHERE id=?',(shop_id,)).fetchone()
    if shop is None:
        raise ValueError('상점 기록을 찾을 수 없습니다.')
    start=midnight(shop['created_at']) if period=='all' else midnight(stamp)-(period-1)*86400
    end=stamp
    sales=db.execute('''SELECT COALESCE(SUM(total_price),0) gross,COALESCE(SUM(tax),0) tax,
        COALESCE(SUM(quantity),0) quantity FROM purchases WHERE shop_id=? AND purchased_at>=? AND purchased_at<=?''',(shop_id,start,end)).fetchone()
    supplies=db.execute('SELECT COALESCE(SUM(cost),0) FROM shop_stock_movements WHERE shop_id=? AND created_at BETWEEN ? AND ?',(shop_id,start,end)).fetchone()[0]
    other=db.execute('SELECT COALESCE(SUM(amount),0) FROM shop_expenses WHERE shop_id=? AND created_at BETWEEN ? AND ?',(shop_id,start,end)).fetchone()[0]
    products=db.execute('''SELECT p.product_id,COALESCE(g.name,p.product_name,'이전 상품') name,SUM(p.quantity) quantity,
        SUM(p.total_price) revenue FROM purchases p LEFT JOIN products g ON g.id=p.product_id
        WHERE p.shop_id=? AND p.purchased_at BETWEEN ? AND ? GROUP BY p.product_id ORDER BY quantity DESC,p.product_id''',(shop_id,start,end)).fetchall()
    count=max(1,(midnight(stamp)-start)//86400+1)
    interval=max(1,math.ceil(count/366))
    points=[dict(day=start+i*interval*86400,gross=0,net=0,cost=0,profit=0) for i in range(math.ceil(count/interval))]
    for row in db.execute('SELECT purchased_at,total_price,tax FROM purchases WHERE shop_id=? AND purchased_at BETWEEN ? AND ?',(shop_id,start,end)):
        index=(midnight(row['purchased_at'])-start)//(interval*86400)
        points[index]['gross']+=row['total_price']
        points[index]['net']+=row['total_price']-row['tax']
    for table,field in [('shop_stock_movements','cost'),('shop_expenses','amount')]:
        for row in db.execute(f'SELECT created_at,{field} value FROM {table} WHERE shop_id=? AND created_at BETWEEN ? AND ?',(shop_id,start,end)):
            index=(midnight(row['created_at'])-start)//(interval*86400)
            points[index]['cost']+=row['value']
    for point in points:
        point['profit']=point['net']-point['cost']
    return dict(start=start,end=end,gross=sales['gross'],tax=sales['tax'],net=sales['gross']-sales['tax'],
        supply_cost=supplies,other_cost=other,profit=sales['gross']-sales['tax']-supplies-other,quantity=sales['quantity'],
        products=[dict(row) for row in products],points=points,interval_days=interval,period=period)
