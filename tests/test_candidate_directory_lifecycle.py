"""선거 종료 후 후보 목록이 재생성되지 않는지만 짧게 확인한다."""

import importlib
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,Mock,patch
import discord


class DirectoryTests(unittest.IsolatedAsyncioTestCase):
    """지난 후보 기록은 남기고 공개 패널만 정리하는 경로를 확인한다."""

    async def test_inactive_election_never_recreates_directory(self):
        """종료 패널을 삭제한 뒤 새 선거가 시작되어야 목록을 다시 게시한다."""
        db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
        db.executescript('''CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT,description TEXT);
            INSERT INTO settings VALUES ('president.candidates.panel','123','패널');
            CREATE TABLE nexus_president_elections(id TEXT PRIMARY KEY,active INTEGER,phase TEXT,revision INTEGER,created_at INTEGER);
            INSERT INTO nexus_president_elections VALUES ('ended',0,'RESULT',1,100);
            CREATE TABLE nexus_president_candidates(id TEXT,user_id INTEGER,number INTEGER,introduction TEXT,pledges TEXT,slogan TEXT,election_id TEXT,status TEXT);
            INSERT INTO nexus_president_candidates VALUES ('candidate',2,1,'소개','공약','문구','ended','REGISTERED');''')
        with patch.dict(sys.modules,{'util.db_setup':SimpleNamespace(db=db)}):
            sys.modules.pop('cogs.political_games',None);module=importlib.import_module('cogs.political_games')
        try:
            embed=discord.Embed();embed.set_footer(text='Nexus | 대통령 후보 목록 | 1/1')
            message=SimpleNamespace(id=123,author=SimpleNamespace(id=55),embeds=[embed],delete=AsyncMock())

            async def history(**kwargs):
                """이전에 남은 봇 후보 패널만 반환한다."""
                yield message

            channel=Mock(spec=discord.TextChannel);channel.history=history;channel.fetch_message=AsyncMock(return_value=message);channel.send=AsyncMock()
            guild=SimpleNamespace(get_channel=lambda ident:channel)
            cog=object.__new__(module.Politics)
            cog.bot=SimpleNamespace(public_config={'ELECTION_CANDIDATES_CHANNEL_ID':'99'},user=SimpleNamespace(id=55))
            cog.directory_signature=None;cog.directory=object()
            with patch.object(module,'ensure_panel',new_callable=AsyncMock) as ensure:
                self.assertEqual(cog.directory_rows(),(None,[]))
                await cog.refresh_directory(guild);await cog.refresh_directory(guild)
                message.delete.assert_awaited_once();ensure.assert_not_awaited();channel.send.assert_not_awaited()
                self.assertEqual(db.execute('SELECT count(*) FROM nexus_president_candidates').fetchone()[0],1)
                db.execute("UPDATE nexus_president_elections SET active=1,phase='CAMPAIGN'");db.commit()
                await cog.refresh_directory(guild);ensure.assert_awaited_once()
        finally:
            db.close();sys.modules.pop('cogs.political_games',None)


if __name__=='__main__':
    unittest.main()
