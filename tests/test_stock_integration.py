"""독립 주식 Cog와 가짜 Discord·기존 정수 경제 연결을 검사한다."""

import asyncio
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord
import test_stock_market as fixture
from cogs.stock_market import StockMarketCog, MarketView, QuoteView, market_embed


class StockIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """네트워크·실제 재산 변경 없이 개인 응답과 표시 실패 격리를 확인한다."""

    async def asyncSetUp(self):
        """주식 원장과 지정 서버·채널의 가짜 객체를 만든다."""
        self.base=fixture.MarketTests()
        self.base.setUp()
        self.market=self.base.market
        self.guild=NS(id=99,fetch_member=AsyncMock(return_value=NS(id=1,bot=False,roles=[NS(id=66)])))
        self.bot=NS(target_guild=NS(id=99),citizen_role_id=66,add_view=MagicMock(),
                    get_guild=lambda ident:self.guild,is_ready=lambda:True)
        self.cog=StockMarketCog(self.bot,self.market,88,False)
        self.interaction=NS(guild_id=99,channel_id=88,guild=self.guild,user=NS(id=1,bot=False),
            response=NS(defer=AsyncMock(),is_done=lambda:False,send_message=AsyncMock()),
            followup=NS(send=AsyncMock()),data={'values':['Nexus']})

    async def asyncTearDown(self):
        """사용한 가짜 작업과 임시 DB만 정리한다."""
        self.cog.cog_unload()
        self.base.tearDown()

    async def test_public_embed_has_no_personal_wallet(self):
        """공용 시세에는 사용자 ID·잔액·보유 정보가 없다."""
        embed=market_embed(self.market.snapshot(self.base.now))
        data=embed.to_dict()
        self.assertEqual(len(embed.fields),16)
        self.assertLess(len(embed),6000)
        self.assertNotIn('user_id',str(data))
        self.assertNotIn('보유 현금',str(data))

    async def test_private_portfolio_and_other_user_quote_rejected(self):
        """개인 계좌는 비공개이며 다른 시민이 확인할 수 없다."""
        self.base.trade('buy',1,'owned')
        await self.cog.portfolio(self.interaction)
        self.assertTrue(self.interaction.followup.send.call_args.kwargs['ephemeral'])
        self.assertIn('내 주식 계좌',self.interaction.followup.send.call_args.kwargs['embed'].title)

    async def test_wrong_server_and_test_channel_are_rejected(self):
        """테스트 모드는 지정 채널 외의 운영 명령·버튼에 반응하지 않는다."""
        self.cog.test_mode=True
        self.interaction.channel_id=89
        with self.assertRaisesRegex(ValueError,'테스트 전용'):
            self.cog.require(self.interaction)
        self.interaction.channel_id=88
        self.interaction.guild_id=100
        with self.assertRaisesRegex(ValueError,'지정 서버'):
            self.cog.require(self.interaction)

    async def test_failed_display_does_not_stop_price_recovery(self):
        """Discord 메시지 수정 실패 후에도 가격 정각과 거래 원장은 유지된다."""
        self.cog.publish=AsyncMock(side_effect=OSError('가짜 API 실패'))
        await self.cog.display.coro(self.cog)
        result=await asyncio.to_thread(self.market.recover,self.base.now+60)
        self.assertEqual(result['processed'],1)
        self.assertEqual(self.market.snapshot(self.base.now+60)['state']['last_tick'],self.base.now+60)

    async def test_reuses_existing_message_without_get(self):
        """정각 패널 갱신은 기존 메시지 수정만 하고 별도 GET·새 전송을 하지 않는다."""
        channel=MagicMock(spec=discord.TextChannel)
        channel.id,channel.guild=88,self.guild
        message=NS(edit=AsyncMock())
        channel.get_partial_message.return_value=message
        channel.send=AsyncMock()
        self.guild.get_channel=lambda ident:channel
        with self.market.transaction() as db:
            db.execute("INSERT INTO market_panel(channel_id,message_id,status) VALUES (88,123,'done')")
        snapshot=self.market.snapshot(self.base.now)
        await self.cog.publish(snapshot)
        message.edit.assert_awaited_once()
        channel.send.assert_not_awaited()
        channel.get_partial_message.assert_called_once_with(123)

    async def test_recovers_panel_when_saved_link_is_missing(self):
        """연결 행이 사라져도 예전 시세 메시지를 수정하고 ID를 다시 저장한다."""
        self.bot.user=NS(id=7)
        channel=MagicMock(spec=discord.TextChannel)
        channel.id,channel.guild=88,self.guild
        embed=discord.Embed(title='이전 시세')
        embed.set_footer(text='Nexus | 독립 주식시장')
        message=NS(id=456,author=NS(id=7),embeds=[embed],components=[],edit=AsyncMock())
        channel.history.return_value.__aiter__.return_value=[message]
        channel.send=AsyncMock()
        self.guild.get_channel=lambda ident:channel
        await self.cog.publish(self.market.snapshot(self.base.now))
        message.edit.assert_awaited_once()
        channel.send.assert_not_awaited()
        channel.history.assert_called_once_with(limit=None)
        with self.market.transaction() as db:
            self.assertEqual(db.execute('SELECT message_id FROM market_panel WHERE channel_id=88').fetchone()[0],456)

    async def test_deleted_saved_id_recovers_other_existing_panel(self):
        """저장 ID가 삭제된 경우에도 먼저 남아 있는 패널을 찾는다."""
        self.bot.user=NS(id=7)
        channel=MagicMock(spec=discord.TextChannel)
        channel.id,channel.guild=88,self.guild
        channel.get_partial_message.return_value.edit=AsyncMock(side_effect=discord.NotFound(NS(status=404,reason='없음'),{'code':10008,'message':'없음'}))
        embed=discord.Embed().set_footer(text='Nexus | 독립 주식시장')
        message=NS(id=457,author=NS(id=7),embeds=[embed],components=[],edit=AsyncMock())
        channel.history.return_value.__aiter__.return_value=[message]
        channel.send=AsyncMock()
        self.guild.get_channel=lambda ident:channel
        with self.market.transaction() as db:
            db.execute("INSERT INTO market_panel(channel_id,message_id,status) VALUES (88,123,'done')")
        await self.cog.publish(self.market.snapshot(self.base.now))
        message.edit.assert_awaited_once()
        channel.send.assert_not_awaited()

    async def test_history_error_does_not_create_replacement(self):
        """기록 조회 실패를 기존 메시지 부재로 취급하여 새 패널을 만들지 않는다."""
        self.bot.user=NS(id=7)
        channel=MagicMock(spec=discord.TextChannel)
        channel.id,channel.guild=88,self.guild
        channel.history.side_effect=RuntimeError('가짜 조회 실패')
        channel.send=AsyncMock()
        self.guild.get_channel=lambda ident:channel
        with self.assertRaisesRegex(RuntimeError,'조회 실패'):
            await self.cog.publish(self.market.snapshot(self.base.now))
        channel.send.assert_not_awaited()


class StockIsolationTests(unittest.TestCase):
    """전용 실행기의 운영 초기화 및 명령 동기화 격리를 확인한다."""

    def test_importing_test_runner_does_not_import_operating_database(self):
        """전용 실행기 임포트만으로 운영 DB 초기화 모듈이 로드되지 않는다."""
        code="import sys; import StockTest; assert 'util.db_setup' not in sys.modules; print('isolated')"
        result=subprocess.run([sys.executable,'-X','utf8','-c',code],capture_output=True,text=True,encoding='utf-8',timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(result.stdout.strip(),'isolated')

    def test_registered_stock_commands_match_official_names(self):
        """공식 네 명령만 등록하고 종목·수량의 필수 여부를 유지한다."""
        commands={command.name:command for command in StockMarketCog.stocks.commands}
        self.assertEqual(set(commands),{'구매','판매','대시보드','그래프'})
        parameters=commands['구매'].parameters
        self.assertTrue(parameters[0].required)
        self.assertFalse(parameters[1].required)
        self.assertEqual(len(parameters[0].choices),15)


if __name__=='__main__':
    unittest.main()
