"""실제 제재 없이 선거법 심사 전 금지·확정 벌금·포상·중복·이의 원장을 검사한다."""

import unittest

import test_election_runtime as fixture
from util.election_law import migrate_law,report_violation,adjudicate,lodge_appeal,penalty_plan,month_end,resolve_appeal
from util.economy import KST
from util.election_voting import migrate_voting
from util.election_results import migrate_results
from util.election_law import invalidate_election
from util.election_law_recovery import create_rerun
from datetime import datetime


def tearDownModule():
    """임시 템플릿과 검사 폴더만 정리한다."""
    fixture.tearDownModule()


class ElectionLawTests(unittest.TestCase):
    """검토하지 않은 신고가 재산이나 후보 자격을 변경하지 않는지 확인한다."""

    def setUp(self):
        """기존 후보·일정 테스트의 독립 메모리 DB를 재사용한다."""
        self.base=fixture.ClockTests()
        self.base.setUp()
        self.db,self.now,self.config,self.election=self.base.db,self.base.now,self.base.config,self.base.row
        migrate_law(self.db)
        migrate_voting(self.db)
        migrate_results(self.db)

    def tearDown(self):
        """검사 전용 연결을 닫는다."""
        self.base.tearDown()

    def report(self,code='unsolicited_dm',key='one',target=101):
        """증거 참조가 있는 가짜 신고만 등록한다."""
        return report_violation(self.db,self.election['id'],103,target,code,'검토 요청',f'https://example.test/evidence/{key}',99,self.now)

    def decide(self,ident,confirmed=True,options=None):
        """검토 사실·증거를 명시한 가짜 소유자 판단을 전달한다."""
        return adjudicate(self.db,ident,999,1,99,confirmed,'증거에서 위반 확인' if confirmed else '증거 부족',
            'https://example.test/review',self.now+1,self.config,options)

    def test_report_does_not_punish(self):
        """신고만으로 재산·제재가 변경되지 않는다."""
        balance=self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0]
        self.report()
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],balance)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM election_law_actions').fetchone()[0],0)

    def test_evidence_required(self):
        """검토 가능한 자료 참조 없이 접수하지 않는다."""
        with self.assertRaises(ValueError):
            report_violation(self.db,self.election['id'],103,101,'bribery','의심','자료 없음',99,self.now)

    def test_same_incident_ignores_alternative_clause(self):
        """조항만 바꿔 같은 증거를 다시 내도 별도 처벌 사건이 늘지 않는다."""
        one=self.report()
        two=self.report('bribery')
        self.assertEqual(one,two)

    def test_confirmed_dm_burns_and_rewards_once(self):
        """확정된 무단 DM 벌금은 소각하고 포상금만 신규 발행한다."""
        before={r[0]:r[1] for r in self.db.execute('SELECT user_id,balance FROM citizens WHERE user_id IN (101,103)')}
        ident=self.report()
        result=self.decide(ident)
        self.assertEqual(result['plan']['fine'],500)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],before[101]-500)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=103').fetchone()[0],before[103]+100)
        self.decide(ident)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM financial_fines').fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type='election_report_reward'").fetchone()[0],1)

    def test_partial_fine_keeps_unpaid(self):
        """잔액 부족 시 가능한 금액만 소각하고 미납 원장을 남긴다."""
        with self.db:
            self.db.execute('UPDATE citizens SET balance=20 WHERE user_id=101')
        self.decide(self.report())
        row=self.db.execute('SELECT assessed,paid FROM financial_fines').fetchone()
        self.assertEqual(tuple(row),(500,20))

    def test_dismissal_does_not_penalize_reporter(self):
        """증거 부족 기각은 신고자의 벌금·허위 신고 확정을 만들지 않는다."""
        self.decide(self.report(),False)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM election_law_actions').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM election_law_effects WHERE kind=\'notice\'').fetchone()[0],1)

    def test_falsehood_requires_intent(self):
        """실수나 의견을 고의 허위 사실로 자동 처벌하지 않는다."""
        ident=self.report('intentional_falsehood')
        with self.assertRaises(ValueError):
            self.decide(ident)
        self.assertIsNone(self.db.execute('SELECT verdict_at FROM reports WHERE id=?',(ident,)).fetchone()[0])

    def test_repeat_dm_ban_and_higher_fine(self):
        """재차 확인된 무단 DM에는 누진 벌금과 한 달 출마 제한을 기록한다."""
        self.decide(self.report(key='first'))
        result=self.decide(self.report(key='second'))
        self.assertEqual(result['plan']['fine'],1000)
        self.assertEqual(result['plan']['ban_months'],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM election_candidacy_bans').fetchone()[0],1)

    def test_bribery_recovery_is_separate_fine(self):
        """부당 Nex 환수는 벌금과 구분한 미납·거래 원장으로 남긴다."""
        result=self.decide(self.report('bribery'),options={'recovery_nex':50})
        self.assertEqual(len(result['actions']),2)
        purposes={r[0] for r in self.db.execute('SELECT purpose FROM election_law_actions')}
        self.assertEqual(purposes,{'penalty','recovery'})

    def test_appeal_is_owner_only_and_idempotent(self):
        """대상 본인의 이의제기만 허용하고 반복 제출로 이의 원장을 복제하지 않는다."""
        ident=self.report()
        self.decide(ident)
        with self.assertRaises(ValueError):
            lodge_appeal(self.db,ident,102,'재심 요청','',self.now+2)
        self.assertTrue(lodge_appeal(self.db,ident,101,'재심 요청','',self.now+2))
        self.assertFalse(lodge_appeal(self.db,ident,101,'재심 요청','',self.now+3))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM appeals').fetchone()[0],1)

    def test_calendar_ban_clamps_end_of_month(self):
        """말일의 달력 개월 제한이 다음 달 범위를 넘지 않는다."""
        stamp=int(datetime(2027,1,31,12,tzinfo=KST).timestamp())
        self.assertEqual(datetime.fromtimestamp(month_end(stamp,1),KST).day,28)

    def test_financial_transaction_rolls_back_on_bad_recovery(self):
        """판결 옵션 오류 시 이미 계산한 벌금·경고·포상도 함께 롤백한다."""
        ident=self.report('bribery')
        with self.assertRaises(ValueError):
            self.decide(ident,options={'recovery_nex':-1})
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM election_law_actions').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM financial_fines').fetchone()[0],0)

    def test_appeal_refunds_paid_and_cancels_unpaid_once(self):
        """재심 취소 시 납부액만 신규 발행 환불하고 미납 전액을 해제한다."""
        with self.db:
            self.db.execute('UPDATE citizens SET balance=20 WHERE user_id=101')
        ident=self.report()
        self.decide(ident)
        lodge_appeal(self.db,ident,101,'증거 재검토','',self.now+2)
        self.assertEqual(resolve_appeal(self.db,ident,999,False,'처분 취소',self.now+3),'accepted')
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],20)
        fine=self.db.execute('SELECT reduced,refunded FROM financial_fines').fetchone()
        self.assertEqual(tuple(fine),(500,20))
        resolve_appeal(self.db,ident,999,False,'반복 확인',self.now+4)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type='election_appeal_refund'").fetchone()[0],1)

    def test_appeal_uphold_preserves_penalty_and_ban(self):
        """기각된 이의는 기존 징수액이나 출마 제한을 변경하지 않는다."""
        self.decide(self.report(key='first'))
        ident=self.report(key='repeat')
        self.decide(ident)
        lodge_appeal(self.db,ident,101,'재심 요청','',self.now+2)
        resolve_appeal(self.db,ident,999,True,'원처분 적법',self.now+3)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM election_candidacy_bans WHERE revoked_at IS NULL").fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type='election_appeal_refund'").fetchone()[0],0)

    def test_appeal_requires_preexisting_intake(self):
        """본인의 이의 접수 없이 심사 결과를 새로 덮어쓰지 않는다."""
        ident=self.report()
        self.decide(ident)
        with self.assertRaises(ValueError):
            resolve_appeal(self.db,ident,999,False,'취소 요청',self.now+2)

    def rerun_schedule(self):
        """원래 임기 안에 들어가는 명시적 재선거 일정을 만든다."""
        return {key:self.now+60*(index+1) for index,key in enumerate(('registration_start','registration_end','debate','campaign_end','vote_start','vote_end','result'))}

    def test_invalidation_preserves_votes_candidates_and_fees(self):
        """선거 무효 처리가 표·후보·등록비 납부 원장을 삭제하지 않는다."""
        candidate=self.base.base.register()
        with self.db:
            self.db.execute('INSERT INTO votes(election_id,voter_id,candidate_id,department,voted_at) VALUES (?,?,?,?,?)',
                (self.election['id'],103,candidate,1,self.election['vote_start']+1))
        self.assertTrue(invalidate_election(self.db,self.election['id'],999,'확인된 조작',self.now+10))
        self.assertFalse(invalidate_election(self.db,self.election['id'],999,'반복 확인',self.now+11))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM votes').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM candidate_fee_payments').fetchone()[0],2)
        self.assertIsNotNone(self.db.execute('SELECT id FROM candidates WHERE id=?',(candidate,)).fetchone())

    def test_rerun_keeps_term_end_and_refunds_only_once(self):
        """명시적 반환 선택은 기존 유효 후보 납부액만 정산하고 원래 임기 종료를 유지한다."""
        self.base.base.register()
        before=self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0]
        invalidate_election(self.db,self.election['id'],999,'확인된 조작',self.now+10)
        ident=create_rerun(self.db,self.election['id'],self.rerun_schedule(),True,999,self.now+11)
        new=self.db.execute('SELECT * FROM elections WHERE id=?',(ident,)).fetchone()
        self.assertEqual(new['term_end'],self.election['term_end'])
        self.assertEqual(new['contest_kind'],'rerun')
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],before+400)
        with self.assertRaises(ValueError):
            create_rerun(self.db,self.election['id'],self.rerun_schedule(),True,999,self.now+12)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type='election_void_fee_refund'").fetchone()[0],2)

    def test_rerun_refund_choice_is_explicit(self):
        """반환을 선택하지 않으면 기존 금융 기록을 그대로 유지한다."""
        self.base.base.register()
        before=self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0]
        invalidate_election(self.db,self.election['id'],999,'확인된 조작',self.now+10)
        create_rerun(self.db,self.election['id'],self.rerun_schedule(),False,999,self.now+11)
        self.assertEqual(self.db.execute('SELECT balance FROM citizens WHERE user_id=101').fetchone()[0],before)

    def test_rerun_requires_void_source(self):
        """정상 선거를 원본 보존 무효 승인 없이 새 선거로 대체하지 않는다."""
        with self.assertRaises(ValueError):
            create_rerun(self.db,self.election['id'],self.rerun_schedule(),False,999,self.now+11)
