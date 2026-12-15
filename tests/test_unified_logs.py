"""운영 DB·토큰·Discord 접속 없이 영구 로그와 개인 열람을 검사한다."""

import asyncio
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import discord
from util.audit_logs import migrate_audit_logs,enqueue_audit,redact_content,mark_command_failure
from util.log_store import migrate_logs,append,LogReader,import_legacy,prune_bodies,BITS
from util.log_sources import install_sources,import_current
from util.log_browser import LogView,LogButton
from util.events import EventService,migrate_events
from util.reform_schema import MIGRATIONS


def memory_db():
    """로그와 관련 업무 상태만 존재하는 메모리 DB를 만든다."""
    db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
    db.executescript('''CREATE TABLE admin_logs(id INTEGER PRIMARY KEY,admin_id INTEGER,target_id INTEGER,action TEXT,details TEXT,created_at INTEGER);
        CREATE TABLE moderation_logs(id INTEGER PRIMARY KEY,action_id INTEGER,event TEXT,result TEXT,detail TEXT,actor_id INTEGER,created_at INTEGER);
        CREATE TABLE moderation_actions(id INTEGER PRIMARY KEY,user_id INTEGER,executor_id INTEGER,channel_id INTEGER,reason TEXT,punishment_type TEXT,punishment_id INTEGER);
        CREATE TABLE citizens(user_id INTEGER PRIMARY KEY);
        CREATE TABLE punishments(id INTEGER PRIMARY KEY,user_id INTEGER,admin_id INTEGER,punishment_type TEXT,reason TEXT,created_at INTEGER);
    ''')
    migrate_audit_logs(db);migrate_logs(db);migrate_events(db)
    names=('nexus_president_elections','nexus_president_candidates','nexus_president_transitions','nexus_president_terms','nexus_president_votes')
    with db:
        for sql in MIGRATIONS[0][2]:
            if any(sql.startswith('CREATE TABLE '+name+'(') for name in names):db.execute(sql)
    install_sources(db)
    return db


