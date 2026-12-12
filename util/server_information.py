"""실제 서버 구성을 관리자용 트리 문서와 길이 제한 메시지로 만든다."""

from datetime import datetime
import json
from pathlib import Path
import re
import unicodedata
from zoneinfo import ZoneInfo

ROOT=Path(__file__).resolve().parents[1]
KST=ZoneInfo('Asia/Seoul')
DIVIDER='━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━'


def plain(value):
    """이름의 줄바꿈·제어 문자·코드 블록 종료 문자를 표시용 문자로 바꾼다."""
    return ''.join(' ' if unicodedata.category(char)=='Cc' else char for char in str(value)).replace('`','ˋ')


def normalized(value):
    """역할 이름의 이모지·구분자·대소문자·악센트 차이를 제외한다."""
    value=str(value).replace('ㅣ','').replace('丨','').replace('|','')
    return ''.join(char for char in unicodedata.normalize('NFKD',value).casefold() if char.isalnum())


def settings(public):
    """토큰 파일과 무관한 공개 표시 설정만 읽는다."""
    path=ROOT/str(public.get('SERVER_INFORMATION_CONFIG_PATH') or 'config/server_information.json')
    path=path.resolve()
    if not path.is_relative_to(ROOT) or any(word in path.name.lower() for word in ('secret','.env','credential','token')):
        raise ValueError('서버 정보 표시 설정은 프로젝트 내부 공개 JSON을 지정하세요.')
    return json.loads(path.read_text(encoding='utf-8-sig'))


def separator_info(role,config):
    """구분선 역할의 ID·장식·제목만 읽어 그룹과 위아래 방향을 결정한다."""
    hierarchy=config.get('hierarchy',{})
    explicit=next((item for item in hierarchy.get('separator_roles',[]) if str(item.get('role_id'))==str(role.id)),None)
    marks='━─═┄┅┈┉╌╍▬▰_-=~⎯—–―'
    border='['+re.escape(marks)+']'
    text=role.name.strip()
    decorated=bool(re.match(border+r'{2,}',text) and re.search(border+r'{2,}$',text))
    if not text.strip(marks+' '):decorated=len(text)>=3
    if not explicit and not decorated:return None
    title=plain(role.name).strip()
    title=title.strip(' '+marks+'[]【】<>〈〉《》|ㅣ丨')
    aliases={normalized(name):group['name'] for group in config.get('role_groups',[])
        for name in [group['name'],*group.get('separator_names',[])]}
    if explicit and explicit.get('group'):
        group=explicit['group']
    else:
        group=aliases.get(normalized(title),title or '기타')
    direction=(explicit or {}).get('direction') or hierarchy.get('separator_directions',{}).get(group) or hierarchy.get('default_separator_direction','above')
    if direction not in ('above','below'):
        raise ValueError('구분선 방향은 above 또는 below를 사용하세요.')
    return dict(name=group,direction=direction)


def role_groups(guild,public,config):
    """실제 역할 계층에서 구분선 사이 구간을 분류하고 구분선 자체는 제외한다."""
    roles=sorted(guild.roles,reverse=True)
    boundaries=[]
    for index,role in enumerate(roles):
        if role.is_default():continue
        separator=separator_info(role,config)
        if separator:boundaries.append((index,separator))
    groups={}
    # 구분선에 위쪽 그룹을 닫는 방식과 아래쪽 그룹을 여는 방식을 함께 지원한다.
    edges=[(-1,None),*boundaries,(len(roles),None)]
    for offset in range(len(edges)-1):
        start,upper=edges[offset];end,lower=edges[offset+1]
        if upper and upper['direction']=='below':name=upper['name']
        elif lower and lower['direction']=='above':name=lower['name']
        else:name='기타'
        for role in roles[start+1:end]:
            group='기타' if role.is_default() else name
            groups.setdefault(group,[]).append(dict(id=role.id,name=plain(role.name),position=role.position,permissions=role.permissions.value))
    return [dict(name=name,roles=items) for name,items in groups.items() if items]


