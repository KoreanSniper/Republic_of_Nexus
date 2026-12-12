"""운영 명령을 동기화하지 않고 전용 채널·별도 DB에서 주식 Cog만 실행한다."""

import argparse
import asyncio
import json
import logging
from pathlib import Path
import os
import sqlite3
import time

import discord
from discord.ext import commands

from util.bot_instance_lock import NexusInstanceLock
from util.stock_market import CONFIG, StockMarket, load_config
from cogs.stock_market import StockMarketCog

ROOT = Path(__file__).resolve().parent
TEST_DB = ROOT / 'data/stock_test/market.sqlite3'


class StockTestBot(commands.Bot):
    """운영 DB·경제 Cog·뉴스·제재·다른 백그라운드 작업을 로드하지 않는다."""

    def __init__(self, guild_id, citizen_role, config):
        """실제 서버 ID와 테스트 시장만 주입한다."""
        intents = discord.Intents.default()
        super().__init__(command_prefix=commands.when_mentioned,intents=intents)
        self.target_guild = discord.Object(id=guild_id)
        self.citizen_role_id = citizen_role
        self.stock_config = config
        self.market = StockMarket(TEST_DB,config)

    async def setup_hook(self):
        """다른 Cog를 가져오지 않고 로컬 주식 명령 처리기만 추가한다."""
        with self.market.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS citizens(user_id INTEGER PRIMARY KEY,
                balance INTEGER NOT NULL DEFAULT 0 CHECK(balance>=0),is_active INTEGER NOT NULL DEFAULT 1)''')
        await self.add_cog(StockMarketCog(self,self.market,int(self.stock_config['test_channel_id']),True),guild=self.target_guild)
        # tree.sync·명령 삭제·운영 패널 갱신을 호출하지 않는다.

    def ensure_stock_test_user(self, user):
        """실제 계좌를 조회하지 않고 별도 테스트 DB에만 체험 자금을 한 번 생성한다."""
        with self.market.transaction() as db:
            db.execute('INSERT OR IGNORE INTO citizens VALUES (?,100000,1)', (user,))

    async def on_ready(self):
        """전용 채널의 버튼 사용 경로와 운영 데이터 격리를 안내한다."""
        logging.getLogger(__name__).info('주식 테스트 접속 완료 · 별도 DB · 채널 %s · 명령 동기화 없음', self.stock_config['test_channel_id'])


async def run(token, public, config, seconds):
    """요청한 시간만 실제 테스트 채널에 접속하고 종료 시 Gateway를 닫는다."""
    async with StockTestBot(int(public['NEXUS_GUILD_ID']),int(public['CITIZEN_ROLE_ID']),config) as bot:
        if seconds:
            async def deadline():
                """접속 완료 후 지정 시간이 지났다는 신호만 보내 종료 취소 경합을 피한다."""
                await bot.wait_until_ready()
                await asyncio.sleep(seconds)
            timer = asyncio.create_task(deadline())
            connection = asyncio.create_task(bot.start(token))
            try:
                done, _ = await asyncio.wait((connection,timer),return_when=asyncio.FIRST_COMPLETED)
                if timer in done:
                    await bot.close()
                await connection
            finally:
                timer.cancel()
                if not connection.done():
                    connection.cancel()
                await asyncio.gather(timer,connection,return_exceptions=True)
        else:
            await bot.start(token)


def main():
    """공통 접속 잠금을 먼저 얻고 허용된 토큰과 공개 ID만 읽는다."""
    parser = argparse.ArgumentParser(description='독립 주식 테스트 봇')
    parser.add_argument('--seconds',type=int,default=0)
    parser.add_argument('--load-env',action='store_true',help='허용받은 .env에서 토큰만 로드')
    args = parser.parse_args()
    with NexusInstanceLock():
        config = load_config(CONFIG)
        if not config.get('test_channel_id'):
            raise ValueError('config/stocks.json의 test_channel_id를 설정하세요.')
        from util.public_config import load_public_config
        public = load_public_config(ROOT/'config.json')
        token = os.getenv('NEXUS_BOT_TOKEN','').strip()
        if args.load_env and not token:
            from dotenv import dotenv_values
            token = (dotenv_values(ROOT/'.env').get('NEXUS_BOT_TOKEN') or '').strip()
        if not token:
            raise ValueError('NEXUS_BOT_TOKEN 환경변수를 지정하거나 허용한 .env에 대해 --load-env를 사용하세요.')
        TEST_DB.parent.mkdir(parents=True,exist_ok=True)
        logging.basicConfig(level=logging.INFO)
        asyncio.run(run(token,public,config,args.seconds))


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('주식 테스트 봇을 종료했습니다.')
    except (RuntimeError,ValueError) as error:
        print(str(error))
        raise SystemExit(1)
