"""실제 Discord 없이 서버 설정 스냅샷의 권한 보존과 저장만 확인한다."""

import json
from pathlib import Path
import tempfile
import unittest

from util.server_snapshot import build_snapshot,save_snapshot


class SnapshotTests(unittest.TestCase):
    """알 수 없는 채널 종류·권한 비트·카테고리 동기화 정보를 보존한다."""

    def test_permissions_and_unknown_channel(self):
        """카테고리 권한과 채널 권한을 모두 저장하며 미래 권한도 비트값으로 유지한다."""
        overwrites=[dict(id='10',type=0,allow='1024',deny='2048'),dict(id='20',type=1,allow='0',deny='1024')]
        data=build_snapshot(dict(id='1',name='가상 서버'),[dict(id='10',name='시민',position=1,permissions=str(1<<60))],
            [dict(id='100',name='지역',type=4,position=0,permission_overwrites=overwrites),
             dict(id='101',name='광장',type=0,parent_id='100',position=0,permission_overwrites=list(reversed(overwrites))),
             dict(id='102',name='새 종류',type=20,position=1,permission_overwrites=[])])
        row=next(row for row in data['channels'] if row['id']=='101')
        self.assertTrue(row['permissions_synced'])
        self.assertEqual(data['roles'][0]['permissions'],str(1<<60))
        self.assertEqual(next(row for row in data['channels'] if row['id']=='102')['type_name'],'unknown_20')
        self.assertEqual(row['permission_overwrites'][0]['target_type'],'member')

    def test_snapshot_and_previous_backup(self):
        """현재 파일을 원자적으로 저장하고 이전 설정을 백업으로 남긴다."""
        root=Path(__file__).resolve().parents[1]/'.tmp';root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as folder:
            path=Path(folder)/'config/server_layout.json'
            save_snapshot(dict(status='saved',roles=[1]),path)
            save_snapshot(dict(status='saved',roles=[2]),path)
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['roles'],[2])
            backups=list((Path(folder)/'backup/server-layout').glob('*.json'))
            self.assertEqual(len(backups),1)
            self.assertEqual(json.loads(backups[0].read_text(encoding='utf-8'))['roles'],[1])


if __name__=='__main__':
    unittest.main()
