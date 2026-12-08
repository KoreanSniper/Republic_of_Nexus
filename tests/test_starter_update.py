"""외부 GitHub·봇 실행 없이 임시 로컬 저장소로 설정 보존 업데이트를 검사한다."""

from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('starter_update', ROOT/'Starter.py')
starter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(starter)


class StarterUpdateTests(unittest.TestCase):
    """임시 원격·작업 저장소에만 커밋·업데이트하고 운영 파일은 건드리지 않는다."""

    def setUp(self):
        """설정과 가짜 실행 파일을 가진 로컬 Git 원격 저장소를 준비한다."""
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.git = shutil.which('git')
        self.remote,self.source,self.target = (self.root/name for name in ('remote.git','source','target'))
        self.source.mkdir()
        self.command('init','--bare',str(self.remote),cwd=self.root)
        self.command('init','-b','main',cwd=self.source)
        self.command('config','user.name','Nexus Test',cwd=self.source)
        self.command('config','user.email','test@example.invalid',cwd=self.source)
        self.write(self.source/'config.json',dict(channel='',default='old',nested=dict(a=1,b=1)))
        (self.source/'Start.py').write_text('# fake, never executed\n',encoding='utf-8')
        (self.source/'Starter.py').write_text('# original starter\n',encoding='utf-8')
        (self.source/'.gitignore').write_text('data/\n',encoding='utf-8')
        self.command('add','.',cwd=self.source)
        self.command('commit','-m','initial',cwd=self.source)
        self.command('remote','add','origin',str(self.remote),cwd=self.source)
        self.command('push','-u','origin','main',cwd=self.source)
        self.command('clone','-b','main',str(self.remote),str(self.target),cwd=self.root)

    def tearDown(self):
        """테스트가 생성한 임시 Git 저장소만 정리한다."""
        self.temp.cleanup()

    def command(self,*args,cwd):
        """로컬 Git 명령 출력을 캡처하고 실패는 테스트 오류로 처리한다."""
        return subprocess.run([self.git,*args],cwd=cwd,check=True,capture_output=True,text=True).stdout

    def write(self,path,value):
        """테스트용 공개 JSON 설정을 저장한다."""
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(value),encoding='utf-8')

    def incoming(self,value):
        """임시 원격 설정만 새 커밋으로 바꾼다."""
        self.write(self.source/'config.json',value)
        self.command('add','.',cwd=self.source)
        self.command('commit','-m','incoming',cwd=self.source)
        self.command('push','origin','main',cwd=self.source)

    def test_local_settings_and_remote_new_keys_both_preserved(self):
        """서버 채널 수정과 원격 새 역할 키를 합치며 변경하지 않은 기본값은 갱신한다."""
        self.write(self.target/'config.json',dict(channel='server-id',default='old',nested=dict(a=2,b=1)))
        self.incoming(dict(channel='repo-id',default='new',nested=dict(a=3,b=4),new_role='123'))
        data = self.target/'data'/'preserved.bin'
        data.parent.mkdir()
        data.write_bytes(b'untouched runtime data')
        with redirect_stdout(io.StringIO()):
            starter.pull_preserving_settings(self.git,self.target)
        config = json.loads((self.target/'config.json').read_text())
        self.assertEqual(config,dict(channel='server-id',default='new',nested=dict(a=2,b=4),new_role='123'))
        self.assertEqual(data.read_bytes(),b'untouched runtime data')
        self.assertTrue(list((self.target/'.git/nexus-starter-backups').rglob('config.json')))
        self.assertFalse((self.target/'.git/nexus-starter-update.json').exists())

    def test_pull_failure_restores_exact_original_settings(self):
        """다른 코드 충돌로 pull이 실패해도 설정 원본을 정확하게 복구한다."""
        path = self.target/'config.json'
        original = b'{"channel":"local", "custom":42}\n'
        path.write_bytes(original)
        (self.target/'Start.py').write_text('# local change\n',encoding='utf-8')
        (self.source/'Start.py').write_text('# remote change\n',encoding='utf-8')
        self.incoming(dict(channel='new'))
        with redirect_stdout(io.StringIO()),self.assertRaises(subprocess.CalledProcessError):
            starter.pull_preserving_settings(self.git,self.target)
        self.assertEqual(path.read_bytes(),original)
        self.assertEqual((self.target/'Start.py').read_text(),'# local change\n')

    def test_interrupted_update_recovers_after_new_head(self):
        """pull 성공 뒤 병합 전 종료된 상황도 저널로 새 키와 로컬 값을 복구한다."""
        self.write(self.target/'config.json',dict(channel='local',default='old',nested=dict(a=1,b=1)))
        self.incoming(dict(channel='remote',default='old',nested=dict(a=1,b=1),new_key=7))
        with starter.update_lock(self.target):
            starter.protect_settings(self.git,self.target)
            self.command('pull','--ff-only','origin','main',cwd=self.target)
        with redirect_stdout(io.StringIO()):
            starter.recover_settings(self.git,self.target)
        result = json.loads((self.target/'config.json').read_text())
        self.assertEqual(result['channel'],'local')
        self.assertEqual(result['new_key'],7)

    def test_failed_journal_write_never_changes_original(self):
        """복구 저널을 저장하지 못하면 원본 설정을 먼저 지우지 않는다."""
        original = (self.target/'config.json').read_bytes()
        with patch.object(starter,'atomic_json',side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                starter.pull_preserving_settings(self.git,self.target)
        self.assertEqual((self.target/'config.json').read_bytes(),original)

    def test_staged_changes_stop_before_settings_are_modified(self):
        """사용자가 스테이징한 변경이 있으면 그대로 두고 중단한다."""
        self.write(self.target/'config.json',{'channel':'staged'})
        self.command('add','config.json',cwd=self.target)
        with self.assertRaises(RuntimeError):
            starter.pull_preserving_settings(self.git,self.target)
        self.assertEqual(json.loads((self.target/'config.json').read_text()),{'channel':'staged'})

    def test_id_based_product_lists_merge_field_by_field(self):
        """상품 가격은 로컬 값을 유지하면서 원격 역할 ID 수정과 새 상품을 반영한다."""
        base = dict(products=[dict(id='a',price=10,role='old'),dict(id='b',price=20)])
        local = dict(products=[dict(id='a',price=15,role='old'),dict(id='b',price=20)])
        incoming = dict(products=[dict(id='a',price=10,role='new'),dict(id='b',price=25),dict(id='c',price=30)])
        result = starter.merge_settings(base,local,incoming)
        self.assertEqual(result['products'],[dict(id='a',price=15,role='new'),dict(id='b',price=25),dict(id='c',price=30)])

    def test_manual_new_starter_matching_remote_can_update(self):
        """수동으로 받은 새 실행기가 원격 파일과 같으면 그대로 업데이트할 수 있다."""
        updated = '# updated starter, not executed\n'
        (self.source/'Starter.py').write_text(updated,encoding='utf-8')
        (self.target/'Starter.py').write_text(updated,encoding='utf-8')
        self.write(self.target/'config.json',{'channel':'local'})
        self.incoming({'channel':'remote','new_key':True})
        with redirect_stdout(io.StringIO()):
            starter.pull_preserving_settings(self.git,self.target)
        self.assertEqual((self.target/'Starter.py').read_text(),updated)
        self.assertEqual(json.loads((self.target/'config.json').read_text()),{'channel':'local','new_key':True})


if __name__=='__main__':
    unittest.main()
