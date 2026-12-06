"""실제 설정과 국영 상점 빌더에서 토큰 없는 UI 검증용 JSON을 만든다."""

import asyncio
import json
import time
import copy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch

import test_basics as fixture
from cogs.state_shops import StateShops
from util.state_shop_purchase import RoleProductList,RolePurchaseView
from util.state_shop_orders import product_snapshot


def save(name,embed,view=None,private=False):
    """실제 코드가 생성한 메시지 구성만 로컬 미리보기 파일로 저장한다."""
    path=fixture.PROJECT/'docs/previews'/f'state-shop-{name}.json'
    payload=dict(embeds=[embed.to_dict()],components=view.to_components() if view else [],flags=64 if private else 0)
    path.write_text(json.dumps(payload,ensure_ascii=False,indent=2),encoding='utf-8')


async def main():
    """공용 패널과 고정/한정 상품 목록을 운영 DB 없이 생성한다."""
    bot=SimpleNamespace(public_config={},target_guild=SimpleNamespace(id=99),add_view=Mock(),get_cog=lambda name:SimpleNamespace(lock=asyncio.Lock()))
    cog=StateShops(bot)
    with patch('cogs.state_shops.db',fixture.template_db):
        await cog.cog_load()
        try:
            stamp=int(time.time())
            save('panel',cog.panel_embed(1,stamp),cog.views[1])
            config=cog.load_catalog()
            service=cog.purchases()
            save('fixed',cog.list_embed(1,'fixed',stamp),RoleProductList(service,101,1,'fixed',config,stamp),private=True)
            save('limited',cog.list_embed(1,'limited',stamp),RoleProductList(service,101,1,'limited',config,stamp),private=True)
            demo=copy.deepcopy(config)
            demo['fixed_products'][0].update(name='미리보기 역할 상품',role_id='9000',price=100)
            snapshot=product_snapshot(demo,1,'fixed','fixed-01',stamp)
            row=dict(id='0'*32,user_id=101,role_id=9000,price=100,snapshot=json.dumps(snapshot),status='quoted')
            save('purchase-demo',service.quote_embed(row,1000),RolePurchaseView(service,row['id'],101),private=True)
            row['status']='delivered'
            save('receipt-demo',service.receipt_embed(row),private=True)
        finally:
            cog.cog_unload()
            fixture.tearDownModule()


if __name__=='__main__':
    asyncio.run(main())
