"""Gateway 접속이나 DB 초기화 없이 봇 인증으로 서버 구성 목록을 가져온다."""

import argparse
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import discord

ROOT = Path(__file__).resolve().parent


def label(value):
    """Markdown 표의 구분자와 줄바꿈을 안전하게 표시한다."""
    return str(value).replace('|','\\|').replace('\n',' ')


async def export_inventory(token, guild_id):
    """기존 봇의 Gateway 연결을 건드리지 않고 역할과 채널을 읽어 파일로 저장한다."""
    async with discord.Client(intents=discord.Intents.none()) as client:
        await client.login(token)
        guild = await client.fetch_guild(guild_id)
        roles, channels = await asyncio.gather(guild.fetch_roles(),guild.fetch_channels())
        categories = sorted((channel for channel in channels if isinstance(channel,discord.CategoryChannel)),key=lambda item:item.position)
        ordinary = [channel for channel in channels if not isinstance(channel,discord.CategoryChannel)]
        data = dict(guild_id=str(guild.id),guild_name=guild.name,
            fetched_at=datetime.now(ZoneInfo('Asia/Seoul')).isoformat(),
            roles=[dict(id=str(role.id),name=role.name,position=role.position,color=f'#{role.color.value:06X}',managed=role.managed)
                   for role in sorted(roles,key=lambda item:item.position,reverse=True)],
            categories=[dict(id=str(category.id),name=category.name,position=category.position,
                channel_ids=[str(channel.id) for channel in sorted(ordinary,key=lambda item:item.position) if channel.category_id==category.id]) for category in categories],
            channels=[dict(id=str(channel.id),name=channel.name,type=channel.type.name,position=channel.position,
                category_id=str(channel.category_id) if channel.category_id else None)
                for channel in sorted(ordinary,key=lambda item:(item.category_id or 0,item.position))])
    folder = ROOT/'data/server_inventory'
    folder.mkdir(parents=True,exist_ok=True)
    json_path, markdown_path = folder/'inventory.json',folder/'inventory.md'
    json_path.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    lines = [f'# {label(data["guild_name"])} 서버 구성',f'\n서버 ID: `{guild_id}`',
        f'\n가져온 시각: {data["fetched_at"]}',
        f'\n역할 {len(roles)}개 · 카테고리 {len(categories)}개 · 카테고리를 제외한 채널 {len(ordinary)}개',
        '\n## 역할\n','| 이름 | ID | 색상 | 순서 |','|---|---|---|---:|']
    lines.extend(f'| {label(role["name"])} | `{role["id"]}` | `{role["color"]}` | {role["position"]} |' for role in data['roles'])
    lines.append('\n## 카테고리별 채널\n')
    for category in [*data['categories'],dict(id=None,name='카테고리 없음')]:
        lines.extend([f'### {label(category["name"])}'+(f' · `{category["id"]}`' if category['id'] else ''),'',
                      '| 채널 | 종류 | ID |','|---|---|---|'])
        lines.extend(f'| {label(channel["name"])} | {channel["type"]} | `{channel["id"]}` |' for channel in data['channels'] if channel['category_id']==category['id'])
        lines.append('')
    markdown_path.write_text('\n'.join(lines)+'\n',encoding='utf-8')
    print(json.dumps(dict(server=data['guild_name'],roles=len(roles),categories=len(categories),channels=len(ordinary),
        markdown=str(markdown_path),json=str(json_path)),ensure_ascii=False))


def main():
    """공개 서버 ID와 허용한 기존 토큰으로 읽기 전용 수집만 실행한다."""
    parser = argparse.ArgumentParser()
    parser.add_argument('--load-env',action='store_true')
    args = parser.parse_args()
    from util.public_config import load_public_config
    config = load_public_config(ROOT/'config.json')
    token = os.getenv('NEXUS_BOT_TOKEN','').strip()
    if not token and args.load_env:
        from dotenv import dotenv_values
        token = (dotenv_values(ROOT/'.env').get('NEXUS_BOT_TOKEN') or '').strip()
    if not token:
        raise ValueError('NEXUS_BOT_TOKEN 환경변수 또는 --load-env가 필요합니다.')
    asyncio.run(export_inventory(token,int(config['NEXUS_GUILD_ID'])))


if __name__=='__main__':
    main()
