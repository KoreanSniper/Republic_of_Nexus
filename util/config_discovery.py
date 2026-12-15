"""서버 캐시로 빈 공개 ID 설정을 채우고 기존 연결의 불일치를 보고한다."""

import asyncio
from contextlib import contextmanager,asynccontextmanager
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import time
import unicodedata
from zoneinfo import ZoneInfo
import discord

from util.public_config import CONFIG_PATH,load_public_config,update_public_config,retired_setting

LOGGER=logging.getLogger(__name__)
ROOT=Path(__file__).resolve().parents[1]


def normalized(value):
    """이모지·구분자·악센트·대소문자 차이를 없애 이름을 비교한다."""
    value=unicodedata.normalize('NFKD',str(value).replace('ㅣ','').replace('丨','')).casefold()
    return ''.join(char for char in value if char.isalnum())


def object_kind(channel):
    """Discord 채널 종류를 설정 검사용 기본 종류로 정규화한다."""
    kind=getattr(getattr(channel,'type',None),'name',str(getattr(channel,'type','')))
    return 'text' if kind in ('text','news') else kind


def snapshot_guild(guild):
    """guild.categories와 각 category.channels 및 guild.roles를 네트워크 호출 없이 수집한다."""
    channels={}
    for category in guild.categories:
        channels[category.id]=dict(id=category.id,name=category.name,kind='category',category_id=None,category_name='')
        for channel in category.channels:
            channels[channel.id]=dict(id=channel.id,name=channel.name,kind=object_kind(channel),category_id=category.id,category_name=category.name)
    for channel in guild.channels:
        if channel.id not in channels:
            category=getattr(channel,'category',None)
            channels[channel.id]=dict(id=channel.id,name=channel.name,kind=object_kind(channel),category_id=getattr(category,'id',None),category_name=getattr(category,'name',''))
    roles={role.id:dict(id=role.id,name=role.name,kind='role',managed=role.managed,default=role.is_default()) for role in guild.roles}
    return dict(guild_id=guild.id,channels=channels,roles=roles)


def rule_score(item,rule):
    """지역·종류를 제한한 뒤 이름에 키워드가 포함되면 일치로 평가한다."""
    kind='role' if rule['kind']=='roles' else rule['kind']
    if item['kind'] not in rule.get('allowed_kinds',[kind]) or item.get('managed') or item.get('default'):
        return 0
    categories=rule.get('categories',[])
    if categories:
        category=re.sub(r'^\d+','',normalized(item.get('category_name','')))
        if category not in {re.sub(r'^\d+','',normalized(name)) for name in categories}:
            return 0
    name=normalized(item['name'])
    if any(normalized(value) in name for value in rule.get('exclude_keywords',[]) if normalized(value)):
        return 0
    aliases={normalized(value) for value in rule.get('keywords',[]) if normalized(value)}
    if name in aliases:
        return 2
    if any(alias in name for alias in aliases):
        return 1
    return 0


def expected_kind(key):
    """키워드 규칙이 없는 공개 ID도 이름의 종류에 맞춰 존재 여부를 확인한다."""
    if re.fullmatch(r'QUEST_CHANNEL_(?:10|[1-9])_ID',key):return 'forum'
    if re.search(r'ROLE(?:_\d+)?_IDS?$',key):
        return 'roles' if key.endswith('_IDS') else 'role'
    if key.endswith('CATEGORY_ID'):
        return 'category'
    if re.search(r'CHANNEL(?:_\d+)?_ID$',key):
        return 'channel'
    return None


