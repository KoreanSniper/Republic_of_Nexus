"""공개 범위·소유 조건·설정 저장과 제한된 이미지 작업을 조정한다."""

import asyncio
from collections import OrderedDict
from copy import deepcopy
import hashlib
import json
import re
import time
from urllib.parse import urlparse
from weakref import WeakValueDictionary

import aiohttp

from util.moderation import find_violations
from util.profiles.configuration import ProfileError,FIELDS,ProfileAssetRegistry,load_configuration
from util.profiles.provider import ProfileDataProvider
from util.profiles.renderer import render_profile
from util.profiles.repository import ProfileRepository,default_preferences


class ProfileService:
    """개인별 설정 변경과 표시를 직렬화하고 유한한 메모리만 사용한다."""

    def __init__(self,db,public):
        """기존 데이터 제공자와 프로필 설정 전용 저장소를 준비한다."""
        self.db=db;self.repository=ProfileRepository(db);self.provider=ProfileDataProvider(db,public)
        self.config=load_configuration();self.registry=ProfileAssetRegistry(self.config,self.stored_designs())
        self.semaphore=asyncio.Semaphore(self.config['render_concurrency']);self.pending=0
        self.cache=OrderedDict();self.cache_size=0;self.avatars=OrderedDict();self.avatar_size=0
        self.locks=WeakValueDictionary();self.http=None

    def lock(self,user):
        """조회 응답과 공개 범위 저장이 뒤바뀌지 않도록 사용자별 잠금을 제공한다."""
        lock=self.locks.get(user)
        if lock is None:lock=asyncio.Lock();self.locks[user]=lock
        return lock

    def refresh_assets(self):
        """설정과 자산 변경은 다음 요청부터 적용하고 예전 이미지 보관을 비운다."""
        config=load_configuration();registry=ProfileAssetRegistry(config,self.stored_designs())
        if registry.version!=self.registry.version:
            self.cache.clear();self.cache_size=0
        self.config,self.registry=config,registry

    def stored_designs(self):
        """판매 종료된 아이템도 소유한 시민이 디자인을 유지할 수 있도록 정의를 읽는다."""
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_items'").fetchone():return []
        return [json.loads(row[0]) for row in self.db.execute('SELECT definition FROM content_items')]

    def preferences(self,user):
        """등록이나 경제 정산 없이 저장 설정 또는 기본값을 반환한다."""
        return self.repository.load(user,self.config)

    def validate_bio(self,bio):
        """길이와 기존 금지어·예외 정책을 확인하되 자동 제재는 하지 않는다."""
        if not isinstance(bio,str) or len(bio)>self.config['bio_limit']:
            raise ProfileError(f'자기소개는 {self.config["bio_limit"]}자까지 작성할 수 있습니다.')
        if find_violations(self.db.cursor(),bio):raise ProfileError('자기소개에 사용할 수 없는 표현이 있습니다.')
        return bio.strip()

    def normalize(self,member,prefs):
        """전시 권한을 잃은 항목을 제외하고 허용된 설정만 저장 대상으로 만든다."""
        items,owned,interests=self.provider.inventory(member);ids={item['id'] for item in items}
        result=default_preferences(self.config)
        result['bio']=self.validate_bio(prefs.get('bio',''))
        visible=prefs.get('visible_fields',[])
        if not isinstance(visible,list) or any(key not in FIELDS for key in visible):raise ProfileError('공개 항목을 다시 선택해주세요.')
        result['visible_fields']=list(dict.fromkeys(visible))
        title=prefs.get('featured_title_id');eligible={item['id'] for item in items if item.get('title_eligible',True)}
        result['featured_title_id']=title if title in eligible else None
        selected=prefs.get('featured_collectible_ids',[])
        if not isinstance(selected,list) or len(selected)>5:raise ProfileError('대표 수집품은 최대 5개까지 선택할 수 있습니다.')
        result['featured_collectible_ids']=list(dict.fromkeys(ident for ident in selected if ident in ids))
        for kind in ('background','border','theme'):
            result[kind+'_id']=self.registry.resolve(prefs.get(kind+'_id'),kind,owned,fallback=True)['id']
        for name in ('background','accent','text','card'):
            value=prefs.get(name+'_color')
            if value is not None and (not isinstance(value,str) or not re.fullmatch(r'#[0-9A-Fa-f]{6}',value)):
                raise ProfileError('색상은 #RRGGBB 형식으로 입력해주세요. 예: #D4AF37')
            result[name+'_color']=value.upper() if value else None
        return result

    def invalidate(self,user):
        """공개 설정 변경 즉시 해당 사용자의 미리보기와 공개 이미지를 모두 지운다."""
        for key in list(self.cache):
            if key[0]==user:
                _,data=self.cache.pop(key);self.cache_size-=len(data)

    def save(self,member,prefs,revision):
        """원본 시민 자료 대신 유효한 프로필 설정만 판본 비교 후 저장한다."""
        normalized=self.normalize(member,prefs)
        self.repository.save(member.id,normalized,revision);self.invalidate(member.id)
        return self.preferences(member.id)

    def reset(self,member,revision):
        """경제·성장·역할에는 손대지 않고 꾸미기와 공개 항목만 기본값으로 바꾼다."""
        return self.save(member,default_preferences(self.config),revision)

    async def avatar(self,url):
        """Discord 이미지 주소만 크기·시간 제한 안에서 읽고 실패하면 기본 아바타를 쓴다."""
        parsed=urlparse(url)
        if parsed.scheme!='https' or parsed.hostname not in ('cdn.discordapp.com','media.discordapp.net'):return None
        now=time.monotonic();cached=self.avatars.get(url)
        if cached and cached[0]>now:self.avatars.move_to_end(url);return cached[1]
        if cached:self.avatar_size-=len(cached[1] or b'');del self.avatars[url]
        data=None
        try:
            if self.http is None or self.http.closed:self.http=aiohttp.ClientSession()
            timeout=aiohttp.ClientTimeout(total=self.config['download_timeout'])
            async with self.http.get(url,timeout=timeout,allow_redirects=False) as response:
                maximum=self.config['avatar_max_bytes']
                if response.status==200 and (response.content_length is None or response.content_length<=maximum):
                    output=bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        output.extend(chunk)
                        if len(output)>maximum:break
                    if len(output)<=maximum:data=bytes(output)
        except (aiohttp.ClientError,asyncio.TimeoutError):pass
        self.avatars[url]=(now+(300 if data else 15),data);self.avatar_size+=len(data or b'')
        while len(self.avatars)>64 or self.avatar_size>16777216:
            _,(_,old)=self.avatars.popitem(last=False);self.avatar_size-=len(old or b'')
        return data

    async def image(self,member,prefs,mode='public'):
        """공개 자료만 캐시 키와 이미지 입력에 포함하고 CPU 작업을 스레드에 맡긴다."""
        self.refresh_assets()
        items,owned,interests=self.provider.inventory(member)
        data=self.provider.read(member,prefs,items,interests)
        style={kind:self.registry.resolve(prefs.get(kind+'_id'),kind,owned,fallback=True) for kind in ('background','border','theme')}
        style['colors']=dict(style['theme']['colors'])
        for name in ('background','accent','text','card'):
            if prefs.get(name+'_color'):style['colors'][name]=prefs[name+'_color']
        avatar_url=str(member.display_avatar.replace(size=256,format='png'))
        payload=json.dumps([data,style,avatar_url],ensure_ascii=False,sort_keys=True).encode('utf-8')
        key=(member.id,mode,prefs.get('revision',0),self.registry.version,hashlib.sha256(payload).hexdigest())
        now=time.monotonic();cached=self.cache.get(key)
        if cached and cached[0]>now:self.cache.move_to_end(key);return cached[1]
        if cached:self.cache_size-=len(cached[1]);del self.cache[key]
        if self.pending>=self.config['max_pending_renders']:raise ProfileError('프로필을 준비하는 사람이 많습니다. 잠시 후 다시 시도해주세요.')
        self.pending+=1
        try:
            async with self.semaphore:
                avatar=await self.avatar(avatar_url)
                # 취소되어도 작업 종료까지 슬롯을 유지해 실제 스레드 수를 제한한다.
                job=asyncio.create_task(asyncio.to_thread(render_profile,deepcopy(data),deepcopy(style),avatar,deepcopy(self.config)))
                try:output=await asyncio.shield(job)
                except asyncio.CancelledError:
                    await job
                    raise
            self.cache[key]=(time.monotonic()+self.config['cache_seconds'],output);self.cache_size+=len(output)
            for old_key in list(self.cache):
                if self.cache[old_key][0]<=time.monotonic():
                    _,old=self.cache.pop(old_key);self.cache_size-=len(old)
            while len(self.cache)>self.config['cache_entries'] or self.cache_size>self.config['cache_bytes']:
                _,(_,old)=self.cache.popitem(last=False);self.cache_size-=len(old)
            return output
        finally:self.pending-=1

    async def close(self):
        """Cog 종료 시 이미지 다운로드 연결과 메모리 보관을 정리한다."""
        if self.http is not None:await self.http.close()
        self.cache.clear();self.avatars.clear();self.cache_size=0;self.avatar_size=0
