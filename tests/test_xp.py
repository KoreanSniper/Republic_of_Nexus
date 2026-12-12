"""시민 XP의 핵심 계산과 중복 지급만 짧게 확인한다."""

import unittest
from util.xp import migrate_xp,award_activity,read_growth,level_progress,progress_text
from util.moderation import transaction
import test_simple_work


class XPTests(unittest.TestCase):
    """기존 일하기의 메모리 DB를 재사용하여 운영 데이터에 접근하지 않는다."""

    def setUp(self):
        """기존 경제 테스트 원장에 성장 스키마를 추가한다."""
        self.fixture=test_simple_work.SimpleWorkTests();self.fixture.setUp()
        self.db=self.fixture.db;migrate_xp(self.db)

    def tearDown(self):
        """테스트 DB를 닫는다."""
        self.fixture.tearDown()

    def test_level_boundaries_and_bar(self):
        """레벨 경계와 XP 바가 올바르게 계산된다."""
        self.assertEqual(level_progress(99)['level'],1)
        self.assertEqual((level_progress(100)['level'],level_progress(100)['current']),(2,0))
        value=level_progress(350)
        self.assertEqual((value['level'],value['current'],value['required']),(3,50,300))
        self.assertIn('XP',progress_text(value))

    def test_duplicate_and_transaction_rollback(self):
        """같은 활동은 한 번만 지급하며 원래 거래가 실패하면 XP도 롤백한다."""
        with transaction(self.db) as cursor:
            self.assertEqual(award_activity(cursor,1,'work','same',100),20)
            self.assertEqual(award_activity(cursor,1,'work','same',101),0)
        with self.assertRaises(RuntimeError):
            with transaction(self.db) as cursor:
                award_activity(cursor,1,'attendance','rollback',102)
                raise RuntimeError('가짜 오류')
        self.assertEqual(read_growth(self.db.cursor(),1)['total'],20)

    def test_work_completion_awards_once(self):
        """실제 일하기 완료 경로에서 Nex와 XP가 각각 한 번만 지급된다."""
        row=self.fixture.finish()
        self.fixture.service.click(row['id'],1,11,'repeat',150)
        self.assertEqual(read_growth(self.db.cursor(),1)['total'],20)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=1').fetchone()[0],1100)


if __name__=='__main__':
    unittest.main()