def plan_discovery(snapshot,config,rules):
    """기존 값을 덮지 않고 유일한 빈 설정 후보와 검증 문제를 계산한다."""
    changes,issues={},[]
    entities={**snapshot['channels'],**snapshot['roles']}
    by_key={rule['key']:rule for rule in rules if not retired_setting(rule['key'])}
    for key in sorted(set(by_key)|set(config)):
        if retired_setting(key):continue
        rule=by_key.get(key)
        kind=rule['kind'] if rule else expected_kind(key)
        if not kind:
            continue
        value=config.get(key)
        blank=value is None or value=='' or value==[] or (isinstance(value,str) and not value.strip())
        if not blank:
            values=value if isinstance(value,list) else [value]
            for ident in values:
                raw=str(ident).strip()
                item=entities.get(int(raw)) if raw.isascii() and raw.isdecimal() else None
                wanted='role' if kind=='roles' else kind
                if item is None:
                    issues.append(dict(key=key,status='missing_id',value=raw,message='지정 서버에 없는 ID 또는 잘못된 ID 형식입니다. 기존 값은 유지합니다.'))
                elif wanted!='channel' and item['kind'] not in (rule.get('allowed_kinds',[wanted]) if rule else [wanted]):
                    issues.append(dict(key=key,status='wrong_type',value=raw,actual=item['name'],message=f'대상 종류가 다릅니다: 기대 {wanted}, 실제 {item["kind"]}.'))
                elif rule and not rule_score(item,rule):
                    issues.append(dict(key=key,status='name_mismatch',value=raw,actual=item['name'],message='현재 이름·지역 카테고리가 설정된 키워드 규칙과 다릅니다. 기존 값은 유지합니다.'))
            continue
        if rule is None or not rule.get('autofill',True):
            continue
        candidates=[(rule_score(item,rule),item) for item in entities.values()]
        best=max((score for score,item in candidates),default=0)
        matches=[item for score,item in candidates if score==best and score>0]
        if not matches:
            issues.append(dict(key=key,status='not_found',message='키워드에 맞는 대상이 없어 빈 값으로 유지합니다.'))
        elif kind=='roles':
            changes[key]=[str(item['id']) for item in sorted(matches,key=lambda item:item['id'])]
        elif len(matches)==1:
            changes[key]=str(matches[0]['id'])
        else:
            issues.append(dict(key=key,status='ambiguous',candidates=[dict(id=item['id'],name=item['name'],category=item.get('category_name','')) for item in matches],message='같은 우선순위 후보가 여러 개여서 자동 선택하지 않습니다.'))
    groups={}
    for rule in rules:
        key,group=rule['key'],rule.get('exclusive_group')
        if retired_setting(key):continue
        value=changes.get(key,config.get(key))
        if group and value and isinstance(value,(str,int)):
            groups.setdefault((group,str(value)),[]).append(key)
    for keys in groups.values():
        if len(keys)>1:
            for key in keys:
                changes.pop(key,None)
                issues.append(dict(key=key,status='duplicate_binding',message='다른 지역/설정과 같은 ID를 공유해 자동 입력을 보류합니다.',related=keys))
    return changes,issues


@contextmanager
def config_file_lock(path,timeout=5):
    """Nexus와 ORBIT이 동시에 빈 값을 저장해도 서로의 변경을 잃지 않게 잠근다."""
    lock_path=Path(str(path)+'.autofill.lock')
    with lock_path.open('a+b') as stream:
        if stream.tell()==0:
            stream.write(b'0')
            stream.flush()
        deadline=time.monotonic()+timeout
        while True:
            try:
                stream.seek(0)
                if os.name=='nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except (OSError,BlockingIOError):
                if time.monotonic()>=deadline:
                    raise ValueError('공개 설정 파일을 다른 프로세스가 사용 중이라 자동 입력을 보류합니다.') from None
                time.sleep(0.05)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(),fcntl.LOCK_UN)


def load_discovery_settings(snapshot,path):
    """공개 설정과 키워드/생성 규칙을 읽고 서버 및 설정 형식을 검증한다."""
    path=Path(path)
    config=load_public_config(path)
    expected=str(config.get('NEXUS_GUILD_ID') or config.get('ORBIT_GUILD_ID') or '')
    if expected!=str(snapshot['guild_id']):
        raise ValueError('캐시 서버와 NEXUS_GUILD_ID가 달라 공개 설정 자동 입력을 중단합니다.')
    rule_path=Path(config.get('AUTO_CONFIG_RULES_PATH') or 'config/discovery.json')
    if not rule_path.is_absolute():
        rule_path=path.parent/rule_path
    rules=json.loads(rule_path.read_text(encoding='utf-8-sig')).get('rules')
    if not isinstance(rules,list):
        raise ValueError('자동 설정 규칙의 rules 목록을 확인해주세요.')
    rules=[rule for rule in rules if not isinstance(rule,dict) or not retired_setting(str(rule.get('key','')))]
    keys=set()
    for rule in rules:
        if not isinstance(rule,dict) or rule.get('kind') not in ('text','voice','stage_voice','category','role','roles') or not isinstance(rule.get('key'),str) or rule['key'] in keys:
            raise ValueError('자동 설정 규칙의 key·kind·중복을 확인해주세요.')
        keys.add(rule['key'])
        if 'allowed_kinds' in rule and (not isinstance(rule['allowed_kinds'],list) or not rule['allowed_kinds'] or any(kind not in ('voice','stage_voice') for kind in rule['allowed_kinds']) or rule['kind'] not in rule['allowed_kinds']):
            raise ValueError('허용 채널 종류는 음성·스테이지이며 기본 종류를 포함해야 합니다.')
        for field in ('keywords','categories','create_categories','exclude_keywords'):
            if not isinstance(rule.get(field,[]),list) or not all(isinstance(item,str) and item.strip() for item in rule.get(field,[])):
                raise ValueError('키워드와 카테고리는 비어 있지 않은 문자열 목록이어야 합니다.')
        if rule.get('match','exact') not in ('exact','contains'):
            raise ValueError('이름 비교 방식은 exact 또는 contains여야 합니다.')
        # 과거 exact 설정도 사용자 명세에 따라 포함 비교로 해석한다.
        rule['match']='contains'
        if rule.get('exclusive_group') is not None and not isinstance(rule['exclusive_group'],str):
            raise ValueError('중복 연결 방지 그룹은 문자열이어야 합니다.')
        rule['keywords']=[item.replace('{nation_name}',str(config.get('NATION_NAME','Nexus'))).replace('{republic_number}',str(config.get('REPUBLIC_NUMBER','1'))) for item in rule.get('keywords',[])]
        if 'create_name' in rule:
            name=rule['create_name']
            if not isinstance(name,str) or not 1<=len(name.strip())<=100:
                raise ValueError('자동 생성 채널 이름은 1~100자로 설정해주세요.')
            rule['create_name']=name.replace('{nation_name}',str(config.get('NATION_NAME','Nexus'))).replace('{republic_number}',str(config.get('REPUBLIC_NUMBER','1')))
    return config,rules