def channel_data(channel,guild,threads):
    """채널 종류·기본 공개 여부·권한 동기화·활성 스레드를 표시 자료로 만든다."""
    kind=getattr(channel.type,'name',str(channel.type))
    marker={'text':'#','news':'▣','voice':'♪','stage_voice':'♪','forum':'▤','media':'▤'}.get(kind,'#')
    private=not channel.permissions_for(guild.default_role).view_channel
    unsynced=channel.category_id is not None and not channel.permissions_synced
    return dict(id=channel.id,name=plain(channel.name),kind=kind,marker=marker,private=private,unsynced=unsynced,
        threads=[dict(id=thread.id,name=plain(thread.name),private=private or getattr(thread.type,'name','')=='private_thread')
            for thread in sorted(threads,key=lambda item:item.id) if thread.parent_id==channel.id and not thread.archived])


def snapshot(guild,public,config,threads):
    """멤버·역할·채널 캐시로 구성 지문을 만들며 갱신 시각은 지문에서 제외한다."""
    ordinary=[channel for channel in guild.channels if getattr(channel.type,'name','')!='category']
    categories=sorted(guild.categories,key=lambda item:(item.position,item.id))
    groups=[]
    for category in categories:
        groups.append(dict(id=category.id,name=plain(category.name),private=not category.permissions_for(guild.default_role).view_channel,
            channels=[channel_data(channel,guild,threads) for channel in category.channels]))
    ungrouped=[channel_data(channel,guild,threads) for channel in ordinary if channel.category_id is None]
    if ungrouped:groups.append(dict(id=None,name='카테고리 없음',private=False,channels=ungrouped))
    bots=sum(member.bot for member in guild.members)
    owner=guild.owner or guild.get_member(guild.owner_id)
    types=[getattr(channel.type,'name','') for channel in ordinary]
    return dict(id=guild.id,name=plain(guild.name),owner=plain(owner) if owner else str(guild.owner_id),owner_id=guild.owner_id,
        created_at=guild.created_at.astimezone(KST).strftime('%Y/%m/%d %H:%M:%S KST'),
        member_count=len(guild.members),human_count=len(guild.members)-bots,bot_count=bots,
        role_count=len(guild.roles),category_count=len(categories),channel_count=len(ordinary),
        text_count=types.count('text'),voice_count=types.count('voice')+types.count('stage_voice'),
        news_count=types.count('news'),forum_count=types.count('forum')+types.count('media'),
        thread_count=sum(not thread.archived for thread in threads),role_groups=role_groups(guild,public,config),
        categories=groups,show_ids=bool(config.get('show_ids',False)))


