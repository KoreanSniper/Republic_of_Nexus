"""폐지된 로그 채널과 유효한 설정 검토 채널을 구분하는지 확인한다."""

import json
from pathlib import Path
import tempfile
import unittest

from util.public_config import load_public_config,RETIRED_LOG_CHANNELS
from util.config_discovery import plan_discovery,load_discovery_settings


class RetiredLogConfigTests(unittest.TestCase):
    """실제 서버와 DB를 사용하지 않고 공개 설정 필터만 검사한다."""

    def setUp(self):
        """폐지 ID와 아직 사용하는 검토 채널 ID를 가진 임시 설정을 만든다."""
        root=Path(__file__).resolve().parents[1]/'.tmp';root.mkdir(exist_ok=True)
        self.temp=tempfile.TemporaryDirectory(dir=root);self.path=Path(self.temp.name)/'config.json'
        self.values={key:'123' for key in RETIRED_LOG_CHANNELS}
        self.values.update(CONFIG_REVIEW_CHANNEL_ID='99',NEXUS_GUILD_ID='1',AUTO_CONFIG_RULES_PATH='discovery.json')
        self.path.write_text(json.dumps(self.values),encoding='utf-8')
        self.rules=[{'key':key,'kind':'text','keywords':['로그'],'auto_create':True,'create_name':'로그'} for key in RETIRED_LOG_CHANNELS]
        self.rules.append({'key':'CONFIG_REVIEW_CHANNEL_ID','kind':'text','keywords':['설정검토']})
        self.path.with_name('discovery.json').write_text(json.dumps({'rules':self.rules}),encoding='utf-8')
        self.snapshot={'guild_id':1,'channels':{},'roles':{}}

    def tearDown(self):
        """테스트용 공개 JSON 파일만 정리한다."""
        self.temp.cleanup()

    def test_retired_values_are_ignored_but_original_file_is_preserved(self):
        """로컬 업데이트가 과거 ID를 되살려도 사용하지 않으며 원본 값을 지우지 않는다."""
        values=load_public_config(self.path)
        self.assertFalse(RETIRED_LOG_CHANNELS & values.keys())
        self.assertEqual(values['CONFIG_REVIEW_CHANNEL_ID'],'99')
        self.assertEqual(json.loads(self.path.read_text()),self.values)

    def test_raw_config_does_not_warn_about_retired_logs(self):
        """구형 설정을 직접 전달해도 폐지 로그는 경고·자동 입력 대상이 아니다."""
        changes,issues=plan_discovery(self.snapshot,self.values,self.rules)
        self.assertEqual(changes,{})
        self.assertEqual([item['key'] for item in issues],['CONFIG_REVIEW_CHANNEL_ID'])

    def test_retired_rules_cannot_recreate_channels(self):
        """옛 자동 생성 규칙도 시작 시 로드 대상에서 제거한다."""
        values,rules=load_discovery_settings(self.snapshot,self.path)
        self.assertFalse(RETIRED_LOG_CHANNELS & {rule['key'] for rule in rules})
        self.assertIn('CONFIG_REVIEW_CHANNEL_ID',{rule['key'] for rule in rules})
