"""실제 등록 명령의 권한·인자·사용법과 관리자 실행 채널을 통합한다."""

import inspect

import discord
from discord import app_commands

from util.public_config import load_public_config
from util.tickets import ticket_staff

ADMIN_PREFIXES=('제재 ','이벤트 ','메시지 ')
ADMIN_NAMES={'로그','청소','tts 등록','임베드만들기','버튼만들기','선택메뉴만들기',
    '처벌권한설정','처벌권한목록','처벌취소','금지어 추가','금지어 삭제','금지어 예외추가','금지어 예외삭제',
    '채팅관리 활성화','채팅검토 확인','채팅검토 정정'}
PUBLIC_MENUS={'메시지 신고','사용자 신고','프로필 보기'}
PARAMETERS={
    'user':'대상 서버 사용자. 생략 가능한 조회 명령에서는 본인을 조회합니다.',
    'message':'대상에게 전달할 경고문입니다. Embed DM에 그대로 들어갑니다.',
    'reason':'집행·변경 사유입니다. 기록에 남기며 생략할 수 있습니다.',
    'time':'형기입니다. 예: 1D 2H 30M, 1Mo=30일, 무기징역은 -1.',
    'nex':'지급·송금·징수할 Nex 정수 금액입니다.',
    'kind':'처리할 종류를 목록에서 선택하세요.',
    'count':'처리 수량입니다.', 'scope':'지역 또는 공화국 중 조회 범위를 선택하세요.',
    'name':'지역 이름 또는 번호입니다. 생략하면 본인의 등록 거주지입니다.',
    'content':'작성할 공약·행사 설명 등 명령에 맞는 본문입니다.',
    'candidate':'후보 목록에서 확인한 후보자의 고유 ID입니다.',
    'region':'열람할 10개 행정구역 중 하나를 선택하세요.',
    'stock':'거래하거나 그래프로 볼 종목입니다. 그래프에서 생략하면 NEX15를 표시합니다.',
    'mp3':'대기열에 추가할 MP3 첨부 파일입니다. YouTube 링크와 동시에 입력할 수 없습니다.',
    'youtube':'추가할 YouTube 영상 링크입니다. MP3 파일과 정확히 하나만 입력하세요.',
    '번호':'대기열에 표시된 삭제 대상 곡 번호입니다.',
    '메시지':'음성으로 읽을 본문입니다. 본인의 TTS 설정을 적용합니다.',
    '채팅채널':'자동 TTS가 읽을 채팅 채널입니다. 봇 메시지는 읽지 않습니다.',
    '음성채널':'자동 TTS를 출력할 음성 채널입니다.',
    '명령어':'상세 도움말을 볼 명령 이름입니다. 예: 계좌 송금. 생략하면 전체 목록을 표시합니다.',
    '채널':'완성한 제작 메시지를 게시할 텍스트 채널입니다.',
    '메시지링크':'편집할 기존 본인 제작물의 Discord 메시지 링크입니다. 생략하면 새 초안을 만듭니다.',
    '이벤트번호':'이벤트 Embed 하단에 표시된 고유 번호입니다.',
}


def is_admin_path(path):
    """등록 명령 이름에 대응하는 관리 명령 여부를 판별한다."""
    return path not in PUBLIC_MENUS and (path in ADMIN_NAMES or path.startswith(ADMIN_PREFIXES))


def permission_label(path):
    """실제 기능별 권한 구분을 시민이 읽을 수 있는 문장으로 반환한다."""
    if path=='tts 등록':return '관리자 전용: 서버 소유자·Discord 관리자'
    if path=='청소':return '관리자 전용: 국왕·지정 관리자 역할'
    if path.startswith('제재 '):return '관리자 전용: 해당 제재의 집행 권한 필요'
    if is_admin_path(path):return '관리자 전용: 국왕·지정 관리자 역할·Discord 관리자'
    if path in ('메시지 신고','사용자 신고','도움말'):return '일반: 지정 서버 사용자'
    if path=='프로필 보기' or path.startswith('프로필 '):return '일반: 조회 대상은 등록 시민, 설정·초기화는 본인만 가능'
    if path.startswith(('선거 ','혁명 ')):return '일반: 시민권 필요, 출마·투표·개최 자격은 별도 확인'
    if path.startswith(('계좌 ','상품 ','우편함 ','퀘스트 ')) or path in ('일하기','출첵','출석체크','출석복구'):return '일반: 시민권 또는 활성 시민 계좌 필요'
    if path in ('주식 구매','주식 판매'):return '일반: 시민권 역할과 거래 가능한 계좌 필요'
    if path.startswith(('음악 ','tts ')) or path in ('사운드보드','라디오','국가','orbit초대','orbit추방'):return '일반: 서버 사용자, 재생·제어 시 음성채널 조건 확인'
    return '일반: 지정 서버 사용자, 조회 대상·거주지 조건은 기능별 확인'


