"""운영 DB와 Discord 접속 없이 법률 설치·양정·집행 근거를 확인한다."""

import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import importlib
import sys

from util.legal_documents import migrate_legal_documents, split_text
from util.legal_policy import migrate_legal_policy, catalog, evaluate, require_legal_basis, bind_action
from util.config_values import automatic_fine


class LegalTests(unittest.TestCase):
    """공포 문안과 실제 제재표 계산이 일치하는지 가벼운 메모리 DB로 확인한다."""

    def setUp(self):
        """최소 과거 규칙과 제재 테이블만 만든다."""
        self.db=sqlite3.connect(':memory:')
        self.db.row_factory=sqlite3.Row
        self.db.executescript('''CREATE TABLE rules(id INTEGER PRIMARY KEY,page INTEGER UNIQUE,title TEXT,content TEXT,updated_at INTEGER);
            INSERT INTO rules VALUES (1,1,'기존 헌법','기존 원문',1);
            CREATE TABLE moderation_actions(id INTEGER PRIMARY KEY,message_id INTEGER,punishment_type TEXT,is_revoked INTEGER DEFAULT 0,is_false_positive INTEGER DEFAULT 0);''')
        migrate_legal_documents(self.db,now=100)
        migrate_legal_policy(self.db)
        self.facts=dict(loss=0,victims=1,directed=0,self_report=False,restored=False,attempt=False)

    def tearDown(self):
        """임시 연결을 닫는다."""
        self.db.close()

    def decision(self,codes):
        """같은 가상 사건의 법률 결과를 계산한다."""
        return evaluate(self.db.cursor(),1,2,codes,self.facts,200)

    def test_install_archive_and_idempotency(self):
        """헌법·요약·여섯 법률·부칙을 저장하고 이전 원문은 한 번만 보관한다."""
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM legal_documents').fetchone()[0],9)
        archived=json.loads(self.db.execute('SELECT rules FROM legal_rule_archive').fetchone()[0])
        self.assertEqual(archived[0][3],'기존 원문')
        self.assertFalse(migrate_legal_documents(self.db,now=300))
        self.assertEqual(len(catalog(self.db.cursor())[0]),21)
        titles=[row[0] for row in self.db.execute('SELECT title FROM rules ORDER BY page')]
        self.assertGreater(len(titles),7)
        self.assertIn('전문',titles[0])
        self.assertIn('제1장',titles[1])
        self.assertIn('부칙',titles[-1])
        for law in ('형법','채널이용법','제재절차법','경제법','선거법','시민권법'):
            self.assertTrue(any(law in title for title in titles),law)
        self.assertNotIn('시스템 연계 검토 사항', ''.join(row[0] for row in self.db.execute('SELECT content FROM legal_documents')))

    def test_baseline_and_no_double_halving(self):
        """1단계와 0단계·미수의 중복 반감 방지를 확인한다."""
        self.assertEqual(self.decision(['C13'])['value'],1000)
        self.facts['attempt']=True
        self.assertEqual(self.decision(['C13'])['value'],500)
        self.facts['self_report']=True
        self.facts['restored']=True
        self.assertEqual(self.decision(['C13'])['value'],500)

    def test_overlap_grade_and_cap(self):
        """금액·시간 환산 없이 법률상 위반등급으로 주된 제재를 고른다."""
        self.assertEqual(self.decision(['C04','C06'])['code'],'C06')
        self.facts.update(loss=50000,victims=3,directed=2)
        self.assertEqual(self.decision(['C13'])['stage'],3)

    def test_stage_zero_warning_is_finding(self):
        """0단계 경고는 제재 면제 판단으로 표현한다."""
        self.facts['restored']=True
        self.assertEqual(self.decision(['C01'])['kind'],'finding')

    def test_invalid_attempt(self):
        """허용되지 않은 코드에는 미수 감경을 적용하지 않는다."""
        self.facts['attempt']=True
        with self.assertRaises(ValueError):self.decision(['C04'])

    def test_unfinalized_prior_is_not_recurrence(self):
        """행위 전 확정되지 않은 기록은 재범에 사용하지 않는다."""
        self.db.execute("INSERT INTO moderation_actions(id,message_id,punishment_type) VALUES (1,9,'fine')")
        self.db.execute('''INSERT INTO legal_assessments(id,request_id,guild_id,actor_id,target_id,version,codes,decision,facts,evidence,occurred_at,created_at,action_id)
            VALUES (1,9,1,3,2,'v','["C13"]','{}','{}','{}',150,150,1)''')
        self.db.commit()
        self.assertEqual(self.decision(['C13'])['stage'],1)
        self.db.execute('UPDATE legal_assessments SET finalized_at=180 WHERE id=1')
        self.db.commit()
        self.assertEqual(self.decision(['C13'])['stage'],2)

    def test_basis_quantity_and_single_binding(self):
        """판단서 없는 집행·수량 변경·중복 연결을 차단한다."""
        ctx=SimpleNamespace(id=55,guild_id=1,user=SimpleNamespace(id=3),guild=SimpleNamespace(owner_id=3))
        with self.assertRaises(ValueError):require_legal_basis(self.db.cursor(),ctx,2,'fine',1000,'임의 사유',200)
        decision=self.decision(['C13'])
        self.db.execute('''INSERT INTO legal_assessments(id,request_id,guild_id,actor_id,target_id,version,codes,decision,facts,evidence,occurred_at,created_at)
            VALUES (1,55,1,3,2,'v','["C13"]',?,'{}','{}',150,150)''',(json.dumps(decision),))
        self.db.commit()
        require_legal_basis(self.db.cursor(),ctx,2,'fine',1000,'[법률#1] 사유',200)
        with self.assertRaises(ValueError):require_legal_basis(self.db.cursor(),ctx,2,'fine',2000,'[법률#1] 사유',200)
        bind_action(self.db.cursor(),'[법률#1]',7)
        with self.assertRaises(ValueError):bind_action(self.db.cursor(),'[법률#1]',8)

    def test_utf16_and_spam_fine(self):
        """긴 문자·이모지 페이지 제한과 자동 도배 벌금 금지를 확인한다."""
        self.assertTrue(all(len(page.encode('utf-16-le'))//2<=3400 for page in split_text('가😀\n'*4000)))
        self.assertEqual(automatic_fine({'spam_count':5,'kind':'timeout'}),0)

    def test_ui_module_loading(self):
        """운영 DB 모듈을 대체한 상태에서 법률 UI와 공식 명령 클래스를 불러온다."""
        stub=SimpleNamespace(db=self.db,cursor=self.db.cursor())
        with patch.dict(sys.modules,{'util.db_setup':stub}):
            for name in ('cogs.legal_adjudication','cogs.legal_library'):
                sys.modules.pop(name,None)
                module=importlib.import_module(name)
                self.assertTrue(callable(module.setup))
            adjudication=sys.modules['cogs.legal_adjudication']
            modal=adjudication.LegalDecision(SimpleNamespace(),1,2,'fine',1000,'사실','경고문')
            self.assertEqual(len(modal.children),5)
            for child in modal.children:self.assertLessEqual(len(child.label),45)
            embed,total=sys.modules['cogs.legal_library'].document_embed('user_rules')
            self.assertLess(len(embed),6000)
            self.assertEqual(total,1)
            self.assertEqual(len(sys.modules['cogs.legal_library'].law_view('user_rules',0,total).children),0)
            # 공식 슬래시 정의를 로드하되 main이나 실제 DB 초기화는 수행하지 않는다.
            sys.modules.pop('cogs.official_commands',None)
            self.assertTrue(callable(importlib.import_module('cogs.official_commands').setup))


class LegalAppealTests(unittest.TestCase):
    """실제 금융 취소 함수를 기존 메모리 DB 테스트 구조에서 확인한다."""

    def setUp(self):
        """기존 벌금·감옥 원장을 재사용하고 법률 판단서만 추가한다."""
        import test_sanction_cancel
        from util.db_utils import add_column
        self.fixture=test_sanction_cancel.CancelTests()
        self.fixture.setUp()
        self.db=self.fixture.db
        self.db.executescript('CREATE TABLE rules(id INTEGER PRIMARY KEY,page INTEGER UNIQUE,title TEXT,content TEXT,updated_at INTEGER);')
        with self.db:
            add_column(self.db.cursor(),'scheduled_executions','next_run','INTEGER DEFAULT 0')
        migrate_legal_documents(self.db,now=100)
        migrate_legal_policy(self.db)
        decision=dict(kind='fine',value=500,code='C13',stage=0,label='가상 판단')
        self.db.execute('''INSERT INTO legal_assessments(id,request_id,guild_id,actor_id,target_id,version,codes,decision,facts,evidence,occurred_at,created_at)
            VALUES (1,900,11,1,2,'v','["C13"]',?,'{}','{}',150,150)''',(json.dumps(decision),))
        self.db.commit()
        from util.fines import levy_fine
        self.action=levy_fine(self.db,self.fixture.interaction,self.fixture.base.target,500,'[법률#1] 가상 사유',200,11)[0]['action_id']

    def tearDown(self):
        """테스트 연결만 닫는다."""
        self.fixture.tearDown()

    def test_independent_cancel_refunds_once(self):
        """독립 취소를 반복해도 실제 납부액을 넘겨 환불하지 않는다."""
        from util.legal_policy import suspend_legal_action,cancel_legal_action
        self.db.execute("UPDATE legal_assessments SET appealed_at=250,review_outcome='cancel',review_by=3,review_reason='가상 오류 확인' WHERE id=1")
        self.db.commit()
        suspend_legal_action(self.db,1,251)
        cancel_legal_action(self.db,1,252)
        cancel_legal_action(self.db,1,253)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],1200)
        self.assertEqual(self.db.execute('SELECT is_revoked FROM moderation_actions WHERE id=?',(self.action,)).fetchone()[0],1)

    def test_no_independent_decision_before_deadline(self):
        """확정 사유 없이 재산을 자동 환불하지 않는다."""
        from util.legal_policy import cancel_legal_action
        self.db.execute('UPDATE legal_assessments SET appealed_at=250 WHERE id=1')
        self.db.commit()
        with self.assertRaises(ValueError):cancel_legal_action(self.db,1,251)
        cancel_legal_action(self.db,1,250+604800)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=2').fetchone()[0],1200)

    def test_escaped_finite_sentence_does_not_become_indefinite(self):
        """탈옥 중 유한 형기의 심사 정지·재개가 무기징역으로 바뀌지 않게 한다."""
        from util.legal_policy import suspend_legal_action,resume_legal_action
        self.db.executescript('''CREATE TABLE prison_escapes(id INTEGER PRIMARY KEY,user_id,status);
            INSERT INTO prison_escapes VALUES (1,2,'escaped');''')
        self.db.execute('INSERT INTO prison_sentences VALUES (?,2,1,NULL)',(self.action,))
        self.db.execute('INSERT INTO prison_escape_sentences VALUES (1,?,120)',(self.action,))
        self.db.execute('INSERT INTO prison_states VALUES (2,0)')
        self.db.execute('UPDATE legal_assessments SET appealed_at=300 WHERE id=1')
        self.db.commit()
        suspend_legal_action(self.db,1,300)
        self.db.execute("UPDATE prison_escapes SET status='closed'")
        self.db.execute("UPDATE legal_assessments SET review_outcome='uphold' WHERE id=1")
        self.db.commit()
        resume_legal_action(self.db,1,350)
        row=self.db.execute('SELECT active,ends_at FROM prison_sentences WHERE action_id=?',(self.action,)).fetchone()
        self.assertEqual(tuple(row),(1,420))


if __name__=='__main__':
    unittest.main()