class LogStoreTests(unittest.TestCase):
    """영구 저장·중복 제거·보관 기간·스냅샷 안정성을 확인한다."""

    def setUp(self):
        """재산 정보가 없는 테스트 DB만 준비한다."""
        self.db=memory_db();self.now=int(time.time())

    def tearDown(self):
        """메모리 DB를 닫는다."""
        self.db.close()

    def add(self,key,kinds=('message',),at=None,**values):
        """테스트 사건을 독립 트랜잭션에 추가한다."""
        with self.db:return append(self.db.cursor(),key,kinds,'테스트 사건',at=at or self.now,**values)

    def test_multi_category_is_one_event_and_snapshot_stays_fixed(self):
        """메시지·파일 사건은 한 건이며 신규 삽입은 기존 페이지를 밀어내지 않는다."""
        for index in range(12):self.add(str(index),at=self.now+index)
        self.add('file',('message','file'),at=self.now+13)
        self.assertFalse(self.add('file',('file',)))
        reader=LogReader(self.db,['message','file'])
        before=reader.page(1)
        self.assertEqual(before[2:],(3,13))
        self.add('new',at=self.now+99)
        self.assertEqual(reader.page(1),before)
        reader.refresh();self.assertEqual(reader.count(),14)
        self.assertEqual(LogReader(self.db,['all']).count(),14)
        self.assertEqual(LogReader(self.db,['file']).count(),1)

    def test_sensitive_fields_and_body_retention(self):
        """본문·중첩 비밀값은 가리고 기간 만료 후에도 사건 메타데이터는 유지한다."""
        self.add('private',body={'content':'안내 TOKEN=hide-me'},details={'password':'secret','중첩':{'authorization':'Bearer hidden'}},result='성공')
        row=dict(self.db.execute('SELECT * FROM system_log_entries').fetchone())
        text=json.dumps(row,ensure_ascii=False)
        self.assertNotIn('hide-me',text);self.assertNotIn('secret',text)
        with patch('util.log_store.settings',return_value={'message_content_retention_days':0,'message_content_max_chars':1000}):
            prune_bodies(self.db,self.now+1)
        row=self.db.execute('SELECT body,result FROM system_log_entries').fetchone()
        self.assertEqual(row['body'],'{}');self.assertEqual(row['result'],'성공')
        self.assertNotIn('abcd',redact_content('"password": "abcd"'))
        self.assertNotIn('abcd',redact_content('비밀번호: abcd'))

    def test_command_vote_choices_are_not_stored(self):
        """비밀투표의 선택 내용은 명령 인자에서 제거한다."""
        with self.db:
            enqueue_audit(self.db.cursor(),'command:1:result','command',dict(command='선거 투표',arguments='후보: HIDDEN-VOTE',user_id=1,phase='completed',at=self.now))
        text=self.db.execute('SELECT details FROM system_log_entries').fetchone()[0]
        self.assertNotIn('HIDDEN-VOTE',text)

    def test_handled_command_errors_are_failed_but_buttons_are_not_logged(self):
        """내부에서 안내한 명령 오류도 실패로 남기며 버튼 오류는 명령 로그를 늘리지 않는다."""
        interaction=NS(type=discord.InteractionType.application_command,extras={})
        mark_command_failure(interaction,ValueError('검사 오류'))
        self.assertEqual(interaction.extras['audit_result'],'failed')
        self.assertEqual(interaction.extras['audit_error_type'],'ValueError')
        button=NS(type=discord.InteractionType.component,extras={})
        mark_command_failure(button,ValueError('버튼 오류'))
        self.assertEqual(button.extras,{})

    def test_existing_log_import_is_restart_safe_and_preserves_originals(self):
        """이관을 반복해도 중복되지 않고 원본 및 처벌 기록을 유지한다."""
        with self.db:
            self.db.execute('INSERT INTO admin_logs VALUES (1,7,NULL,?,?,?)',('설정 변경','이름 변경',self.now))
            self.db.execute('INSERT INTO moderation_logs VALUES (1,NULL,?,?,?,?,?)',('처벌 취소','success','취소됨',7,self.now))
            self.db.execute('INSERT INTO punishments VALUES (1,2,7,?,?,?)',('warn','기존 경고',self.now))
        import_legacy(self.db);count=LogReader(self.db,['all']).count();import_legacy(self.db)
        self.assertEqual(LogReader(self.db,['all']).count(),count)
        self.assertEqual(count,3)
        self.assertEqual(self.db.execute('SELECT count(*) FROM punishments').fetchone()[0],1)

    def test_event_lifecycle_and_participation_are_durable(self):
        """생성·수정·참가·취소·종료가 실제 업무 트랜잭션에 함께 기록된다."""
        service=EventService(self.db)
        values=dict(title='시민 행사',description='설명',reward_type='Nex',reward_name='10',deadline=self.now+100)
        event=service.create(7,9,99,'create',values,self.now)
        service.edit(event['id'],7,event['revision'],dict(values,title='수정된 행사'),self.now+1)
        service.join_or_confirm(event['id'],2,9,self.now+2)
        revision=self.db.execute('SELECT revision FROM irregular_event_members').fetchone()[0]
        service.withdraw(event['id'],2,revision,self.now+3)
        service.pending(9,self.now+200)
        titles=[row[0] for row in self.db.execute('SELECT title FROM system_log_entries')]
        for title in ('이벤트 생성','이벤트 수정','이벤트 참가','이벤트 참가 취소','이벤트 접수 종료'):self.assertIn(title,titles)
        before=LogReader(self.db,['all']).count();import_current(self.db)
        self.assertEqual(LogReader(self.db,['all']).count(),before)

    def test_election_logs_never_read_individual_ballots(self):
        """후보·단계·집계·임기만 기록하며 투표자별 선택은 저장하지 않는다."""
        with self.db:
            self.db.execute("INSERT INTO nexus_president_elections(id,phase,starts_at,ends_at,schedule_json,policy_json,created_at) VALUES ('e','REGISTRATION',1,2,'{}','{}',?)",(self.now,))
            self.db.execute("INSERT INTO nexus_president_candidates VALUES ('c','e',2,1,'REGISTERED','소개','공약','문구',1000,?)",(self.now,))
            self.db.execute("INSERT INTO nexus_president_votes VALUES ('e',3,'c',1,?)",(self.now,))
            self.db.execute("UPDATE nexus_president_elections SET phase='RESULT',active=0,outcome='elected',result_json=?,revision=2 WHERE id='e'",
                (json.dumps(dict(valid=1,turnout=100,counts={'c':1},winner='c')),))
        import_current(self.db)
        text=' '.join(row[0] for row in self.db.execute('SELECT details FROM system_log_entries'))
        self.assertIn('득표 집계',text)
        self.assertNotIn('voter_id',text);self.assertNotIn('support',text)
        self.assertFalse(self.db.execute("SELECT 1 FROM system_log_entries WHERE actor_id='3'").fetchone())