@asynccontextmanager
async def startup_file_lock(path):
    """파일 사용 대기는 비동기로 처리해 종료 요청과 Discord 하트비트를 막지 않는다."""
    deadline=time.monotonic()+45
    while True:
        lock=config_file_lock(path,timeout=0)
        try:
            lock.__enter__()
            break
        except ValueError:
            if time.monotonic()>=deadline:
                raise
            await asyncio.sleep(0.05)
    try:
        yield
    finally:
        lock.__exit__(None,None,None)


def enabled(config,key):
    """JSON 참거짓과 기존 공개 설정의 문자열 스위치를 함께 해석한다."""
    return str(config.get(key,'true')).casefold() not in ('false','0','off')


def previous_created(path):
    """이전에 자동 생성한 채널의 권한 동기화 재시도 기록을 읽는다."""
    try:
        value=json.loads((Path(path).parent/'data/config-discovery-report.json').read_text(encoding='utf-8')).get('created',{})
        return value if isinstance(value,dict) else {}
    except (OSError,ValueError):
        return {}


def reconcile_unlocked(snapshot,path,extra_issues=None,created=None):
    """이미 확보한 파일 잠금 안에서 최신 빈 값과 생성 결과를 저장한다."""
    path=Path(path)
    config,rules=load_discovery_settings(snapshot,path)
    changes,issues=plan_discovery(snapshot,config,rules)
    if not enabled(config,'AUTO_CONFIG_ENABLED'):
        changes={}
    if changes:
        config=update_public_config(changes,path)
    report=dict(checked_at=datetime.now(ZoneInfo('Asia/Seoul')).isoformat(),guild_id=snapshot['guild_id'],enabled=enabled(config,'AUTO_CONFIG_ENABLED'),
        filled=changes,issues=issues+(extra_issues or []),created=previous_created(path) if created is None else created)
    report_path=path.parent/'data/config-discovery-report.json'
    try:
        report_path.parent.mkdir(parents=True,exist_ok=True)
        temporary=report_path.with_suffix('.tmp')
        temporary.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        os.replace(temporary,report_path)
    except OSError:
        LOGGER.warning('설정은 반영했으나 자동 설정 보고서 파일을 저장하지 못했습니다.')
    return config,report


def reconcile_file(snapshot,path=CONFIG_PATH):
    """순수 캐시 검사는 잠금 안에서 빈 설정만 저장하며 채널 생성은 수행하지 않는다."""
    with config_file_lock(path):
        return reconcile_unlocked(snapshot,path)