def lines_for(data,updated_at):
    """요청한 연결선과 기호로 서버 기본 정보·역할·채널 트리를 작성한다."""
    stamp=datetime.fromtimestamp(updated_at,KST).strftime('%Y/%m/%d %H:%M:%S KST')
    lines=[DIVIDER,'      NEXUS SERVER INFORMATION',DIVIDER,'',
        '┌─ 서버 기본 정보','│',f'├─ 서버 이름 : {data["name"]}',f'├─ 서버 ID   : {data["id"]}',
        f'├─ 소유자    : {data["owner"]} ({data["owner_id"]})',f'├─ 생성일    : {data["created_at"]}',f'└─ 갱신일    : {stamp}',
        '', '┌─ 서버 통계','│',f'├─ 전체 멤버   : {data["member_count"]}명',f'│  ├─ 사용자   : {data["human_count"]}명',
        f'│  └─ 봇       : {data["bot_count"]}개','│',f'├─ 역할        : {data["role_count"]}개',
        f'├─ 카테고리    : {data["category_count"]}개',f'├─ 전체 채널   : {data["channel_count"]}개',
        f'│  ├─ 텍스트   : {data["text_count"]}개',f'│  ├─ 음성     : {data["voice_count"]}개',
        f'│  ├─ 공지     : {data["news_count"]}개',f'│  └─ 포럼     : {data["forum_count"]}개','│',
        f'└─ 스레드      : {data["thread_count"]}개 (봇이 열람 가능한 활성 스레드)',
        '',DIVIDER,'            ROLE LIST',DIVIDER,'']
    groups=data['role_groups']
    for index,group in enumerate(groups):
        last=index==len(groups)-1
        lines.append(('┌─ ' if index==0 else '└─ ' if last else '├─ ')+group['name'])
        prefix='   ' if last else '│  '
        for number,role in enumerate(group['roles']):
            suffix=f' ({role["id"]})' if data['show_ids'] else ''
            lines.append(prefix+('└─ ' if number==len(group['roles'])-1 else '├─ ')+'◆ '+role['name']+suffix)
        if not last:lines.append('│')
    lines.extend(['',DIVIDER,'           CHANNEL TREE',DIVIDER,''])
    categories=data['categories']
    for index,category in enumerate(categories):
        last=index==len(categories)-1
        suffix=f' ({category["id"]})' if data['show_ids'] and category['id'] else ''
        lines.append(('┌─ ' if index==0 else '└─ ' if last else '├─ ')+'📁 '+('🔒 ' if category['private'] else '')+category['name']+suffix)
        prefix='   ' if last else '│  '
        for number,channel in enumerate(category['channels']):
            final=number==len(category['channels'])-1
            suffix=f' ({channel["id"]})' if data['show_ids'] else ''
            marks=('🔒 ' if channel['private'] else '')+('◇ ' if channel['unsynced'] else '')
            lines.append(prefix+('└─ ' if final else '├─ ')+marks+channel['marker']+' '+channel['name']+suffix)
            stem=prefix+('   ' if final else '│  ')
            for position,thread in enumerate(channel['threads']):
                suffix=f' ({thread["id"]})' if data['show_ids'] else ''
                lines.append(stem+('└─ ' if position==len(channel['threads'])-1 else '├─ ')+'↳ '+('🔒 ' if thread['private'] else '')+thread['name']+suffix)
        if not last:lines.append('│')
    lines.extend(['', '기호: 📁 카테고리 · # 텍스트 · ♪ 음성/무대',
        '      ▣ 공지 · ▤ 포럼 · ↳ 활성 스레드', '      ◆ 역할 · 🔒 기본 비공개 · ◇ 권한 동기화 안 됨',
        '',DIVIDER,'             END OF DATA',DIVIDER])
    return lines


def message_parts(lines,guild_id):
    """코드 블록·페이지 꼬리말·UTF-16 길이까지 포함해 2천 자 이내로 분할한다."""
    chunks=[];current=[];size=0
    # 이모지는 Discord 글자 수 계산에서 두 단위가 될 수 있어 여유를 확보한다.
    for raw in lines:
        line=plain(raw)
        while len(line.encode('utf-16-le'))//2>1800:
            cut=0;units=0
            for char in line:
                count=len(char.encode('utf-16-le'))//2
                if units+count>1800:break
                units+=count;cut+=1
            head,line=line[:cut],line[cut:]
            if current:chunks.append('\n'.join(current));current=[];size=0
            chunks.append(head)
        length=len(line.encode('utf-16-le'))//2+1
        if current and size+length>1800:
            chunks.append('\n'.join(current));current=[];size=0
        current.append(line);size+=length
    if current:chunks.append('\n'.join(current))
    return [f'```text\n{body}\n```\n-# NEXUS_INFO:{guild_id} · {index+1}/{len(chunks)}' for index,body in enumerate(chunks)]


def message_page(content,guild_id):
    """봇 소유 메시지 중 이 서버 정보 보고서의 페이지 번호만 식별한다."""
    match=re.search(r'\n-# NEXUS_INFO:'+str(guild_id)+r' · ([0-9]+)/([0-9]+)$',content)
    return int(match[1])-1 if match else None
