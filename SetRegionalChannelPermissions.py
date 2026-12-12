"""지역 공지용 채널에서 모두의 메시지·포럼 게시물 작성만 거부한다."""

import argparse
import asyncio
from datetime import datetime,timezone
import json
import os
from pathlib import Path

import discord

from util.public_config import load_public_config
from util.server_snapshot import fetch_snapshot,save_snapshot

ROOT=Path(__file__).resolve().parent
WRITE_BIT=discord.Permissions(send_messages=True).value


def targets_for(channels,config):
    """설정된 열 지역의 뉴스·같은 카테고리 소개·퀘스트 채널을 모두 확인한다."""
    lookup={str(row['id']):row for row in channels};targets=[]
    for region in range(1,11):
        news=lookup.get(str(config.get(f'LOCAL_NEWS_CHANNEL_{region}_ID','')))
        quest=lookup.get(str(config.get(f'QUEST_CHANNEL_{region}_ID','')))
        if not news or news['type'] not in (0,5) or '지역뉴스' not in news['name'].replace(' ',''):
            raise ValueError(f'{region:02} 지역뉴스 채널 설정을 확인하세요.')
        parent=news.get('parent_id')
        if not parent or not quest or quest['type']!=15 or quest.get('parent_id')!=parent or '퀘스트게시판' not in quest['name'].replace(' ',''):
            raise ValueError(f'{region:02} 퀘스트게시판 카테고리·종류·이름을 확인하세요.')
        introductions=[row for row in channels if row.get('parent_id')==parent and row['type']==0 and '지역소개' in row['name'].replace(' ','')]
        if len(introductions)!=1:raise ValueError(f'{region:02} 지역소개 채널이 없거나 여러 개입니다.')
        targets.extend([news,introductions[0],quest])
    if len({str(row['id']) for row in targets})!=30:raise ValueError('지역 채널 설정이 중복되어 변경하지 않습니다.')
    return targets


def write_overwrite(channel,guild_id):
    """모두 역할의 메시지 비트만 허용에서 제거하고 거부에 추가한다."""
    previous=next((row for row in channel.get('permission_overwrites',[]) if str(row['id'])==str(guild_id) and int(row['type'])==0),None)
    allow=int(previous.get('allow',0)) if previous else 0
    deny=int(previous.get('deny',0)) if previous else 0
    return dict(type=0,allow=str(allow & ~WRITE_BIT),deny=str(deny | WRITE_BIT))


async def apply_permissions(token,config,apply=False):
    """현재 권한을 백업한 뒤 지정한 한 비트만 바꾸고 다시 조회하여 저장한다."""
    guild_id=int(config['NEXUS_GUILD_ID'])
    async with discord.Client(intents=discord.Intents.none()) as client:
        await client.login(token)
        channels=await client.http.request(discord.http.Route('GET','/guilds/{guild_id}/channels',guild_id=guild_id))
        targets=targets_for(channels,config)
        changes=[dict(channel_id=str(row['id']),name=row['name'],before=row.get('permission_overwrites',[]),after_everyone=write_overwrite(row,guild_id)) for row in targets]
        print(f'대상: 10개 지역 × 지역뉴스·지역소개·퀘스트게시판 = {len(changes)}개 채널',flush=True)
        if not apply:
            print('미리보기만 완료했습니다. 실제 적용은 --apply를 추가하세요.',flush=True)
            return
        stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        backup=ROOT/'backup/channel-permissions'/f'{stamp}.json';backup.parent.mkdir(parents=True,exist_ok=True)
        report=dict(guild_id=str(guild_id),created_at=datetime.now(timezone.utc).isoformat(),permission='send_messages',everyone_value=False,changes=changes,completed=[],status='applying')
        backup.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        try:
            for change in changes:
                await client.http.request(discord.http.Route('PUT','/channels/{channel_id}/permissions/{overwrite_id}',
                    channel_id=int(change['channel_id']),overwrite_id=guild_id),json=change['after_everyone'],
                    reason='지역뉴스·지역소개·퀘스트게시판 @everyone 메시지/게시물 작성 거부')
                report['completed'].append(change['channel_id'])
                backup.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
            current=await client.http.request(discord.http.Route('GET','/guilds/{guild_id}/channels',guild_id=guild_id))
            lookup={str(row['id']):row for row in current}
            for change in changes:
                row=lookup[change['channel_id']]
                expected=change['after_everyone']
                actual=next((item for item in row.get('permission_overwrites',[]) if str(item['id'])==str(guild_id) and int(item['type'])==0),None)
                if actual is None or int(actual['allow'])!=int(expected['allow']) or int(actual['deny'])!=int(expected['deny']):raise ValueError('권한 반영 결과가 예상과 다릅니다.')
                before_others=[item for item in change['before'] if not (str(item['id'])==str(guild_id) and int(item['type'])==0)]
                after_others=[item for item in row.get('permission_overwrites',[]) if not (str(item['id'])==str(guild_id) and int(item['type'])==0)]
                if sorted(before_others,key=lambda item:(str(item['id']),item['type']))!=sorted(after_others,key=lambda item:(str(item['id']),item['type'])):raise ValueError('다른 역할 권한이 변경되어 확인이 필요합니다.')
            report['status']='completed'
        except BaseException:
            report['status']='partial';raise
        finally:backup.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    snapshot=await fetch_snapshot(token,guild_id)
    save_snapshot(snapshot,ROOT/'config/server_layout.json')
    print(f'적용 완료: {len(changes)}개 채널 · @everyone 작성 권한 false · 서버 스냅샷 갱신 완료',flush=True)


def main():
    """허용한 기존 토큰으로만 실행하며 기본 실행은 변경 없는 미리보기다."""
    parser=argparse.ArgumentParser(description='지역뉴스·지역소개·퀘스트게시판의 @everyone 메시지/게시물 작성을 거부합니다.')
    parser.add_argument('--load-env',action='store_true',help='허용받은 기존 .env 토큰을 사용합니다.')
    parser.add_argument('--apply',action='store_true',help='실제 권한을 변경합니다. 생략하면 대상만 확인합니다.')
    args=parser.parse_args();config=load_public_config()
    token=os.getenv('NEXUS_BOT_TOKEN','').strip()
    if not token and args.load_env:
        from dotenv import dotenv_values
        token=(dotenv_values(ROOT/'.env').get('NEXUS_BOT_TOKEN') or '').strip()
    if not token:raise ValueError('기존 봇 토큰 환경변수 또는 --load-env가 필요합니다.')
    asyncio.run(apply_permissions(token,config,args.apply))


if __name__=='__main__':
    try:main()
    except Exception as error:
        print(f'작업 중단: {type(error).__name__}. backup/channel-permissions의 실행 결과를 확인하세요.')
        raise SystemExit(1) from None
