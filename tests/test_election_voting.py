"""임시 원장으로 비밀투표 확인·변경·기한·고정 선거구를 검사한다."""

import unittest

import test_election_law as fixture
from util.election_voting import prepare_voting,create_session,proposal,finish_vote,voter_contest
from util.election_candidates import withdraw_candidate
from util.election_residence import record_residence


def tearDownModule():
    """실제 원장이 아닌 검사 템플릿과 폴더만 정리한다."""
    fixture.tearDownModule()


class VotingTests(unittest.TestCase):
    """원본 후보·경제 스키마를 재사용하여 투표의 실제 DB 효과를 확인한다."""

    def setUp(self):
        """세 후보 조와 충분한 시민 경과일을 가진 임시 선거를 준비한다."""
        self.base=fixture.ElectionLawTests()
        self.base.setUp()
        self.db,self.config,self.election=self.base.db,self.base.config,self.base.election
        self.candidates=self.base.base.base
        self.first=self.candidates.register()
        self.second=self.candidates.register(actor=104,partner=105,share=500,key='second')
        self.governor=self.candidates.register(kind='governor',actor=106,partner=None,share=200,key='governor')
        self.gov=self.candidates.election('governor',106)
        self.now=self.election['vote_start']+60

    def tearDown(self):
        """독립 검사 원장만 닫는다."""
        self.base.tearDown()

    def prepare(self,stamp=None):
        """투표 시작 명부와 공개 후보 스냅샷을 고정한다."""
        prepare_voting(self.db,self.now if stamp is None else stamp)

    def draft(self,user=103,candidate=None,support=True,key='draft',election=None,stamp=None):
        """실제 투표 전의 개인 확인 초안을 만든다."""
        self.prepare()
        election=self.election if election is None else election
        return proposal(self.db,election['id'],1,user,self.first if candidate is None else candidate,support,key,
            self.now if stamp is None else stamp,self.config)

    def cast(self,user=103,candidate=None,support=True,key='vote',election=None):
        """본인 최종 확인까지 진행하여 실제 한 표를 저장한다."""
        draft=self.draft(user,candidate,support,key,election)
        finish_vote(self.db,draft,user,True,self.now,self.config)
        return draft

    def test_proposal_does_not_vote_or_charge(self):
        """후보 선택만으로 표·재산을 변경하지 않는다."""
        before=self.db.execute('SELECT SUM(balance) FROM citizens').fetchone()[0]
        self.draft()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM votes').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT SUM(balance) FROM citizens').fetchone()[0],before)

    def test_final_confirmation_is_once_and_scrubs_draft(self):
        """확인 연타는 한 표이며 완료 초안에서 후보 선택은 제거된다."""
        draft=self.cast()
        self.assertEqual(finish_vote(self.db,draft,103,True,self.now+1,self.config),'already_cast')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM votes').fetchone()[0],1)
        row=self.db.execute('SELECT candidate_id,support FROM election_ballot_drafts WHERE id=?',(draft,)).fetchone()
        self.assertEqual(tuple(row),(None,None))

    def test_vote_change_replaces_existing_vote(self):
        """새 확인은 기존 표를 갱신하며 이전 완료 버튼이 새 표를 되돌리지 못한다."""
        old=self.cast()
        self.cast(candidate=self.second,key='new')
        finish_vote(self.db,old,103,True,self.now+1,self.config)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM votes').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT candidate_id FROM votes').fetchone()[0],self.second)

    def test_cancel_preserves_previous_vote(self):
        """다른 후보의 최종 확인을 취소하면 이미 행사한 표가 유지된다."""
        self.cast()
        draft=self.draft(candidate=self.second,key='cancel')
        finish_vote(self.db,draft,103,False,self.now,self.config)
        self.assertEqual(self.db.execute('SELECT candidate_id FROM votes').fetchone()[0],self.first)

    def test_another_voter_cannot_confirm_draft(self):
        """개인 확인 토큰을 다른 시민이 알아도 투표할 수 없다."""
        draft=self.draft()
        with self.assertRaises(ValueError):
            finish_vote(self.db,draft,107,True,self.now,self.config)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM votes').fetchone()[0],0)

    def test_stale_pending_draft_is_superseded(self):
        """다른 후보를 새로 선택하면 과거 미확인 화면이 무효가 된다."""
        first=self.draft(key='first')
        self.draft(candidate=self.second,key='second')
        with self.assertRaises(ValueError):
            finish_vote(self.db,first,103,True,self.now,self.config)

    def test_exact_closing_time_rejects_and_expiry_scrubs(self):
        """마감 정각부터 변경을 막고 만료 초안 선택을 지운다."""
        draft=self.draft()
        with self.assertRaises(ValueError):
            finish_vote(self.db,draft,103,True,self.election['vote_end'],self.config)
        self.prepare(self.election['vote_end'])
        row=self.db.execute('SELECT status,candidate_id FROM election_ballot_drafts WHERE id=?',(draft,)).fetchone()
        self.assertEqual(tuple(row),('expired',None))

    def test_approval_vote_supports_no_without_fake_second_candidate(self):
        """단독 도지사 후보는 같은 후보 ID의 찬반으로 투표한다."""
        self.cast(candidate=self.governor,support=False,election=self.gov)
        row=self.db.execute('SELECT candidate_id,support FROM votes WHERE election_id=?',(self.gov['id'],)).fetchone()
        self.assertEqual(tuple(row),(self.governor,0))

    def test_plurality_does_not_accept_no_option(self):
        """복수 후보 선거에 찬반 거부 선택을 끼워 넣지 못한다."""
        with self.assertRaises(ValueError):
            self.draft(support=False)

    def test_constituency_remains_frozen_after_registered_move(self):
        """투표 중 등록 거주지를 바꿔도 시작 당시 도지사 선거구를 유지한다."""
        self.prepare()
        with self.db:
            record_residence(self.db.cursor(),103,2,self.now+1,'검사 중 이주')
        selected=voter_contest(self.db,'governor',103,self.now+2,self.config)
        self.assertEqual(selected['department'],1)
        self.cast(candidate=self.governor,election=self.gov)
        self.assertEqual(self.db.execute('SELECT department FROM votes').fetchone()[0],1)

    def test_citizenship_age_is_checked_at_cast(self):
        """시작 명부에 있어도 시민 등록 후 3일이 지나지 않았다면 투표하지 못한다."""
        with self.db:
            self.db.execute('UPDATE citizens SET joined_at=? WHERE user_id=107',(self.election['vote_start']-2*86400,))
        with self.assertRaises(ValueError):
            self.draft(user=107)

    def test_candidate_loss_between_selection_and_confirmation(self):
        """선택 뒤 사퇴한 후보에게 최종 표를 넣지 못한다."""
        draft=self.draft(candidate=self.second)
        withdraw_candidate(self.db,self.election['id'],104,'withdraw-during-vote',self.now+1,self.second)
        with self.assertRaises(ValueError):
            finish_vote(self.db,draft,103,True,self.now+2,self.config)

    def test_session_is_personal_and_stable_per_round(self):
        """개인 열람 토큰은 같은 사용자·회차에서 재사용하고 다른 사용자와 구분한다."""
        self.prepare()
        first=create_session(self.db,self.election['id'],1,103,self.now,self.config)
        second=create_session(self.db,self.election['id'],1,103,self.now+1,self.config)
        other=create_session(self.db,self.election['id'],1,107,self.now,self.config)
        self.assertEqual(first,second)
        self.assertNotEqual(first,other)

    def test_review_hold_blocks_final_confirmation(self):
        """장기 중단 검토를 연 뒤에는 이미 열린 개인 확인도 접수하지 않는다."""
        draft=self.draft()
        with self.db:
            self.db.execute('UPDATE elections SET review_pending=1 WHERE id=?',(self.election['id'],))
        with self.assertRaises(ValueError):
            finish_vote(self.db,draft,103,True,self.now,self.config)
