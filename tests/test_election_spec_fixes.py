"""대조에서 확인한 보궐·대행 역할·표 보존 연장만 간단히 검사한다."""

import unittest

import test_election_law as fixture
from util.election_results import create_by_election,vacate_member,refresh_acting,sync_acting_roles,end_official
from util.election_runtime import extend_voting
from util.election_voting import prepare_voting,proposal,finish_vote,create_session
from util.election_schedule import with_public_roles
from util.config_discovery import rule_score


def tearDownModule():
    """임시 템플릿과 폴더만 정리한다."""
    fixture.tearDownModule()


class SpecFixTests(unittest.TestCase):
    """운영 DB나 실제 Discord 없이 변경한 분기만 확인한다."""

    def setUp(self):
        """기존 검사 원장과 원래 한 달 임기를 재사용한다."""
        self.base=fixture.ElectionLawTests()
        self.base.setUp()
        self.db,self.config,self.election=self.base.db,self.base.config,self.base.election
        self.config['roles'].update(president='11',vice_president='12')
        self.now=self.election['term_start']+86400

    def tearDown(self):
        """독립 검사 원장을 닫는다."""
        self.base.tearDown()

    def official(self,user,office,role):
        """원래 직책·급여를 가진 가짜 재직 기록을 만든다."""
        with self.db:
            cursor=self.db.execute('''INSERT INTO officials(user_id,position,role_id,salary,term_start,term_end,
                scheduled_term_end,election_office,election_cycle) VALUES (?,?,?,?,?,?,?,?,?)''',
                (user,office,role,self.config['daily_salaries'][office],self.election['term_start'],self.election['term_end'],
                 self.election['term_end'],office,self.election['cycle_key']))
        return cursor.lastrowid

    def schedule(self):
        """소유자가 명시한 잔여 임기 내 일정을 준비한다."""
        return {key:self.now+60*(index+1) for index,key in enumerate(('registration_start','registration_end','debate','campaign_end','vote_start','vote_end','result'))}

    def finalized_source(self):
        """이미 확정된 원선거만 보궐 대상으로 사용한다."""
        with self.db:
            self.db.execute("UPDATE elections SET status='finalized' WHERE id=?",(self.election['id'],))

    def test_vice_only_vacancy_can_open_pair_by_election(self):
        """대통령이 재직 중이고 부통령만 비어도 러닝메이트 보궐을 개설한다."""
        self.finalized_source()
        self.official(101,'president',11)
        ident=create_by_election(self.db,self.election['id'],self.schedule(),999,self.now)
        row=self.db.execute('SELECT * FROM elections WHERE id=?',(ident,)).fetchone()
        self.assertEqual(row['election_type'],'president')
        self.assertEqual(row['term_end'],self.election['term_end'])
        self.assertEqual(self.db.execute('SELECT is_active FROM officials WHERE user_id=101').fetchone()[0],1)

    def test_no_vacancy_cannot_open_by_election(self):
        """두 직책이 모두 재직 중이면 불필요한 보궐을 만들지 않는다."""
        self.finalized_source()
        self.official(101,'president',11)
        self.official(102,'vice_president',12)
        with self.assertRaises(ValueError):
            create_by_election(self.db,self.election['id'],self.schedule(),999,self.now)

    def test_acting_role_is_temporary_without_extra_office_or_salary(self):
        """부통령이 대통령 역할을 임시 승계하되 정식 임기와 급여를 추가하지 않는다."""
        self.official(102,'vice_president',12)
        with self.db:
            refresh_acting(self.db.cursor(),self.now)
            sync_acting_roles(self.db.cursor(),self.config)
        self.assertEqual(self.db.execute('SELECT desired FROM election_role_sync WHERE user_id=102 AND role_id=11').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM officials WHERE user_id=102').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT salary FROM officials WHERE user_id=102').fetchone()[0],200)
        self.official(103,'president',11)
        with self.db:
            refresh_acting(self.db.cursor(),self.now+1)
            sync_acting_roles(self.db.cursor(),self.config)
        self.assertEqual(self.db.execute('SELECT desired FROM election_role_sync WHERE user_id=102 AND role_id=11').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT is_active FROM officials WHERE user_id=102').fetchone()[0],1)

    def test_acting_becoming_formal_president_keeps_primary_role(self):
        """직무대행자가 정식 대통령이 되면 대행 종료가 대통령 역할을 회수하지 않는다."""
        ident=self.official(102,'vice_president',12)
        with self.db:
            refresh_acting(self.db.cursor(),self.now)
            sync_acting_roles(self.db.cursor(),self.config)
            old=self.db.execute('SELECT * FROM officials WHERE id=?',(ident,)).fetchone()
            end_official(self.db.cursor(),old,self.now+1,'정식 취임')
        self.official(102,'president',11)
        with self.db:
            refresh_acting(self.db.cursor(),self.now+2)
            sync_acting_roles(self.db.cursor(),self.config)
        self.assertEqual(self.db.execute('SELECT desired FROM election_role_sync WHERE user_id=102 AND role_id=11').fetchone()[0],1)

    def test_extension_preserves_vote_roll_revision_and_accepts_later_vote(self):
        """이미 표가 있어도 개표 전에는 원장·명부·개정을 유지한 채 마감만 연장한다."""
        candidate=self.base.base.base.register()
        stamp=self.election['vote_start']+1
        prepare_voting(self.db,stamp)
        session=create_session(self.db,self.election['id'],1,103,stamp,self.config)
        draft=proposal(self.db,self.election['id'],1,103,candidate,True,'before',stamp,self.config)
        finish_vote(self.db,draft,103,True,stamp,self.config)
        original=tuple(self.db.execute('SELECT * FROM votes').fetchone())
        new_end=self.election['vote_end']+3600
        extend_voting(self.db,self.election['cycle_key'],new_end,new_end+300,999,self.election['vote_end']+30)
        self.assertEqual(tuple(self.db.execute('SELECT * FROM votes').fetchone()),original)
        self.assertEqual(self.db.execute('SELECT revision FROM elections WHERE id=?',(self.election['id'],)).fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT id FROM election_ballot_sessions WHERE voter_id=103').fetchone()[0],session)
        after=self.election['vote_end']+60
        draft=proposal(self.db,self.election['id'],1,107,candidate,True,'after',after,self.config)
        finish_vote(self.db,draft,107,True,after,self.config)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM votes').fetchone()[0],2)
        self.assertEqual(self.db.execute('SELECT term_end FROM elections WHERE id=?',(self.election['id'],)).fetchone()[0],self.election['term_end'])

    def test_extension_rejects_counted_or_finalized_election(self):
        """확정된 선거를 마감 연장으로 다시 열지 않는다."""
        self.finalized_source()
        end=self.election['vote_end']+3600
        with self.assertRaises(ValueError):
            extend_voting(self.db,self.election['cycle_key'],end,end+300,999,self.election['vote_start'])

    def test_discovered_roles_fill_only_empty_settings(self):
        """발견한 ID는 빈 값만 채우며 사용자가 지정한 역할을 덮어쓰지 않는다."""
        self.config['roles']['president']=''
        public={'ELECTION_PRESIDENT_ROLE_ID':'21','ELECTION_VICE_PRESIDENT_ROLE_ID':'22','ELECTION_GOVERNOR_ROLE_1_ID':'31'}
        result=with_public_roles(self.config,public)
        self.assertEqual(result['roles']['president'],'21')
        self.assertEqual(result['roles']['vice_president'],'12')
        self.assertEqual(result['roles']['governors']['1'],'31')
        self.assertEqual(self.config['roles']['president'],'')

    def test_discovery_excludes_vice_from_president_contains_match(self):
        """포함 검색을 유지하면서 부통령 역할을 대통령으로 오인하지 않는다."""
        rule=dict(kind='role',keywords=['president'],exclude_keywords=['vicepresident'])
        self.assertEqual(rule_score(dict(kind='role',name='vice-president'),rule),0)
        self.assertGreater(rule_score(dict(kind='role',name='👑 President 역할'),rule),0)