async def create_missing_channels(guild,snapshot,config,rules,created):
    """대상 카테고리가 유일할 때만 없는 채널을 만들고 권한을 상속·동기화한다."""
    issues=[]
    if not enabled(config,'AUTO_CONFIG_ENABLED') or not enabled(config,'AUTO_CONFIG_CREATE_CHANNELS'):
        return issues
    by_key={rule['key']:rule for rule in rules}
    discovered,planned=plan_discovery(snapshot,config,rules)
    pending={item['key'] for item in planned if item['status']=='not_found'}
    categories={category.id:category for category in guild.categories}
    for key in sorted(pending):
        rule=by_key[key]
        if not rule.get('auto_create',True) or rule['kind'] not in ('text','voice') or not rule.get('create_name'):
            continue
        if created.get(key,{}).get('unknown'):
            issues.append(dict(key=key,status='create_outcome_unknown',message='이전 생성 요청의 성공 여부가 불확실하여 중복 생성하지 않습니다. 서버 채널 또는 보고서를 확인해주세요.'))
            continue
        names=rule.get('create_categories') or rule.get('categories',[])
        expected={re.sub(r'^\d+','',normalized(name)) for name in names}
        parents=[category for category in categories.values() if re.sub(r'^\d+','',normalized(category.name)) in expected]
        if len(parents)!=1:
            issues.append(dict(key=key,status='create_category_unclear',message='생성 대상 카테고리가 없거나 여러 개여서 채널을 만들지 않습니다.'))
            continue
        category=parents[0]
        conflicts=[item for item in snapshot['channels'].values() if item.get('category_id')==category.id and normalized(item['name'])==normalized(rule['create_name'])]
        if conflicts:
            issues.append(dict(key=key,status='create_name_conflict',message='같은 이름의 다른 종류 채널이 있어 중복 생성하지 않습니다.'))
            continue
        me=getattr(guild,'me',None)
        if me is None or not category.permissions_for(me).manage_channels:
            issues.append(dict(key=key,status='create_forbidden',message='카테고리의 채널 관리 권한이 없어 생성하지 못했습니다.'))
            continue
        try:
            factory=guild.create_text_channel if rule['kind']=='text' else guild.create_voice_channel
            channel=await factory(rule['create_name'],category=category,overwrites=dict(category.overwrites),reason='Nexus 빈 공개 설정의 채널 자동 생성')
            snapshot['channels'][channel.id]=dict(id=channel.id,name=channel.name,kind=rule['kind'],category_id=category.id,category_name=category.name)
            created[key]=dict(id=channel.id,category_id=category.id,synced=False)
            try:
                await channel.edit(sync_permissions=True,reason='Nexus 자동 생성 채널의 카테고리 권한 동기화')
                created[key]['synced']=True
            except Exception as error:
                issues.append(dict(key=key,status='permission_sync_failed',message='생성 시 카테고리 권한을 복사했지만 동기화 재확인이 필요합니다.',error=type(error).__name__))
            LOGGER.info('채널 자동 생성: %s · %s (%s) · 카테고리 %s',key,channel.name,channel.id,category.name)
        except Exception as error:
            if not isinstance(error,(discord.Forbidden,discord.NotFound)):
                created[key]=dict(id=None,category_id=category.id,name=rule['create_name'],synced=False,unknown=True)
            issues.append(dict(key=key,status='create_failed',message='채널 생성 API가 실패해 빈 값으로 유지합니다.',error=type(error).__name__))
    for key,record in created.items():
        if record.get('synced') or key in pending:
            continue
        if record.get('unknown') and key in discovered:
            record.update(id=int(discovered[key]),unknown=False)
        channel=next((item for category in guild.categories for item in category.channels if item.id==record.get('id')),None)
        if channel is None:
            continue
        try:
            await channel.edit(sync_permissions=True,reason='Nexus 자동 생성 채널 권한 동기화 재시도')
            record['synced']=True
        except Exception as error:
            issues.append(dict(key=key,status='permission_sync_failed',message='이전 자동 생성 채널의 권한 동기화를 재시도하지 못했습니다.',error=type(error).__name__))
    return issues


async def auto_configure(guild,path=CONFIG_PATH):
    """서버 캐시 확인·채널 생성·공개 설정 반영 후 런처에 결과를 알린다."""
    path=Path(path)
    async with startup_file_lock(path):
        snapshot=snapshot_guild(guild)
        config,rules=await asyncio.to_thread(load_discovery_settings,snapshot,path)
        created=await asyncio.to_thread(previous_created,path)
        creation_issues=await create_missing_channels(guild,snapshot,config,rules,created)
        config,report=await asyncio.to_thread(reconcile_unlocked,snapshot,path,creation_issues,created)
    for key,value in report['filled'].items():
        LOGGER.info('공개 설정 자동 입력: %s=%s',key,value)
    for issue in report['issues']:
        if issue['status']!='not_found':
            LOGGER.warning('공개 설정 확인 필요: %s · %s · %s',issue['key'],issue['message'],issue.get('actual',issue.get('value',issue.get('candidates',''))))
    LOGGER.info('공개 설정 검사 완료: 자동 입력 %s개 · 확인 항목 %s개 · data/config-discovery-report.json',len(report['filled']),len(report['issues']))
    return config
