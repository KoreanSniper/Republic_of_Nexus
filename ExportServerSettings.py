"""현재 서버의 채널·역할·권한 설정을 읽기 전용으로 저장한다."""

import argparse
import asyncio
import os
from pathlib import Path

import discord

from util.public_config import load_public_config
from util.server_snapshot import fetch_snapshot,save_snapshot

ROOT=Path(__file__).resolve().parent


def main():
    """허용한 토큰을 메모리에서만 사용하고 채널·역할·권한 설정 파일을 저장한다."""
    parser=argparse.ArgumentParser(description='현재 Discord 채널·카테고리·역할·권한을 JSON으로 저장합니다.')
    parser.add_argument('--load-env',action='store_true',help='허용한 .env의 NEXUS_BOT_TOKEN을 읽습니다.')
    args=parser.parse_args()
    config=load_public_config(ROOT/'config.json')
    token=os.getenv('NEXUS_BOT_TOKEN','').strip()
    if not token and args.load_env:
        from dotenv import dotenv_values
        token=(dotenv_values(ROOT/'.env').get('NEXUS_BOT_TOKEN') or '').strip()
    if not token:raise ValueError('NEXUS_BOT_TOKEN 환경변수 또는 --load-env가 필요합니다.')
    data=asyncio.run(fetch_snapshot(token,int(config['NEXUS_GUILD_ID'])))
    path=save_snapshot(data,ROOT/'config/server_layout.json')
    summary=data['summary']
    print(f"저장 완료: {path}\n역할 {summary['roles']}개 · 카테고리 {summary['categories']}개 · 일반 채널 {summary['channels']}개\n서버 설정은 변경하지 않았습니다.")


if __name__=='__main__':
    try:main()
    except discord.HTTPException as error:
        print(f'서버 설정 수집 실패: HTTP {error.status} · Discord 코드 {error.code}. 기존 저장 파일을 유지합니다.')
        raise SystemExit(1) from None
    except Exception as error:
        print(f'서버 설정 저장 실패: {type(error).__name__}. 기존 파일·서버 설정을 확인해주세요.')
        raise SystemExit(1) from None
