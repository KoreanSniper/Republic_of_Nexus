"""기존 시민 데이터와 분리된 프로필 설정만 저장한다."""

import json
import time

from util.moderation import transaction
from util.profiles.configuration import ProfileError,FIELDS,PRIVATE_DEFAULTS


def default_preferences(config):
    """금융 정보가 공개되지 않는 무료 기본 프로필 설정을 만든다."""
    visible=[key for key in config['default_visible_fields'] if key in FIELDS and key not in PRIVATE_DEFAULTS]
    return dict(bio='',featured_title_id=None,featured_collectible_ids=[],visible_fields=visible,xp_visibility_version=1,
        revision=0,created_at=None,updated_at=None,**config['defaults'])


class ProfileRepository:
    """조회 시 새 시민이나 경제 기록을 생성하지 않는 설정 저장소."""

    def __init__(self,db):
        """기존 SQLite 연결만 주입받는다."""
        self.db=db

    def load(self,user,config):
        """설정이 없으면 등록 절차나 INSERT 없이 기본값을 반환한다."""
        value=default_preferences(config)
        row=self.db.execute('SELECT * FROM citizen_profiles WHERE user_id=?',(user,)).fetchone()
        if row:
            stored=json.loads(row['preferences'])
            for key in value:
                if key in stored and key not in ('revision','created_at','updated_at'):value[key]=stored[key]
            value.update(revision=row['revision'],created_at=row['created_at'],updated_at=row['updated_at'])
            if stored.get('xp_visibility_version',0)<1 and 'xp' not in value['visible_fields']:
                value['visible_fields'].append('xp')
        value['visible_fields']=[key for key in value['visible_fields'] if key in FIELDS]
        return value

    def save(self,user,value,expected_revision):
        """설정 판본을 비교해 동시 편집의 덮어쓰기를 막고 설정만 갱신한다."""
        now=int(time.time())
        payload={key:item for key,item in value.items() if key not in ('revision','created_at','updated_at')}
        with transaction(self.db) as cursor:
            if expected_revision==0:
                changed=cursor.execute('''INSERT INTO citizen_profiles(user_id,preferences,revision,created_at,updated_at)
                    VALUES (?,?,1,?,?) ON CONFLICT(user_id) DO NOTHING''',(user,json.dumps(payload,ensure_ascii=False),now,now)).rowcount
            else:
                changed=cursor.execute('''UPDATE citizen_profiles SET preferences=?,revision=revision+1,updated_at=?
                    WHERE user_id=? AND revision=?''',(json.dumps(payload,ensure_ascii=False),now,user,expected_revision)).rowcount
            if not changed:raise ProfileError('다른 화면에서 설정이 변경되었습니다. 프로필 설정을 다시 열어주세요.')
        return expected_revision+1
