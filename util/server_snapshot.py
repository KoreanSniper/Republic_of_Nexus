"""Discord 서버 구성과 권한을 읽기 전용 JSON 스냅샷으로 보관한다."""

from datetime import datetime,timezone
import json
import os
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo

import discord

CHANNEL_TYPES={0:'text',2:'voice',4:'category',5:'news',10:'news_thread',11:'public_thread',12:'private_thread',13:'stage_voice',14:'directory',15:'forum',16:'media'}


def permission_bits(value):
    """알려진 권한 이름과 원본 비트값을 함께 보존하여 새 권한도 유실하지 않는다."""
    number=int(value or 0)
    return dict(value=str(number),enabled=[name for name,enabled in discord.Permissions(number) if enabled])


def normalized_overwrites(rows):
    """카테고리 동기화를 순서와 무관하게 비교할 수 있는 권한 목록을 만든다."""
    return sorted((str(row['id']),int(row['type']),str(int(row.get('allow',0))),str(int(row.get('deny',0)))) for row in rows)


def build_snapshot(guild,roles,channels,stamp=None):
    """REST 응답만으로 채널 계층·역할 권한·개별 덮어쓰기·동기화 상태를 구성한다."""
    now=stamp or datetime.now(timezone.utc)
    categories={str(channel['id']):channel for channel in channels if channel['type']==4}
    channel_rows=[]
    for source in sorted(channels,key=lambda item:(str(item.get('parent_id') or ''),item.get('position',0),int(item['id']))):
        row=dict(source)
        row['type_name']=CHANNEL_TYPES.get(source['type'],f"unknown_{source['type']}")
        parent=categories.get(str(source.get('parent_id')))
        row['permissions_synced']=normalized_overwrites(source.get('permission_overwrites',[]))==normalized_overwrites(parent.get('permission_overwrites',[])) if parent else None
        row['permission_overwrites']=[dict(overwrite,
            target_type='role' if int(overwrite['type'])==0 else 'member',
            allow_permissions=permission_bits(overwrite.get('allow',0))['enabled'],
            deny_permissions=permission_bits(overwrite.get('deny',0))['enabled']) for overwrite in source.get('permission_overwrites',[])]
        channel_rows.append(row)
    role_rows=[]
    for source in sorted(roles,key=lambda item:(-item.get('position',0),int(item['id']))):
        row=dict(source);row['permission_names']=permission_bits(source.get('permissions',0))['enabled']
        row['color_hex']=f"#{int(source.get('color',0)):06X}";role_rows.append(row)
    guild_metadata={key:value for key,value in guild.items() if key not in ('roles','emojis','stickers','voice_states','members','presences','threads','channels')}
    return dict(schema_version=1,status='saved',fetched_at=now.isoformat(),
        fetched_at_kst=now.astimezone(ZoneInfo('Asia/Seoul')).isoformat(),guild=guild_metadata,
        summary=dict(roles=len(role_rows),categories=len(categories),channels=len(channels)-len(categories),
            role_overwrites=sum(int(item['type'])==0 for channel in channels for item in channel.get('permission_overwrites',[])),
            member_overwrites=sum(int(item['type'])==1 for channel in channels for item in channel.get('permission_overwrites',[]))),
        roles=role_rows,categories=[dict(id=ident,name=category['name'],position=category.get('position',0),
            channel_ids=[str(row['id']) for row in sorted(channels,key=lambda item:(item.get('position',0),int(item['id']))) if str(row.get('parent_id'))==ident]) for ident,category in sorted(categories.items(),key=lambda item:(item[1].get('position',0),int(item[0])))],
        channels=channel_rows,scope=dict(messages=False,members=False,active_threads=False,archived_threads=False,
            effective_member_permissions=False,notes='채널별 권한 덮어쓰기와 역할의 기본 권한을 저장합니다. 사용자별 최종 유효 권한은 계산하지 않습니다.'))


async def fetch_snapshot(token,guild_id):
    """Gateway·운영 DB를 열지 않고 인증된 GET 요청으로만 현재 구성을 가져온다."""
    async with discord.Client(intents=discord.Intents.none()) as client:
        await client.login(token)
        # 원시 응답을 사용하여 라이브러리가 아직 모르는 채널 종류도 보존한다.
        guild=await client.http.request(discord.http.Route('GET','/guilds/{guild_id}',guild_id=guild_id))
        roles=await client.http.request(discord.http.Route('GET','/guilds/{guild_id}/roles',guild_id=guild_id))
        channels=await client.http.request(discord.http.Route('GET','/guilds/{guild_id}/channels',guild_id=guild_id))
    return build_snapshot(guild,roles,channels)


def save_snapshot(data,path):
    """수집을 모두 마친 뒤 원자적으로 교체하고 직전 스냅샷을 별도 보관한다."""
    path=Path(path).resolve();path.parent.mkdir(parents=True,exist_ok=True)
    if path.is_file():
        previous=json.loads(path.read_text(encoding='utf-8-sig'))
        if previous.get('status')=='saved':
            archive=path.parent.parent/'backup/server-layout'
            archive.mkdir(parents=True,exist_ok=True)
            stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
            (archive/f'{stamp}.json').write_text(json.dumps(previous,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,prefix='.server-layout-',suffix='.tmp',delete=False) as stream:
            temporary=Path(stream.name);json.dump(data,stream,ensure_ascii=False,indent=2);stream.write('\n');stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
    finally:
        if temporary and temporary.exists():temporary.unlink()
    return path
