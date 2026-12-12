"""관리 이벤트 참가·취소 확인·수정·기한 복구를 메모리 DB로 검사한다."""

import sqlite3
import unittest

from util.events import EventService,event_values,migrate_events


class EventTests(unittest.TestCase):
    """운영 채널·DB·토큰 없이 이벤트 원장만 검사한다."""

    def setUp(self):
        """이벤트와 관리자 감사 테이블을 임시 DB에 준비한다."""
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        self.db.execute('CREATE TABLE admin_logs(id INTEGER PRIMARY KEY,admin_id INTEGER,target_id INTEGER,action TEXT,details TEXT,created_at INTEGER)')
        migrate_events(self.db);self.service=EventService(self.db)
        self.values=dict(title='테스트 행사',description='행사 설명',reward_type='역할',reward_name='참가 기념',deadline=1000)
        self.row=self.service.create(99,11,22,'create',self.values,now=100)

    def tearDown(self):
        """임시 DB를 닫는다."""
        self.db.close()

    def test_duplicate_create(self):
        """같은 생성 요청은 게시용 이벤트를 중복 생성하지 않는다."""
        self.assertEqual(self.service.create(99,11,22,'create',self.values,now=101)['id'],self.row['id'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM irregular_events').fetchone()[0],1)

    def test_join_confirm_withdraw_and_stale_confirm(self):
        """다시 누를 때 즉시 탈퇴하지 않고 확인 후에만 취소한다."""
        ident=self.row['id']
        self.assertEqual(self.service.join_or_confirm(ident,1,11,101),(True,None))
        joined,revision=self.service.join_or_confirm(ident,1,11,102)
        self.assertFalse(joined);self.assertEqual(self.service.get(ident)['participants'],1)
        self.service.withdraw(ident,1,revision,103)
        self.assertEqual(self.service.get(ident)['participants'],0)
        self.service.join_or_confirm(ident,1,11,104)
        with self.assertRaises(ValueError):self.service.withdraw(ident,1,revision,105)
        self.assertEqual(self.service.get(ident)['participants'],1)

    def test_deadline_and_cross_guild(self):
        """다른 서버 참가와 기한 정각 이후 참가를 거부한다."""
        for guild,now in [(12,101),(11,1000)]:
            with self.assertRaises(ValueError):self.service.join_or_confirm(self.row['id'],1,guild,now)
        self.service.pending(11,1000)
        self.assertEqual(self.service.get(self.row['id'])['status'],'CLOSED')

    def test_edit_does_not_conflict_with_join(self):
        """참가 인원 증가와 관리자 본문 수정이 서로의 내용을 지우지 않는다."""
        ident=self.row['id'];self.service.join_or_confirm(ident,1,11,101)
        result=self.service.edit(ident,99,self.row['revision'],dict(self.values,title='수정 제목'),102)
        self.assertEqual((result['title'],result['participants']),('수정 제목',1))
        with self.assertRaises(ValueError):self.service.edit(ident,99,self.row['revision'],self.values,103)

    def test_delete_preserves_members(self):
        """삭제 처리 이후 참가를 막고 기존 참가 기록을 보관한다."""
        ident=self.row['id'];self.service.join_or_confirm(ident,1,11,101)
        self.service.delete(ident,99,self.row['revision'])
        with self.assertRaises(ValueError):self.service.join_or_confirm(ident,2,11,102)
        self.assertEqual(self.service.get(ident)['participants'],1)

    def test_kst_deadline_validation(self):
        """한국 시간 기한을 UTC 정수로 저장하고 잘못된 날짜는 거부한다."""
        result=event_values('제목','설명','Nex','100 Nex','2026-12-25 22:00',now=100)
        from datetime import datetime
        from util.national_calendar import KST
        self.assertEqual(datetime.fromtimestamp(result['deadline'],KST).hour,22)
        for deadline in ['잘못된 기한','2026-02-30 22:00']:
            with self.assertRaises(ValueError):event_values('제목','설명','Nex','100',deadline,now=100)

    def prepare_economy(self):
        """실제 자금 이동 유틸리티에 필요한 최소 원장을 메모리에 만든다."""
        self.db.executescript('''CREATE TABLE citizens(user_id INTEGER PRIMARY KEY,balance INTEGER);
            INSERT INTO citizens VALUES (1,0),(2,0);
            CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE transactions(id INTEGER PRIMARY KEY,sender_id,receiver_id,amount,tax,transaction_type,description,
                created_at,source_account,destination_account,effective_at,request_key TEXT UNIQUE);''')

    def test_closed_backfill_and_exactly_once(self):
        """이미 종료된 행사를 복구하고 재시작·중복 요청에서도 실제 Nex를 한 번 지급한다."""
        self.prepare_economy();ident=self.row['id']
        self.service.join_or_confirm(ident,1,11,101)
        self.service.join_or_confirm(ident,2,11,101)
        _,revision=self.service.join_or_confirm(ident,2,11,102)
        self.service.withdraw(ident,2,revision,103)
        self.service.pending(11,1000)
        self.db.execute('UPDATE irregular_events SET dirty=0');self.db.commit()
        service=EventService(self.db)
        self.assertEqual(service.reward_due(11,1001),[ident])
        plan=service.prepare_rewards(ident,dict(kind='nex',amount=100))
        self.assertEqual(service.prepare_rewards(ident,dict(kind='nex',amount=999)),plan)
        self.assertTrue(service.pay(ident,1,plan,1002))
        self.assertFalse(EventService(self.db).pay(ident,1,plan,1003))
        service.finish_rewards(ident)
        self.assertEqual([r[0] for r in self.db.execute('SELECT balance FROM citizens ORDER BY user_id')],[100,0])
        self.assertEqual(self.db.execute('SELECT count(*) FROM transactions').fetchone()[0],1)
        self.assertEqual(service.get(ident)['reward_status'],'COMPLETE')
        self.assertEqual(service.reward_due(11,2000),[])
        with self.assertRaises(ValueError):service.edit(ident,99,service.get(ident)['revision'],dict(self.values,deadline=5000),1004)

    def test_failed_payment_rolls_back_and_retries(self):
        """계좌가 없을 때 완료 기록을 남기지 않고 계좌 복구 후 나머지만 지급한다."""
        self.prepare_economy();ident=self.row['id']
        for user in (1,3):self.service.join_or_confirm(ident,user,11,101)
        self.service.pending(11,1000)
        plan=self.service.prepare_rewards(ident,dict(kind='nex',amount=100))
        self.service.pay(ident,1,plan,1001)
        with self.assertRaises(ValueError):self.service.pay(ident,3,plan,1001)
        self.service.reward_error(ident,'계좌 확인 필요',1001,3)
        self.service.finish_rewards(ident)
        self.assertEqual(self.service.get(ident)['reward_paid'],1)
        self.assertEqual(self.service.get(ident)['reward_status'],'PENDING')
        with self.assertRaises(ValueError):self.service.delete(ident,99,self.service.get(ident)['revision'])
        self.db.execute('INSERT INTO citizens VALUES (3,0)');self.db.commit()
        self.service.pay(ident,3,plan,1100);self.service.finish_rewards(ident)
        self.assertEqual(self.service.get(ident)['reward_paid'],2)

    def test_empty_event_and_invalid_reward(self):
        """참가자가 없는 이벤트와 잘못된 보상 설정의 수정 경로를 확인한다."""
        from util.event_rewards import resolve_reward
        for name in ('0','-1','100 또는 200','1000000000001','1,000','100 Nex','100 넥스','１00'):
            with self.assertRaises(ValueError):resolve_reward(self.db,dict(reward_type='Nex',reward_name=name),None,None)
        self.assertEqual(resolve_reward(self.db,dict(reward_type='Nex',reward_name='1000'),None,None)['amount'],1000)
        ident=self.row['id'];self.service.pending(11,1000)
        self.service.reward_error(ident,'보상 확인',1001)
        self.assertEqual(self.service.get(ident)['reward_status'],'ERROR')
        self.service.edit(ident,99,self.service.get(ident)['revision'],dict(self.values,deadline=3000),1002)
        self.service.pending(11,3000)
        self.service.prepare_rewards(ident,dict(kind='nex',amount=100));self.service.finish_rewards(ident)
        self.assertEqual(self.service.get(ident)['reward_status'],'COMPLETE')

    def test_inventory_reward_once(self):
        """기존 인벤토리 지급 함수를 통해 아이템과 지급 기록을 함께 확정한다."""
        import json
        from util.content import ContentService
        from util.content_schema import STATEMENTS
        from util.event_rewards import resolve_reward
        self.prepare_economy()
        for sql in STATEMENTS:self.db.execute(sql)
        self.db.execute('INSERT INTO content_items VALUES (?,?,1)',('medal',json.dumps(dict(name='기념 배지',type='badge',stackable=False))))
        self.db.commit()
        plan=resolve_reward(self.db,dict(reward_type='아이템',reward_name='기념 배지'),None,None)
        ident=self.row['id'];self.service.join_or_confirm(ident,1,11,101);self.service.pending(11,1000)
        self.service.prepare_rewards(ident,plan)
        self.service.pay(ident,1,plan,1001,ContentService(self.db))
        self.assertFalse(self.service.pay(ident,1,plan,1002,ContentService(self.db)))
        self.assertEqual(self.db.execute('SELECT quantity FROM citizen_items').fetchone()[0],1)

    def test_new_title_creation_and_restart_preservation(self):
        """새 칭호를 정산 시 한 번 생성하고 정의 동기화·재시작 후에도 재사용한다."""
        import json
        from util.content import ContentService
        from util.content_schema import STATEMENTS
        from util.event_rewards import resolve_reward
        self.prepare_economy()
        for sql in STATEMENTS:self.db.execute(sql)
        self.db.commit()
        values=dict(reward_type='칭호',reward_name='겨울 축제의 주인공')
        plan=resolve_reward(self.db,values,None,None)
        self.assertEqual(self.db.execute('SELECT count(*) FROM content_items').fetchone()[0],0)
        ident=self.row['id'];self.service.join_or_confirm(ident,1,11,101);self.service.pending(11,1000)
        self.service.prepare_rewards(ident,plan)
        content=ContentService(self.db)
        self.service.pay(ident,1,plan,1001,content)
        content.sync_definitions()
        title=json.loads(self.db.execute('SELECT definition FROM content_items WHERE id=? AND active=1',(plan['item'],)).fetchone()[0])
        self.assertEqual(title['name'],values['reward_name'])
        self.assertEqual(title['type'],'title')
        self.assertFalse(title['tradable'])
        self.assertEqual(resolve_reward(self.db,values,None,None),dict(kind='item',item=plan['item']))
        second=self.service.create(99,11,22,'second',dict(self.values,deadline=2000),1002)['id']
        self.service.join_or_confirm(second,1,11,1003);self.service.pending(11,2000)
        second_plan=resolve_reward(self.db,values,None,None)
        self.service.prepare_rewards(second,second_plan);self.service.pay(second,1,second_plan,2001,content)
        self.assertEqual(self.db.execute('SELECT quantity FROM citizen_items WHERE item_id=?',(plan['item'],)).fetchone()[0],1)

    def test_existing_title_and_role_id_only(self):
        """기존 칭호는 재사용하고 역할 이름·멘션은 숫자 ID로 오인하지 않는다."""
        import json
        from unittest.mock import Mock
        from util.content_schema import STATEMENTS
        from util.event_rewards import resolve_reward
        for sql in STATEMENTS:self.db.execute(sql)
        self.db.execute('INSERT INTO content_items VALUES (?,?,1)',('existing-title',json.dumps(dict(name='기존 칭호',type='title'))))
        self.db.commit()
        self.assertEqual(resolve_reward(self.db,dict(reward_type='칭호',reward_name='기존 칭호'),None,None),dict(kind='item',item='existing-title'))
        roles=Mock();guild=Mock()
        for name in ('기념 역할','<@&1579498752291635340>','1,234','-1'):
            with self.assertRaises(ValueError):resolve_reward(self.db,dict(reward_type='역할',reward_name=name),guild,roles)
        roles.sale_role.assert_not_called()
        self.assertEqual(resolve_reward(self.db,dict(reward_type='역할',reward_name='1579498752291635340'),guild,roles)['role_id'],1579498752291635340)
        roles.sale_role.assert_called_once_with(guild,1579498752291635340)


if __name__=='__main__':
    unittest.main()
