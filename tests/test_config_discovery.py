"""공개 설정 자동 탐색·파일 보존·기능 시작 순서를 가짜 서버로 검사한다."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import importlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,Mock,patch

import test_basics as fixture
from util.config_discovery import snapshot_guild,plan_discovery,reconcile_file,auto_configure,normalized,startup_file_lock


def tearDownModule():
    """실제 DB 대신 사용한 템플릿과 임시 작업 폴더를 정리한다."""
    fixture.tearDownModule()


def channel(ident,name,kind='text'):
    """네트워크 없는 채널 캐시 객체를 만든다."""
    return SimpleNamespace(id=ident,name=name,type=SimpleNamespace(name=kind),category=None)


def role(ident,name,managed=False,default=False):
    """자동 연결해서는 안 되는 연동/기본 역할도 구별하는 가짜 역할이다."""
    return SimpleNamespace(id=ident,name=name,managed=managed,is_default=lambda:default)


class DiscoveryTests(unittest.TestCase):
    """별도 임시 config.json에만 쓰고 기존 ID와 키워드 범위를 검증한다."""

    def setUp(self):
        """두 지역과 분류되지 않은 채널·역할이 있는 서버를 준비한다."""
        self.folder=tempfile.TemporaryDirectory()
        self.path=Path(self.folder.name)/'config.json'
        first=SimpleNamespace(id=10,name='01ㅣNexus',channels=[channel(11,'🏛️ㅣ국영지역상점'),channel(12,'터미널')])
        second=SimpleNamespace(id=20,name='04ㅣLumière',channels=[channel(21,'🏛️ㅣ국영지역상점'),channel(22,'터미널')])
        self.guild=SimpleNamespace(id=99,categories=[first,second],channels=[channel(30,'총인구 5명','voice')],
            roles=[role(40,'시민'),role(41,'관리자'),role(42,'총관리자'),role(43,'시민',managed=True),role(99,'everyone',default=True)])
        self.snapshot=snapshot_guild(self.guild)
        self.rules=[dict(key='STATE_SHOP_CHANNEL_1_ID',kind='text',keywords=['상점','국영지역상점'],categories=['Nexus'],exclusive_group='shops'),
            dict(key='STATE_SHOP_CHANNEL_4_ID',kind='text',keywords=['상점','국영지역상점'],categories=['Lumiere'],exclusive_group='shops'),
            dict(key='CITIZEN_ROLE_ID',kind='role',keywords=['시민']),dict(key='TICKET_ADMIN_ROLE_IDS',kind='roles',keywords=['관리자','총관리자']),
            dict(key='POPULATION_TOTAL_CHANNEL_ID',kind='voice',keywords=['총인구'])]
        self.values=dict(NEXUS_GUILD_ID='99',AUTO_CONFIG_ENABLED='true',AUTO_CONFIG_RULES_PATH='discovery.json',
            STATE_SHOP_CHANNEL_1_ID='',STATE_SHOP_CHANNEL_4_ID='',CITIZEN_ROLE_ID='',TICKET_ADMIN_ROLE_IDS=[],POPULATION_TOTAL_CHANNEL_ID='',OTHER='keep')
        self.write()

    def tearDown(self):
        """임시 공개 설정과 보고서만 정리한다."""
        self.folder.cleanup()

    def write(self):
        """검사 전용 설정과 키워드 규칙 파일을 저장한다."""
        self.path.write_text(json.dumps(self.values,ensure_ascii=False),encoding='utf-8')
        (self.path.parent/'discovery.json').write_text(json.dumps({'rules':self.rules},ensure_ascii=False),encoding='utf-8')

    def test_categories_channels_roles_and_normalization(self):
        """카테고리별 채널과 역할을 구별하며 악센트·이모지·구분자를 정규화한다."""
        result,issues=plan_discovery(self.snapshot,self.values,self.rules)
        self.assertEqual(result['STATE_SHOP_CHANNEL_1_ID'],'11')
        self.assertEqual(result['STATE_SHOP_CHANNEL_4_ID'],'21')
        self.assertEqual(result['CITIZEN_ROLE_ID'],'40')
        self.assertEqual(result['TICKET_ADMIN_ROLE_IDS'],['41','42'])
        self.assertEqual(result['POPULATION_TOTAL_CHANNEL_ID'],'30')
        self.assertEqual(issues,[])
        self.assertEqual(normalized('👤ㅣ시민'),normalized('시민'))
        self.assertEqual(normalized('Lumière'),normalized('lumiere'))

    def test_existing_wrong_ids_and_names_are_reported_not_replaced(self):
        """없는 ID·다른 종류·다른 지역 이름은 경고하며 명시한 값을 유지한다."""
        self.values.update(CITIZEN_ROLE_ID='123456',POPULATION_TOTAL_CHANNEL_ID='11',STATE_SHOP_CHANNEL_1_ID='21')
        changes,issues=plan_discovery(self.snapshot,self.values,self.rules)
        self.assertNotIn('CITIZEN_ROLE_ID',changes)
        self.assertNotIn('POPULATION_TOTAL_CHANNEL_ID',changes)
        self.assertNotIn('STATE_SHOP_CHANNEL_1_ID',changes)
        self.assertTrue({'missing_id','wrong_type','name_mismatch'}<={item['status'] for item in issues})

    def test_ambiguous_and_missing_candidates_are_not_chosen(self):
        """같은 지역에 같은 이름이 둘 있거나 대상이 없으면 추측하지 않는다."""
        self.snapshot['channels'][13]=dict(self.snapshot['channels'][11],id=13)
        self.snapshot['roles'].pop(40)
        changes,issues=plan_discovery(self.snapshot,self.values,self.rules)
        self.assertNotIn('STATE_SHOP_CHANNEL_1_ID',changes)
        self.assertNotIn('CITIZEN_ROLE_ID',changes)
        self.assertTrue({'ambiguous','not_found'}<={item['status'] for item in issues})

    def test_exact_match_preferred_and_regional_duplicates_blocked(self):
        """완전 일치를 우선하고 다른 지역 설정과 같은 채널을 공유하지 않는다."""
        self.snapshot['channels'][13]=dict(self.snapshot['channels'][11],id=13,name='상점 안내')
        changes,_=plan_discovery(self.snapshot,self.values,self.rules)
        self.assertEqual(changes['STATE_SHOP_CHANNEL_1_ID'],'11')
        self.values['STATE_SHOP_CHANNEL_4_ID']='11'
        changes,issues=plan_discovery(self.snapshot,self.values,self.rules)
        self.assertNotIn('STATE_SHOP_CHANNEL_1_ID',changes)
        self.assertTrue(any(item['status']=='duplicate_binding' for item in issues))

    def test_keyword_in_channel_and_role_name_even_with_legacy_exact(self):
        """이름 앞뒤에 다른 글자가 있어도 포함된 키워드로 일치 처리한다."""
        from util.config_discovery import rule_score
        for kind in ('text','voice','role','category'):
            item=dict(kind=kind,name='안내시민전용',category_name='')
            rule=dict(kind=kind,keywords=['시민'],match='exact')
            self.assertGreater(rule_score(item,rule),0)
            item['name']='전혀다른이름'
            self.assertEqual(rule_score(item,rule),0)

    def test_unmapped_id_is_checked_and_zero_is_not_blank(self):
        """추가 ID 키도 존재 여부를 확인하며 명시한 잘못된 값은 자동 교체하지 않는다."""
        self.values['CUSTOM_CHANNEL_ID']='777'
        self.values['CITIZEN_ROLE_ID']='0'
        changes,issues=plan_discovery(self.snapshot,self.values,self.rules)
        self.assertNotIn('CITIZEN_ROLE_ID',changes)
        self.assertTrue({'CUSTOM_CHANNEL_ID','CITIZEN_ROLE_ID'}<={item['key'] for item in issues if item['status']=='missing_id'})

    def test_atomic_save_report_and_repeat(self):
        """빈 값만 저장하고 무관한 설정과 반복 기동에서 확정된 ID를 보존한다."""
        config,report=reconcile_file(self.snapshot,self.path)
        self.assertEqual(config['OTHER'],'keep')
        self.assertEqual(config['STATE_SHOP_CHANNEL_1_ID'],'11')
        self.assertEqual(len(report['filled']),5)
        again,report=reconcile_file(self.snapshot,self.path)
        self.assertEqual(again,config)
        self.assertEqual(report['filled'],{})
        self.assertTrue((self.path.parent/'data/config-discovery-report.json').is_file())

    def test_disabled_discovery_keeps_validation(self):
        """자동 입력을 꺼도 기존 ID의 잘못된 연결은 보고한다."""
        self.values.update(AUTO_CONFIG_ENABLED='false',CITIZEN_ROLE_ID='777')
        self.write()
        result,report=reconcile_file(self.snapshot,self.path)
        self.assertEqual(result['STATE_SHOP_CHANNEL_1_ID'],'')
        self.assertEqual(report['filled'],{})
        self.assertTrue(any(issue['status']=='missing_id' for issue in report['issues']))

    def test_wrong_guild_and_bad_rules_do_not_write(self):
        """다른 서버나 잘못된 규칙으로 공개 설정을 오염시키지 않는다."""
        original=self.path.read_bytes()
        with self.assertRaises(ValueError):
            reconcile_file(dict(self.snapshot,guild_id=100),self.path)
        self.assertEqual(self.path.read_bytes(),original)
        self.rules.append(self.rules[0].copy())
        self.write()
        original=self.path.read_bytes()
        with self.assertRaises(ValueError):
            reconcile_file(self.snapshot,self.path)
        self.assertEqual(self.path.read_bytes(),original)

    def test_two_process_style_writers_keep_complete_config(self):
        """동시 저장도 잠금 안에서 최신 파일을 읽어 변경을 잃지 않는다."""
        with ThreadPoolExecutor(max_workers=2) as executor:
            results=list(executor.map(lambda _:reconcile_file(self.snapshot,self.path),range(2)))
        final=json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(final['STATE_SHOP_CHANNEL_1_ID'],'11')
        self.assertEqual(final['CITIZEN_ROLE_ID'],'40')
        self.assertEqual(sum(len(report['filled']) for config,report in results),5)

    def test_async_wrapper_logs_mismatch(self):
        """실제 시작용 비동기 래퍼가 불일치 경고를 런처 로그에 남긴다."""
        self.values['CITIZEN_ROLE_ID']='777'
        self.write()
        with self.assertLogs('util.config_discovery',level='WARNING') as logs:
            result=asyncio.run(auto_configure(self.guild,self.path))
        self.assertEqual(result['CITIZEN_ROLE_ID'],'777')
        self.assertIn('CITIZEN_ROLE_ID','\n'.join(logs.output))


class StartupOrderTests(unittest.IsolatedAsyncioTestCase):
    """새 ID가 반영되기 전에 기능이 시작하지 않는지 확인한다."""

    async def test_nexus_initializes_after_discovery_only_once(self):
        """동시 READY에서도 자동 입력→실행 속성→Cog→작업자 순서를 한 번만 수행한다."""
        dotenv=SimpleNamespace(load_dotenv=lambda *args,**kwargs:False)
        with patch.dict('sys.modules',{'dotenv':dotenv}),patch('util.public_config.load_public_config',return_value={'NEXUS_GUILD_ID':'99'}):
            main=importlib.import_module('main')
        events=[]
        async def discovered(guild):
            """서버 캐시를 조사한 설정이 먼저 확정됨을 기록한다."""
            events.append('discovery')
            await asyncio.sleep(0)
            return {'STATE_SHOP_CHANNEL_1_ID':'11'}
        async def services():
            """기능 생성 시 이미 새 ID가 실행 설정에 반영되어 있어야 한다."""
            self.assertEqual(bot.public_config['STATE_SHOP_CHANNEL_1_ID'],'11')
            events.append('services')
        async def ready():
            """기능 작업자는 마지막에 시작함을 기록한다."""
            events.append('workers')
        bot=SimpleNamespace(_startup_lock=asyncio.Lock(),_startup_done=False,target_guild=SimpleNamespace(id=99),get_guild=Mock(return_value=SimpleNamespace(id=99)),
            public_config={},apply_public_settings=lambda:events.append('attributes'),load_services=services,extra_events={'on_ready':[ready]})
        with patch.dict(main.NexusBot.initialize_services.__globals__,{'auto_configure':discovered}):
            await asyncio.gather(main.NexusBot.initialize_services(bot),main.NexusBot.initialize_services(bot))
        self.assertEqual(events,['discovery','attributes','services','workers'])

    async def test_orbit_refreshes_new_room_ids_before_use(self):
        """독립 ORBIT도 공유 파일의 자동 발견된 생성 채널을 첫 접속 때 적용한다."""
        from orbit.bot import OrbitBot
        bot=SimpleNamespace(discovery_checked=False,config={},temp_channel_ids=set())
        with patch('orbit.bot.auto_configure',AsyncMock(return_value={'ORBIT_TEMP_VOICE_CHANNEL_1_ID':'500','ORBIT_TEMP_VOICE_CHANNEL_4_ID':'600'})) as discover:
            await OrbitBot.discover_startup_config(bot,SimpleNamespace(id=99))
            await OrbitBot.discover_startup_config(bot,SimpleNamespace(id=99))
        self.assertEqual(bot.temp_channel_ids,{500,600})
        discover.assert_awaited_once()

    async def test_real_cog_loading_uses_discovered_ids(self):
        """실제 Cog 로딩에서도 자동 발견 ID를 사용하고 명령 동기화 뒤 작업자를 시작한다."""
        dotenv=SimpleNamespace(load_dotenv=lambda *args,**kwargs:False)
        with patch.dict('sys.modules',{'dotenv':dotenv}),patch('util.public_config.load_public_config',return_value={'NEXUS_GUILD_ID':'99'}):
            main=importlib.import_module('main')
        found={'NEXUS_GUILD_ID':'99','RULES_CHANNEL_ID':'12','STATE_SHOP_CHANNEL_1_ID':'11','CITIZEN_ROLE_ID':'66'}
        with patch.dict(main.NexusBot.__init__.__globals__,{'PUBLIC_CONFIG':{'NEXUS_GUILD_ID':'99'},'auto_configure':AsyncMock(return_value=found)}):
            bot=main.NexusBot(99)
            async with bot:
                bot.get_guild=Mock(return_value=SimpleNamespace(id=99))
                bot.tree.sync=AsyncMock(return_value=[])
                original=bot.load_services
                callback=AsyncMock()
                async def load():
                    """전체 기능은 실제 생성하되 실제 반복 작업 시작만 가짜 콜백으로 대체한다."""
                    await original()
                    bot.extra_events['on_ready']=[callback]
                bot.load_services=load
                self.assertTrue(await bot.initialize_services())
                self.assertEqual(bot.rules_channel_id,12)
                self.assertEqual(bot.get_cog('StateShops').channels,{1:11})
                self.assertEqual(bot.citizen_role_id,66)
                self.assertEqual(bot.tree.sync.await_count,2)
                callback.assert_awaited_once()


class ChannelCreationTests(unittest.IsolatedAsyncioTestCase):
    """없는 채널의 생성·부모 권한 복사·동기화를 실제 서버 없이 확인한다."""

    async def asyncSetUp(self):
        """한 지역 상점만 없는 가짜 서버와 생성 API를 준비한다."""
        self.base=DiscoveryTests()
        self.base.setUp()
        self.guild=self.base.guild
        self.parent=self.guild.categories[0]
        self.parent.channels=[item for item in self.parent.channels if item.id!=11]
        self.parent.overwrites={'everyone':object()}
        self.parent.permissions_for=Mock(return_value=SimpleNamespace(manage_channels=True))
        self.guild.me=SimpleNamespace(id=999)
        self.base.rules[0]['create_name']='국영지역상점'
        self.base.values['AUTO_CONFIG_CREATE_CHANNELS']='true'
        self.base.write()
        self.created=[]
        async def create(name,**kwargs):
            """생성된 채널을 서버 캐시에 추가하고 원래 권한 사본을 보관한다."""
            item=channel(1000+len(self.created),name,'voice' if name=='음성방생성' else 'text')
            item.category=kwargs['category']
            item.edit=AsyncMock()
            self.created.append(item)
            kwargs['category'].channels.append(item)
            return item
        self.create=create
        self.guild.create_text_channel=AsyncMock(side_effect=create)
        self.guild.create_voice_channel=AsyncMock(side_effect=create)

    async def asyncTearDown(self):
        """검증용 설정·생성 기록을 정리한다."""
        self.base.tearDown()

    async def test_create_missing_channel_and_sync_permissions(self):
        """부모 권한을 생성 요청부터 복사하고 동기화 성공 뒤 새 ID를 저장한다."""
        result=await auto_configure(self.guild,self.base.path)
        self.assertEqual(result['STATE_SHOP_CHANNEL_1_ID'],'1000')
        args=self.guild.create_text_channel.call_args.kwargs
        self.assertIs(args['category'],self.parent)
        self.assertEqual(args['overwrites'],self.parent.overwrites)
        self.created[0].edit.assert_awaited_once_with(sync_permissions=True,reason='Nexus 자동 생성 채널의 카테고리 권한 동기화')
        await auto_configure(self.guild,self.base.path)
        self.guild.create_text_channel.assert_awaited_once()

    async def test_missing_or_ambiguous_category_does_not_create(self):
        """부모 카테고리를 특정할 수 없으면 권한을 추측하지 않고 보류한다."""
        self.guild.categories.append(SimpleNamespace(id=55,name='Nexus',channels=[]))
        result=await auto_configure(self.guild,self.base.path)
        self.assertEqual(result['STATE_SHOP_CHANNEL_1_ID'],'')
        self.guild.create_text_channel.assert_not_awaited()
        self.guild.categories=[]
        result=await auto_configure(self.guild,self.base.path)
        self.assertEqual(result['STATE_SHOP_CHANNEL_1_ID'],'')

    async def test_creation_disabled_or_missing_permission(self):
        """생성 스위치와 부모의 채널 관리 권한을 확인한다."""
        self.base.values['AUTO_CONFIG_CREATE_CHANNELS']='false'
        self.base.write()
        await auto_configure(self.guild,self.base.path)
        self.guild.create_text_channel.assert_not_awaited()
        self.base.values['AUTO_CONFIG_CREATE_CHANNELS']='true'
        self.base.write()
        self.parent.permissions_for.return_value.manage_channels=False
        await auto_configure(self.guild,self.base.path)
        self.guild.create_text_channel.assert_not_awaited()

    async def test_wrong_channel_type_with_same_name_is_not_duplicated(self):
        """같은 이름의 음성 채널이 있으면 텍스트 채널을 중복 생성하지 않는다."""
        self.parent.channels.append(channel(500,'국영지역상점','voice'))
        result=await auto_configure(self.guild,self.base.path)
        self.assertEqual(result['STATE_SHOP_CHANNEL_1_ID'],'')
        self.guild.create_text_channel.assert_not_awaited()
        report=json.loads((self.base.path.parent/'data/config-discovery-report.json').read_text(encoding='utf-8'))
        self.assertTrue(any(issue['status']=='create_name_conflict' for issue in report['issues']))
    async def test_sync_failure_is_recorded_and_retried(self):
        """권한 복사 후 동기화 실패를 남기고 재시작 때 같은 채널에서 재시도한다."""
        async def create(name,**kwargs):
            """생성 성공 후 권한 동기화만 일시 실패하게 만든다."""
            item=await self.create(name,**kwargs)
            item.edit.side_effect=RuntimeError('test')
            return item
        self.guild.create_text_channel.side_effect=create
        result=await auto_configure(self.guild,self.base.path)
        self.assertEqual(result['STATE_SHOP_CHANNEL_1_ID'],'1000')
        report=json.loads((self.base.path.parent/'data/config-discovery-report.json').read_text(encoding='utf-8'))
        self.assertFalse(report['created']['STATE_SHOP_CHANNEL_1_ID']['synced'])
        self.created[0].edit.side_effect=None
        await auto_configure(self.guild,self.base.path)
        self.guild.create_text_channel.assert_awaited_once()
        report=json.loads((self.base.path.parent/'data/config-discovery-report.json').read_text(encoding='utf-8'))
        self.assertTrue(report['created']['STATE_SHOP_CHANNEL_1_ID']['synced'])

    async def test_two_startups_create_one_channel(self):
        """두 봇의 동시 첫 접속도 파일 잠금 뒤 캐시를 다시 읽어 한 번만 생성한다."""
        await asyncio.gather(auto_configure(self.guild,self.base.path),auto_configure(self.guild,self.base.path))
        self.guild.create_text_channel.assert_awaited_once()

    async def test_waiting_for_other_startup_can_be_cancelled(self):
        """다른 봇이 파일 잠금을 가진 동안에도 종료 요청이 즉시 처리된다."""
        async with startup_file_lock(self.base.path):
            task=asyncio.create_task(auto_configure(self.guild,self.base.path))
            await asyncio.sleep(0.02)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        await auto_configure(self.guild,self.base.path)
        self.guild.create_text_channel.assert_awaited_once()

    async def test_uncertain_creation_response_does_not_duplicate(self):
        """생성 뒤 응답만 유실되면 다음 캐시 확인으로 연결하며 다시 생성하지 않는다."""
        async def lost(name,**kwargs):
            """서버에는 채널이 생겼지만 응답이 유실된 상황을 만든다."""
            await self.create(name,**kwargs)
            raise TimeoutError()
        self.guild.create_text_channel.side_effect=lost
        first=await auto_configure(self.guild,self.base.path)
        self.assertEqual(first['STATE_SHOP_CHANNEL_1_ID'],'')
        result=await auto_configure(self.guild,self.base.path)
        self.assertEqual(result['STATE_SHOP_CHANNEL_1_ID'],'1000')
        self.guild.create_text_channel.assert_awaited_once()

    async def test_voice_creation_and_existing_custom_permissions_preserved(self):
        """음성 생성도 부모 권한을 사용하며 기존 발견 채널의 권한은 건드리지 않는다."""
        self.base.rules.append(dict(key='ORBIT_TEMP_VOICE_CHANNEL_1_ID',kind='voice',keywords=['음성방생성'],categories=['Nexus'],create_name='음성방생성'))
        self.base.write()
        self.guild.categories[1].channels[0].edit=AsyncMock()
        result=await auto_configure(self.guild,self.base.path)
        self.assertTrue(result['ORBIT_TEMP_VOICE_CHANNEL_1_ID'])
        self.guild.create_voice_channel.assert_awaited_once()
        self.assertEqual(self.guild.create_voice_channel.call_args.kwargs['overwrites'],self.parent.overwrites)
        self.guild.categories[1].channels[0].edit.assert_not_awaited()
