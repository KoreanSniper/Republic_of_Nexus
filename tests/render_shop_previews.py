"""가짜 시민·임시 원장에서 실제 화면 구성만 JSON으로 저장한다."""

import asyncio
import json
import time
from pathlib import Path

import test_shop_operations as fixture
from util.shop_product_views import ProductService
from util.shop_sales_views import SalesService,PurchaseSalesView
from util.shop_inventory_views import InventoryService
from util.shop_operation_views import OperationService
from util.shop_stats_views import StatisticsService
from util.shop_admin_views import AdminService
from util.shop_logging import log_embed
from util.shops import buy_shop
from util.shop_statistics import shop_statistics
from util.chart_process import chart_image

DESTINATION=Path(__file__).resolve().parents[1]/'docs/previews'


def save(name,embed,view=None,private=True):
    """실제 코드가 만든 임베드와 컴포넌트를 개인정보 없는 JSON으로 보관한다."""
    payload=dict(embeds=[embed.to_dict()],components=view.to_components() if view else [],flags=64 if private else 0)
    (DESTINATION/f'shop-final-{name}.json').write_text(json.dumps(payload,ensure_ascii=False,indent=2),encoding='utf-8')


async def capture(base,name,method,*args,user=101,**kwargs):
    """가짜 비공개 응답에서 구성물을 수집하고 Discord 제한을 검사한다."""
    interaction=base.interaction(user)
    await method(interaction,*args,**kwargs)
    value=interaction.response.send_message.call_args.kwargs
    assert value['ephemeral']
    embed,view=value['embed'],value.get('view')
    assert len(embed)<=6000 and len(embed.fields)<=25
    if view:
        assert len(view.children)<=25
        assert all(len(getattr(child,'options',[]))<=25 for child in view.children)
    save(name,embed,view)


async def main():
    """현재 관리·구매·보관함·경제 관리자 화면을 운영 DB 없이 생성한다."""
    base=fixture.OperationTests()
    await base.asyncSetUp()
    try:
        portal,shop=base.portal,base.shop
        await capture(base,'manage',portal.manage,str(shop))
        await capture(base,'search',portal.search,user=102)
        sales=SalesService(portal)
        await capture(base,'visit',sales.visit,shop,user=102)
        embed,quote=sales.quote(102,shop,base.product,2)
        save('purchase',embed,PurchaseSalesView(sales,102,quote))
        await capture(base,'products',ProductService(portal).listing,shop)
        await capture(base,'settings',OperationService(portal).settings,shop)
        buy_shop(base.db,shop,102,base.product,2,10,'preview-purchase',int(time.time()),base.policy)
        await capture(base,'inventory',InventoryService(portal).listing,user=102)
        await capture(base,'statistics',StatisticsService(portal).show,shop)
        admin=AdminService(portal)
        await capture(base,'admin',admin.detail,shop,user=104)
        await capture(base,'catalog',admin.catalog,user=104)
        row=base.db.execute("SELECT * FROM shop_events WHERE event='상점 상품 판매' ORDER BY id DESC LIMIT 1").fetchone()
        save('transaction-log',log_embed(base.db,row),private=False)
        points=shop_statistics(base.db,shop,int(time.time()),7)['points']
        graph=await chart_image('shop',points)
        try:
            (DESTINATION/'shop-final-graph.png').write_bytes(graph.getvalue())
        finally:
            graph.close()
        print('실제 코드에서 화면 JSON 11개 생성·컴포넌트 기본 한도 확인')
    finally:
        await base.asyncTearDown()
        fixture.tearDownModule()


if __name__=='__main__':
    asyncio.run(main())