def command_path(interaction):
    """명령 처리기 호출 전에도 Discord 데이터에서 그룹과 하위 명령을 읽는다."""
    data=interaction.data or {};parts=[data.get('name','')];options=data.get('options',[])
    while options and options[0].get('type') in (1,2):
        parts.append(options[0]['name']);options=options[0].get('options',[])
    return ' '.join(parts)


def is_staff(member,values):
    """국왕·지정 관리자 역할·Discord 관리자에게 관리 기능을 허용한다."""
    roles=[int(value) for value in values.get('TICKET_ADMIN_ROLE_IDS',[]) if str(value).isdigit()]
    return not member.bot and (member.guild_permissions.administrator or ticket_staff(member,roles))


def require_admin(interaction,values,target_guild):
    """채널 위치와 무관하게 관리자 신분과 지정 서버를 요구한다."""
    if interaction.guild_id!=target_guild or not isinstance(interaction.user,discord.Member) or not is_staff(interaction.user,values):
        raise ValueError('지정 서버의 관리자 또는 국왕만 사용할 수 있습니다.')


def leaf_commands(tree,guild):
    """실제 지정 서버에 등록되는 명령만 펼쳐 반환한다."""
    result=[]
    for command in tree.get_commands(guild=guild):
        if isinstance(command,app_commands.Group):result.extend(item for item in command.walk_commands() if isinstance(item,app_commands.Command))
        else:result.append(command)
    return sorted(result,key=lambda item:item.qualified_name)


def parameter_description(command,parameter):
    """명령 문맥과 선택지·필수 여부를 반영한 인자 설명을 만든다."""
    path=command.qualified_name;name=parameter.name
    if path=='명언':return '필수 · 이미지에 넣을 문구입니다. 1~2000자이며 실행자의 서버 닉네임·사용자명을 표시합니다.'
    if path=='제재 감형':return '필수 · 취소할 처벌 번호를 입력하세요. 예: 000029. 자동완성에서 선택하거나 번호·대상·종류·사유로 검색할 수 있습니다.'
    if name=='count' and path=='청소':text='삭제할 최근 메시지 수입니다. 1~100개만 입력할 수 있습니다.'
    elif name=='count' and path=='제재 감형':text='경고는 취소 횟수, 벌금은 차감 Nex, 감옥은 줄일 시간입니다. 생략하면 해당 종류 전체 해제.'
    elif name=='count' and path.startswith('주식 '):text='거래할 정수 주식 수입니다. 생략하면 수량 입력창을 엽니다.'
    elif name=='name' and path.startswith('혁명 '):text='개최할 가상 혁명의 이름입니다.'
    else:text=PARAMETERS.get(name,PARAMETERS.get(parameter.display_name,f'{parameter.display_name}에 사용할 값을 입력하세요.'))
    return ('필수 · ' if parameter.required else '선택 · ')+text


def apply_command_guide(tree,guild):
    """등록 전 명령 설명에 관리자 여부를 표시하고 모든 인자 설명을 채운다."""
    for command in leaf_commands(tree,guild):
        path=command.qualified_name;admin=is_admin_path(path)
        command.extras['admin_only']=admin
        command.extras['permission']=permission_label(path)
        if isinstance(command,app_commands.ContextMenu):continue
        original=command.extras.setdefault('action_description',command.description)
        if path=='제재 벌금':original='벌금을 부과하고 가능한 금액을 징수하며 나머지는 미납으로 기록합니다.'
        command.extras['action_description']=original
        command.description=(('[관리자 전용] ' if admin else '[일반] ')+original)[:100]
        app_commands.describe(**{parameter.name:parameter_description(command,parameter)[:100] for parameter in command.parameters})(command)


def command_entry(command):
    """문서와 도움말에서 같은 사용법·인자·권한 정보를 사용한다."""
    context=isinstance(command,app_commands.ContextMenu)
    permission=command.extras.get('permission','기능별 이용 조건 확인')
    if context:
        target='메시지' if command.type==discord.AppCommandType.message else '사용자'
        return dict(name=command.qualified_name,usage=f'{target} 우클릭 → 앱 → {command.name}',permission=permission,
            description=inspect.getdoc(command.callback) or '선택한 대상을 처리합니다.',parameters=[])
    args=[f'<{p.display_name}>' if p.required else f'[{p.display_name}]' for p in command.parameters]
    params=[]
    for parameter in command.parameters:
        text=parameter.description
        if parameter.choices:text+=' 선택지: '+', '.join(choice.name for choice in parameter.choices)
        params.append((parameter.display_name,text))
    return dict(name=command.qualified_name,usage=('/'+command.qualified_name+' '+' '.join(args)).strip(),
        permission=permission,description=command.extras.get('action_description',command.description),parameters=params)
