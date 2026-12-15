"""토큰을 받지 않는 공개 JSON 설정과 원자적 저장을 제공한다."""

import json
import os
import tempfile
from pathlib import Path
from util.bot_instance_lock import NexusInstanceLock

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
RETIRED_LOG_CHANNELS = frozenset({
    'MESSAGE_LOG_CHANNEL_ID', 'COMMAND_LOG_CHANNEL_ID',
    'PUNISHMENT_CHANNEL_ID', 'ELECTION_LOG_CHANNEL_ID',
})


def retired_setting(key):
    """폐지 기관과 DB 로그 전환으로 사용하지 않는 채널을 실행 설정에서 제외한다."""
    if key in RETIRED_LOG_CHANNELS:return True
    kept={'ELECTION_BALLOT_CHANNEL_ID','ELECTION_DEBATE_VOICE_CHANNEL_ID',
          'ELECTION_PRESIDENT_ROLE_ID','ELECTION_ADVERTISING_CATEGORY_ID','ELECTION_CANDIDATES_CHANNEL_ID'}
    return (key.startswith('ELECTION_') and key not in kept) or key in {
        'CIVIL_SERVANT_ROLE_ID','LEGISLATOR_ROLE_ID','LOCAL_CIVIL_SERVANT_ROLE_ID'}


def validate_public_config(values):
    """공개 설정에 토큰·비밀번호 성격의 키가 섞이지 않도록 검사한다."""
    if not isinstance(values, dict):
        raise ValueError("config.json 최상위 값은 JSON 객체여야 합니다.")
    for key, value in values.items():
        if any(word in key.upper() for word in ("TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")):
            raise ValueError("비밀 설정은 config.json에 저장하지 말고 환경변수 또는 .env에 두세요.")
        if isinstance(value, dict):
            validate_public_config(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    validate_public_config(item)
    return values


def load_public_config(path=CONFIG_PATH):
    """환경 파일을 열지 않고 공개 JSON만 읽어 ID 숫자를 문자열로 정규화한다."""
    root,documents=public_documents(path)
    values={}
    for target,document in documents.items():
        if target==root:continue
        for key,value in document.items():
            if key=='includes':continue
            if key in values:raise ValueError(f'공개 설정 키가 여러 파일에 중복되었습니다: {key}')
            values[key]=value
    # Starter의 구 단일 파일 3방향 병합이 남긴 로컬 변경은 우선 보존한다.
    values.update({key:value for key,value in documents[root].items() if key!='includes'})
    return {key: str(value) if isinstance(value, (int, float)) else "" if value is None else value
            for key, value in values.items() if not retired_setting(key)}


def public_documents(path):
    """동일 프로젝트 안의 명시된 공개 JSON 파일만 읽고 순환·비밀 경로를 거부한다."""
    root=Path(path).resolve();documents={}
    def visit(target):
        """중복으로 포함된 파일이나 비밀 이름을 읽기 전에 차단한다."""
        target=target.resolve()
        if not target.is_relative_to(root.parent) or target.suffix.lower()!='.json' or any(word in target.name.lower() for word in ('secret','env','token','password','credential')):
            raise ValueError('공개 설정 includes에는 프로젝트 내부의 공개 JSON만 지정하세요.')
        if target in documents:raise ValueError('공개 설정 includes가 중복되거나 순환합니다.')
        document=validate_public_config(json.loads(target.read_text(encoding='utf-8-sig')))
        documents[target]=document
        includes=document.get('includes',[])
        if not isinstance(includes,list) or any(not isinstance(item,str) for item in includes):raise ValueError('includes는 JSON 경로 목록이어야 합니다.')
        for relative in includes:visit(target.parent/relative)
    visit(root)
    return root,documents


def setting_group(key):
    """새 공개 설정을 기존 분류 파일에 자동 배치한다."""
    if key.endswith(('ROLE_ID','ROLE_IDS')) or '_ROLE_' in key:return 'roles'
    if key.endswith(('CHANNEL_ID','CATEGORY_ID')) or '_CHANNEL_' in key or key.startswith(('TERMINAL_CHANNEL_','QUEST_CHANNEL_')):return 'channels'
    if key.startswith('TICKET_'):return 'tickets'
    if key.endswith(('_PATH','_DIR','_FOLDER')):return 'paths'
    if key.startswith(('NATION_','REPUBLIC_')):return 'nation'
    return 'server'


def atomic_public_json(path,values):
    """하나의 공개 문서를 같은 디렉터리의 임시 파일로 원자적 저장한다."""
    validate_public_config(values)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".public-config-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(values, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()
    return values


def update_public_config(changes,path=CONFIG_PATH,remove_keys=()):
    """키가 원래 속한 분할 파일에 저장하고 레거시 단일 파일도 계속 지원한다."""
    if 'includes' in changes or 'includes' in remove_keys:raise ValueError('includes 구성은 파일에서 직접 편집하세요.')
    path=Path(path).resolve()
    with NexusInstanceLock(path.with_suffix('.lock'),message='공개 설정을 다른 작업이 변경 중입니다. 잠시 후 다시 시도해주세요.'):
        root,documents=public_documents(path)
        owners={key:target for target,document in documents.items() for key in document if key!='includes'}
        owners.update({key:root for key in documents[root] if key!='includes'})
        load_public_config(path);changed=set()
        for key in remove_keys:
            if key in owners:documents[owners[key]].pop(key,None);changed.add(owners[key])
        for key,value in validate_public_config(dict(changes)).items():
            target=owners.get(key)
            if target is None:
                group=root.parent/'config'/f'{setting_group(key)}.json'
                target=group if group in documents else root
            documents[target][key]=value;changed.add(target)
        for target in sorted(changed):atomic_public_json(target,documents[target])
    return load_public_config(path)
