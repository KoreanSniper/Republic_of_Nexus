"""공개 설정 분할·중앙 금액·자동 벌금의 핵심만 임시 자료로 확인한다."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from util.public_config import load_public_config,update_public_config,CONFIG_PATH
from util.config_values import read_config,automatic_fine
from util.fines import levy_automatic_fine,migrate_fines
import test_simple_work
import test_confiscation

TEMP_ROOT=CONFIG_PATH.parent/'.tmp'
TEMP_ROOT.mkdir(exist_ok=True)


class SplitConfigTests(unittest.TestCase):
    """환경 파일·운영 DB·실제 Discord에 접근하지 않는다."""

    def test_split_write_and_legacy(self):
        """소유 파일에만 변경을 기록하고 구 단일 파일과 로컬 우선 값을 보존한다."""
        with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as folder:
            root=Path(folder);(root/'config').mkdir()
            path=root/'config.json';channels=root/'config/channels.json';roles=root/'config/roles.json'
            path.write_text(json.dumps(dict(includes=['config/channels.json','config/roles.json'])),encoding='utf-8')
            channels.write_text('{"RULES_CHANNEL_ID":"11"}',encoding='utf-8');roles.write_text('{"CITIZEN_ROLE_ID":"22"}',encoding='utf-8')
            result=update_public_config({'RULES_CHANNEL_ID':'33','FUGITIVE_ROLE_ID':'44'},path)
            self.assertEqual(result['CITIZEN_ROLE_ID'],'22');self.assertEqual(result['FUGITIVE_ROLE_ID'],'44')
            self.assertEqual(json.loads(channels.read_text())['RULES_CHANNEL_ID'],'33')
            self.assertNotIn('RULES_CHANNEL_ID',json.loads(path.read_text()))
            path.write_text('{"RULES_CHANNEL_ID":"99","includes":["config/channels.json","config/roles.json"]}',encoding='utf-8')
            self.assertEqual(load_public_config(path)['RULES_CHANNEL_ID'],'99')
            path.write_text('{"RULES_CHANNEL_ID":"55"}',encoding='utf-8')
            self.assertEqual(update_public_config({'RULES_CHANNEL_ID':'66'},path)['RULES_CHANNEL_ID'],'66')

    def test_invalid_includes_and_money(self):
        """순환·비밀 경로·잘못된 금액을 실제 파일 접근 전에 차단한다."""
        with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as folder:
            root=Path(folder);path=root/'config.json'
            path.write_text('{"includes":["config.json"]}',encoding='utf-8')
            with self.assertRaises(ValueError):load_public_config(path)
            path.write_text('{"includes":["secret.json"]}',encoding='utf-8')
            with self.assertRaises(ValueError):load_public_config(path)
            money=root/'nex.json';feature=root/'feature.json'
            money.write_text('{"work":{"reward":250}}',encoding='utf-8');feature.write_text('{"price":{"$nex":"work.reward"}}',encoding='utf-8')
            with patch('util.config_values.NEX_PATH',money):
                self.assertEqual(read_config(feature)['price'],250)
                money.write_text('{"work":{"reward":-1}}',encoding='utf-8')
                with self.assertRaises(ValueError):read_config(feature)

    def test_existing_ids_preserved(self):
        """실제 공개 이전본과 분할 결과의 모든 설정값이 같은지 읽기만 비교한다."""
        backups=sorted((CONFIG_PATH.parent/'backup/config-split').glob('*/config.json'))
        self.assertTrue(backups)
        self.assertEqual(load_public_config(backups[-1]),load_public_config(CONFIG_PATH))
        for name in ('elections','state_shops','content','holidays','stocks','transport','transport_rates'):
            before=json.loads((backups[-1].parent/f'{name}.json').read_text(encoding='utf-8-sig'))
            self.assertEqual(before,read_config(CONFIG_PATH.parent/'config'/f'{name}.json'),name)

    def test_work_reward_snapshot(self):
        """금액 변경은 새 작업에 적용하고 이미 시작한 보상은 유지한다."""
        fixture=test_simple_work.SimpleWorkTests();fixture.setUp()
        try:
            with patch('util.work.nex_value',return_value=150):row=fixture.service.start(1,11,100)
            with patch('util.work.nex_value',return_value=200):
                other=fixture.service.start(2,11,101)
                for i in range(50):fixture.service.click(row['id'],1,11,str(i),100+i)
            self.assertEqual(fixture.service.get(row['id'])['reward'],150)
            self.assertEqual(other['reward'],200)
            self.assertEqual(fixture.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0],1150)
        finally:fixture.tearDown()

    def test_automatic_fine_once_and_unpaid(self):
        """잔액 부족분을 미납으로 남기고 반복 실행해도 돈을 두 번 걷지 않는다."""
        fixture=test_confiscation.ConfiscationTests();fixture.setUp();db=fixture.db
        try:
            db.execute('ALTER TABLE punishments ADD COLUMN fine INTEGER DEFAULT 0');db.commit();migrate_fines(db)
            db.execute("INSERT INTO settings VALUES ('finance.mode','mint_burn','운영 정책')")
            db.execute("INSERT INTO moderation_actions(message_id,guild_id,channel_id,user_id,source,rule_ids,punishment_type,reason,created_at) VALUES (99,11,22,2,'spam','[]','warn','도배',100)")
            ident=db.execute('SELECT id FROM moderation_actions WHERE message_id=99').fetchone()[0];db.commit()
            result,created=levy_automatic_fine(db,ident,1500,999,101)
            self.assertTrue(created);self.assertEqual((result['paid'],result['due']),(1200,300))
            repeated,created=levy_automatic_fine(db,ident,1500,999,102)
            self.assertFalse(created);self.assertEqual(repeated,result)
            self.assertEqual(db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM financial_fines').fetchone()[0],1)
            self.assertEqual(automatic_fine({'delete_only':True,'spam_count':5}),0)
            self.assertEqual(automatic_fine({'kind':'warn','fine_eligible':False}),0)
        finally:fixture.tearDown()


if __name__=='__main__':
    unittest.main()
