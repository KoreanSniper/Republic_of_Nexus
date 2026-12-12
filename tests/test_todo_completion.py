"""남은 상점 연결과 규칙 표시의 핵심 동작만 메모리 DB로 확인한다."""

import copy
import importlib
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch,Mock

from util.content import ContentService,configuration
from util.content_schema import STATEMENTS
import test_simple_work


class RemainingTests(unittest.TestCase):
    """실제 Discord와 운영 DB에 접근하지 않는 짧은 확인이다."""

    def test_rules_split_and_invalid_page(self):
        """긴 유니코드 본문을 보존하고 마지막·잘못된 페이지를 안전하게 표시한다."""
        db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
        db.execute('CREATE TABLE rules(page INTEGER,title TEXT,content TEXT)')
        body='헌법 📖\n'*1600
        db.execute('INSERT INTO rules VALUES (?,?,?)',(3,'📖 헌법',body))
        with patch.dict(sys.modules,{'util.db_setup':SimpleNamespace()}):
            sys.modules.pop('util.rule',None);module=importlib.import_module('util.rule')
        try:
            pages=module.rules_pages(db.cursor())
            self.assertEqual(''.join(page[1] for page in pages),body)
            self.assertTrue(all(len(page[1].encode('utf-16-le'))//2<=3500 for page in pages))
            with patch.object(module.discord,'File',return_value=Mock()):
                embed,_=module.create_rules_embed(db.cursor(),999)
            self.assertIn(f'{len(pages)}/{len(pages)}',embed.footer.text)
            self.assertLess(len(embed),6000)
            self.assertTrue(any(item.custom_id=='nexus:rules:last' for item in module.RulesView(db.cursor()).children))
        finally:
            db.close();sys.modules.pop('util.rule',None)

    def test_virtual_purchase_atomic_and_idempotent(self):
        """설정된 수집품 구매만 결제하고 중복 확인과 조건 변경은 다시 차감하지 않는다."""
        fixture=test_simple_work.SimpleWorkTests();fixture.setUp();db=fixture.db
        try:
            db.execute('ALTER TABLE citizens ADD COLUMN department INTEGER DEFAULT 1')
            db.execute('CREATE TABLE travel(user_id INTEGER)')
            for sql in STATEMENTS:db.execute(sql)
            db.commit()
            config=configuration();item=next(item for item in config['items'] if item['type']!='quest')
            config['virtual_shop_products']=[dict(id='sample',item_id=item['id'],price=100,regions=[1])]
            with patch('util.content.configuration',return_value=config):
                service=ContentService(db);service.sync_definitions()
                quote=copy.deepcopy(config['virtual_shop_products'][0])
                service.purchase_virtual(1,'sample',1,100,'purchase:1',100,quoted_product=quote)
                service.purchase_virtual(1,'sample',1,100,'purchase:1',100,quoted_product=quote)
                self.assertEqual(db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0],900)
                self.assertEqual(db.execute('SELECT quantity FROM citizen_items WHERE user_id=1').fetchone()[0],1)
                config['virtual_shop_products'][0]['regions']=[1,2]
                with self.assertRaisesRegex(ValueError,'변경'):
                    service.purchase_virtual(1,'sample',1,100,'purchase:2',101,quoted_product=quote)
                self.assertEqual(db.execute('SELECT count(*) FROM content_rewards').fetchone()[0],1)
        finally:fixture.tearDown()

    def test_virtual_shop_empty_and_pagination(self):
        """빈 상점과 25개를 초과하는 상품도 메뉴 제한 이내로 나눠 표시한다."""
        from util.virtual_shop_views import VirtualShopView
        entries=[dict(id=str(index),price=100,item=dict(name=f'상품 {index}',type='badge',rarity='일반')) for index in range(31)]
        with patch('util.virtual_shop_views.available_products',return_value=entries):
            view=VirtualShopView(None,1,1);embed=view.render()
            self.assertEqual(len(embed.fields),10)
            self.assertEqual(len(view.children[0].options),10)
            view.page=3;self.assertEqual(len(view.render().fields),1)
        with patch('util.virtual_shop_views.available_products',return_value=[]):
            view=VirtualShopView(None,1,1)
            self.assertIn('없습니다',view.render().description)
            self.assertFalse(view.children)


if __name__=='__main__':
    unittest.main()
