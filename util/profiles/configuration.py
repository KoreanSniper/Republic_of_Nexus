"""프로필 표시 항목과 데이터 기반 디자인 목록을 관리한다."""

import hashlib
import json
from pathlib import Path
import re

ROOT=Path(__file__).resolve().parents[2]
FIELDS={
    'bio':'자기소개','featured_title':'대표 칭호','residence':'거주지','citizenship':'시민권 취득일',
    'interests':'관심분야','balance':'보유 Nex','stock_value':'주식 평가금액','assets':'총자산',
    'wealth_rank':'재산 순위',
    'work':'완료한 일하기','salary':'일하기 누적 보상','attendance_streak':'연속 출석일',
    'attendance_total':'누적 출석일','rank_roles':'보유 계급','featured_collectibles':'대표 수집품',
    'limited_titles':'한정판 칭호','collectible_count':'수집품 보유 개수',
    'xp':'시민 레벨·경험치',
}
PRIVATE_DEFAULTS={'balance','stock_value','assets','wealth_rank','salary'}


class ProfileError(ValueError):
    """시민에게 그대로 안내할 수 있도록 작성한 프로필 이용 오류."""


def load_configuration():
    """공개 설정에서 이미지·캐시 한도와 기본 디자인을 읽는다."""
    path=ROOT/'config/profiles.json'
    config=json.loads(path.read_text(encoding='utf-8-sig'))
    if not 800<=config['width']<=1600 or not 1<=config['bio_limit']<=500:
        raise ProfileError('프로필 표시 설정을 확인하세요.')
    if not 1<=config['render_concurrency']<=4 or not 1<=config['max_pending_renders']<=32:
        raise ProfileError('프로필 작업 한도를 확인하세요.')
    if not 1<=config['cache_entries']<=128 or not 1<=config['cache_seconds']<=300 or not 1048576<=config['cache_bytes']<=134217728:
        raise ProfileError('프로필 보관 설정을 확인하세요.')
    if not 1<=config['download_timeout']<=30 or not 1024<=config['avatar_max_bytes']<=8388608:
        raise ProfileError('프로필 다운로드 설정을 확인하세요.')
    design=config.get('design',{})
    if not 330<=design.get('header_height',330)<=500 or not 380<=design.get('minimum_height',700)<=1600:
        raise ProfileError('프로필 디자인 크기 설정을 확인하세요.')
    if not 0<=design.get('image_overlay',.18)<=1 or not re.fullmatch(r'#[0-9A-Fa-f]{6}',design.get('experience_color','#BD83FF')):
        raise ProfileError('프로필 디자인 색상 설정을 확인하세요.')
    return config


def asset_path(value):
    """외부 URL이나 임의 경로 대신 프로젝트 자산 안의 경로만 허용한다."""
    path=(ROOT/str(value)).resolve()
    if not path.is_relative_to((ROOT/'asset').resolve()) or any(word in path.name.casefold() for word in ('.env','secret','credential','token')):
        raise ProfileError('사용할 수 없는 프로필 디자인입니다.')
    return path


class ProfileAssetRegistry:
    """배경·테두리·테마와 이용 조건을 데이터로 관리한다."""

    def __init__(self,config,stored_items=()):
        """디자인 ID 중복·종류·경로를 확인하고 리소스 버전 지문을 만든다."""
        self.config=config;self.assets={};versions=[]
        assets=list(config['assets'])
        content=ROOT/'config/content.json'
        definitions={item['id']:item for item in stored_items}
        if content.exists():definitions.update({item['id']:item for item in json.loads(content.read_text(encoding='utf-8-sig')).get('items',[])})
        if definitions:
            for item in definitions.values():
                if item['type'] not in ('background','border') or not item.get('design'):continue
                design=dict(item['design'],id='item-'+item['id'],name=item['name'],kind=item['type'],requires=[{'provider':'inventory','id':item['id']}])
                assets.append(design)
        for item in assets:
            ident=item['id']
            if not isinstance(ident,str) or not re.fullmatch(r'[a-z0-9_-]{1,60}',ident) or ident in self.assets:
                raise ProfileError('프로필 디자인 목록을 확인하세요.')
            if item['kind'] not in ('background','border','theme') or not isinstance(item.get('requires',[]),list):
                raise ProfileError('프로필 디자인 종류를 확인하세요.')
            self.assets[ident]=dict(item)
            if item.get('image_path'):
                path=asset_path(item['image_path']);stat=path.stat()
                versions.append((item['image_path'],stat.st_mtime_ns,stat.st_size))
        for value in config['fonts']:
            stat=asset_path(value).stat();versions.append((value,stat.st_mtime_ns,stat.st_size))
        raw=json.dumps([config,assets,versions],ensure_ascii=False,sort_keys=True).encode('utf-8')
        self.version=hashlib.sha256(raw).hexdigest()

    def allowed(self,item,owned):
        """기존 소유 항목의 식별자로만 특별 디자인 이용 조건을 판정한다."""
        return all(f'{condition["provider"]}:{condition["id"]}' in owned for condition in item.get('requires',[]))

    def choices(self,kind,owned):
        """해당 시민이 사용할 수 있는 종류별 디자인만 반환한다."""
        return [item for item in self.assets.values() if item['kind']==kind and self.allowed(item,owned)]

    def resolve(self,ident,kind,owned,fallback=False):
        """보유 조건을 잃은 저장 디자인은 기본값으로 표시하고 임의 지정은 거부한다."""
        item=self.assets.get(ident)
        if item and item['kind']==kind and self.allowed(item,owned):return dict(item)
        if fallback:
            default=self.assets[self.config['defaults'][kind+'_id']]
            if self.allowed(default,owned):return dict(default)
        raise ProfileError('보유하지 않은 디자인은 사용할 수 없습니다.')
