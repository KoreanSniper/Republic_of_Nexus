"""Gateway·운영 DB 없이 지역 카테고리에 퀘스트 포럼을 준비한다."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import unicodedata
from types import SimpleNamespace

import discord
from util.public_config import load_public_config,update_public_config

ROOT=Path(__file__).resolve().parent
REGIONS=('Nexus','Arden','Velois','Lumière','Monterre','Serein','Valen','Norvel','Ester','Solea')
NAME='📜ㅣ퀘스트게시판'


def normalized(value):
    """장식·악센트·구분자 차이를 제외한 지역 이름을 비교한다."""
    return ''.join(char for char in unicodedata.normalize('NFKD',str(value)).casefold() if char.isalnum())


def category_plan(channels,config):
    """터미널의 실제 부모를 우선 사용하고 지역 이름 후보가 유일할 때만 보완한다."""
    by_id={channel.id:channel for channel in channels};categories=[channel for channel in channels if isinstance(channel,discord.CategoryChannel)]
    plan={}
    for region,name in enumerate(REGIONS,1):
        raw=str(config.get(f'TERMINAL_CHANNEL_{region}_ID') or '')
        terminal=by_id.get(int(raw)) if raw.isdecimal() else None
        category=by_id.get(getattr(terminal,'category_id',None))
        if not isinstance(category,discord.CategoryChannel):
            candidates=[candidate for candidate in categories if normalized(candidate.name).lstrip('0123456789')==normalized(name)]
            if len(candidates)!=1:raise ValueError(f'{region:02} {name}: 지역 카테고리가 없거나 여러 개입니다. 터미널 설정을 확인해주세요.')
            category=candidates[0]
        if category.id in {value.id for value in plan.values()}:raise ValueError('여러 지역이 같은 카테고리를 가리킵니다. 생성 전에 터미널 설정을 확인해주세요.')
        plan[region]=category
    return plan


async def create_forums(token,config):
    """실제 포럼을 순서대로 생성·재사용하고 성공한 ID부터 원자적으로 저장한다."""
    async with discord.Client(intents=discord.Intents.none()) as client:
        await client.login(token)
        guild=await client.fetch_guild(int(config['NEXUS_GUILD_ID']))
        if 'COMMUNITY' not in guild.features:raise ValueError('포럼을 생성하려면 서버의 커뮤니티 기능이 필요합니다. 서버 설정을 임의 변경하지 않았습니다.')
        # 서버의 새 채널 종류를 현재 라이브러리가 몰라도 관련 없는 채널 때문에 중단하지 않는다.
        payload=await client.http.get_all_guild_channels(guild.id)
        channels=[]
        for item in payload:
            factory={4:discord.CategoryChannel,15:discord.ForumChannel}.get(item['type'])
            if factory:channels.append(factory(state=client._connection,guild=guild,data=item))
            else:channels.append(SimpleNamespace(id=int(item['id']),category_id=int(item['parent_id']) if item.get('parent_id') else None))
        plan=category_plan(channels,config);results=[]
        # 열 지역의 모호한 기존 포럼도 실제 생성 전에 확인한다.
        existing={}
        for region,category in plan.items():
            candidates=[channel for channel in channels if isinstance(channel,discord.ForumChannel) and channel.category_id==category.id and normalized(channel.name)==normalized(NAME)]
            if len(candidates)>1:raise ValueError(f'{REGIONS[region-1]}: 같은 이름의 포럼이 여러 개입니다. 자동 선택하지 않습니다.')
            existing[region]=candidates[0] if candidates else None
        for region,category in plan.items():
            forum=existing[region];created=forum is None
            if created:
                forum=await guild.create_forum(NAME,category=category,overwrites=dict(category.overwrites),
                    topic='매주 월요일 갱신되는 지역 퀘스트와 개인 진행 상황을 확인하세요.',reason='Nexus 지역별 퀘스트 게시판 포럼 준비')
            elif forum.name!=NAME:
                forum=await forum.edit(name=NAME,reason='Nexus 퀘스트 게시판 표시 이름 통일')
            update_public_config({f'QUEST_CHANNEL_{region}_ID':str(forum.id)},ROOT/'config.json')
            result=dict(region=region,name=REGIONS[region-1],category_id=str(category.id),forum_id=str(forum.id),created=created)
            results.append(result)
            print(f'{region:02} {REGIONS[region-1]} · {"생성" if created else "재사용"} · {forum.id}',flush=True)
        directory=ROOT/'data';directory.mkdir(exist_ok=True)
        (directory/'quest-forums.json').write_text(json.dumps(results,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print('포럼 ID를 config.json에 저장했습니다. 메인 봇을 재시작하면 안내 게시글을 연결합니다.',flush=True)


def main():
    """허용된 토큰만 읽어 일회성 REST 생성 작업을 실행한다."""
    parser=argparse.ArgumentParser(description='지역별 퀘스트 포럼 생성·재사용 및 공개 설정 저장')
    parser.add_argument('--load-env',action='store_true',help='승인한 기존 .env에서 Nexus 토큰만 읽습니다.')
    arguments=parser.parse_args();token=os.getenv('NEXUS_BOT_TOKEN','').strip()
    if not token and arguments.load_env:
        from dotenv import dotenv_values
        token=str(dotenv_values(ROOT/'.env').get('NEXUS_BOT_TOKEN') or '').strip()
    if not token:raise ValueError('NEXUS_BOT_TOKEN 환경변수 또는 --load-env가 필요합니다.')
    try:asyncio.run(create_forums(token,load_public_config(ROOT/'config.json')))
    except discord.HTTPException as error:raise SystemExit(f'포럼 준비 실패 · Discord 응답 {error.status} · 코드 {error.code}. 이미 저장된 ID는 유지됩니다.') from None


if __name__=='__main__':main()