class LogUITests(unittest.IsolatedAsyncioTestCase):
    """권한·페이지 이동·종료 및 채널 전송 제거를 가짜 Discord로 확인한다."""

    async def asyncSetUp(self):
        """운영 DB 모듈 대신 메모리 연결을 주입해 Cog를 로드한다."""
        self.db=memory_db()
        spec=importlib.util.spec_from_file_location('unified_audit_fixture',Path(__file__).resolve().parents[1]/'cogs/audit_logs.py')
        self.module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{'util.db_setup':NS(db=self.db),'cogs.moderation':NS(api_error=lambda error:str(error))}):spec.loader.exec_module(self.module)
        self.guild=NS(id=9,fetch_member=AsyncMock())
        self.bot=NS(target_guild=NS(id=9),public_config={},http=NS(token='FAKE_TOKEN'),get_channel=Mock(),fetch_channel=AsyncMock(),user=NS(id=90))
        self.cog=self.module.AuditLogs(self.bot)
        self.cog.require_admin=AsyncMock()
        for index in range(12):
            with self.db:append(self.db.cursor(),str(index),['message'],'메시지 전송',at=int(time.time())+index,body={'content':'본문'})
        self.panel=LogView(self.cog,7,['all']);self.cog.views.add(self.panel)
        self.interaction=NS(user=NS(id=7),guild=self.guild,guild_id=9,response=NS(defer=AsyncMock(),send_message=AsyncMock()),
            edit_original_response=AsyncMock(),followup=NS(send=AsyncMock()))

    async def asyncTearDown(self):
        """View와 메모리 DB만 정리한다."""
        self.panel.stop();self.db.close()

    async def test_five_rows_page_directions_and_same_message(self):
        """이전은 오래된 방향이며 처음으로는 가장 오래된 페이지로 간다."""
        embed=self.panel.render();self.assertEqual(len(embed.fields),5)
        self.assertLess(len(embed),6000)
        await next(item for item in self.panel.children if isinstance(item,LogButton) and item.action=='oldest').callback(self.interaction)
        self.assertEqual(self.panel.index,2)
        self.assertEqual(len(self.interaction.edit_original_response.call_args.kwargs['embed'].fields),2)
        self.assertTrue(next(item for item in self.panel.children if isinstance(item,LogButton) and item.action=='older').disabled)
        await next(item for item in self.panel.children if isinstance(item,LogButton) and item.action=='latest').callback(self.interaction)
        self.assertEqual(self.panel.index,0)
        self.assertFalse(self.cog.bot.fetch_channel.called)

    async def test_revocation_hides_log_and_old_callbacks_cannot_restore_it(self):
        """권한 상실 뒤 늦게 실행된 콜백도 로그 본문을 다시 노출하지 않는다."""
        self.panel.render();self.panel.message=NS(edit=AsyncMock())
        await self.panel.revoke();await self.panel.update(self.interaction)
        self.assertIsNone(self.panel.message.edit.call_args.kwargs['embed'])
        self.assertIsNone(self.interaction.edit_original_response.call_args.kwargs['embed'])
        self.assertTrue(all(item.disabled for item in self.panel.children))

    async def test_only_owner_and_fresh_admin_can_operate(self):
        """타인 조작과 관리자 권한을 잃은 사용자를 차단한다."""
        self.panel.render();self.interaction.user.id=8
        self.assertFalse(await self.panel.interaction_check(self.interaction))
        self.cog.require_admin.assert_not_awaited()
        self.interaction.user.id=7;self.cog.require_admin.side_effect=ValueError('권한 없음')
        self.assertFalse(await self.panel.interaction_check(self.interaction))
        self.assertIsNone(self.interaction.edit_original_response.call_args.kwargs['embed'])

    async def test_exit_and_no_automatic_channel_delivery(self):
        """종료는 모든 버튼을 비활성화하며 기존 대기열도 채널로 보내지 않는다."""
        self.panel.render()
        await next(item for item in self.panel.children if isinstance(item,LogButton) and item.action=='exit').callback(self.interaction)
        self.assertTrue(all(item.disabled for item in self.panel.children))
        await self.cog.flush()
        self.bot.get_channel.assert_not_called();self.bot.fetch_channel.assert_not_awaited()

    async def test_message_file_delete_and_voice_server_collection(self):
        """첨부 메시지를 한 사건으로 저장하고 삭제·음성·서버 변경도 수집한다."""
        author=NS(id=2,bot=False,display_name='시민',display_avatar=NS(url='https://example.invalid/avatar'))
        message=NS(id=123,guild=self.guild,channel=NS(id=99),author=author,content='안녕하세요',webhook_id=None,
            created_at=NS(timestamp=lambda:time.time()),attachments=[NS(id=5,filename='example.png',size=2048,content_type='image/png')])
        with patch.object(self.module,'remember_message_author'):
            await self.cog.on_message(message)
        row=self.db.execute("SELECT * FROM system_log_entries WHERE event_key='message:123:create'").fetchone()
        self.assertEqual(row['categories'],BITS['message']|BITS['file'])
        self.assertIn('2048',row['details']);self.assertNotIn('image_url',row['details'])
        self.cog.record_delete(9,99,123)
        before=NS(channel=None,mute=False,deaf=False)
        after=NS(channel=NS(id=100),mute=True,deaf=False)
        await self.cog.on_voice_state_update(NS(id=2,guild=self.guild),before,after)
        self.assertTrue(self.db.execute('SELECT 1 FROM system_log_entries WHERE categories=?',(BITS['voice'],)).fetchone())

    async def test_official_command_has_required_eight_choices(self):
        """필수 종류 인자 하나와 여덟 선택지만 등록한다."""
        command=self.cog.logs
        self.assertEqual(command.name,'로그')
        self.assertTrue(command.parameters[0].required)
        self.assertEqual(len(command.parameters[0].choices),8)
        self.assertEqual(command.parameters[0].display_name,'종류')

    async def test_unknown_edit_and_bulk_delete_do_not_fetch_messages(self):
        """캐시 밖 수정과 일괄 삭제를 API 조회 없이 기록하고 첨부 정보를 유지한다."""
        edited=NS(guild_id=9,channel_id=99,message_id=501,cached_message=None,
            data={'content':'수정된 내용','edited_timestamp':'2026-12-16T01:00:00+00:00',
                  'attachments':[{'id':'6','filename':'document.txt','size':10}]})
        await self.cog.on_raw_message_edit(edited)
        await self.cog.on_raw_message_edit(edited)
        self.assertEqual(self.db.execute("SELECT count(*) FROM system_log_entries WHERE event_key LIKE 'message:501:edit:%'").fetchone()[0],1)
        payload=NS(guild_id=9,channel_id=99,message_ids={501,502},cached_messages=[])
        await self.cog.on_raw_bulk_message_delete(payload)
        entry=self.db.execute("SELECT * FROM system_log_entries WHERE title='메시지 일괄 삭제'").fetchone()
        self.assertEqual(json.loads(entry['details'])['삭제 수'],2)
        self.bot.fetch_channel.assert_not_awaited()

    async def test_admin_permission_is_checked_using_fresh_member(self):
        """권한 판정에 클릭 객체의 오래된 역할 대신 최신 멤버 조회 결과를 사용한다."""
        fresh=NS(bot=False,guild_permissions=NS(administrator=True))
        self.guild.fetch_member.return_value=fresh
        await self.module.AuditLogs.require_admin(self.cog,self.interaction)
        self.guild.fetch_member.assert_awaited_once_with(7)
        fresh.guild_permissions.administrator=False
        fresh.guild=NS(owner_id=99);fresh.id=7;fresh.roles=[]
        with self.assertRaises(ValueError):await self.module.AuditLogs.require_admin(self.cog,self.interaction)

    async def test_select_union_refresh_and_empty_kind(self):
        """다중 선택·종합 정규화·빈 종류·명시적 새로고침을 확인한다."""
        self.panel.render()
        menu=next(item for item in self.panel.children if isinstance(item,discord.ui.Select))
        menu._values=['message','file']
        await menu.callback(self.interaction)
        self.assertEqual(set(self.panel.reader.kinds),{'message','file'})
        previous=self.panel.reader.count()
        with self.db:append(self.db.cursor(),'extra',['file'],'첨부파일 기록',at=int(time.time())+100)
        self.assertEqual(self.panel.reader.count(),previous)
        await next(item for item in self.panel.children if isinstance(item,LogButton) and item.action=='refresh').callback(self.interaction)
        self.assertEqual(self.panel.reader.count(),previous+1)
        self.panel.reader.kinds=['voice']
        self.assertIn('존재하지 않습니다',self.panel.render().description)
        self.panel.show_select=True;self.panel.render()
        menu=next(item for item in self.panel.children if isinstance(item,discord.ui.Select))
        menu._values=['all','voice'];await menu.callback(self.interaction)
        self.assertEqual(self.panel.reader.kinds,['all'])
