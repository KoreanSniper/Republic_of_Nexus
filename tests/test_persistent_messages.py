"""실제 봇 초기화 없이 헌법 재연결과 패널 표식 탐색을 확인한다."""

import ast
import asyncio
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord
from util.persistent_messages import find_existing_message


class ExistingMessageTests(unittest.IsolatedAsyncioTestCase):
    """운영 DB와 Discord를 사용하지 않고 기존 메시지 재사용을 확인한다."""

    async def test_constitution_recovery_updates_same_message(self):
        """헌법 연결 ID가 없어도 다른 페이지의 기존 버튼을 찾아 ID를 저장한다."""
        tree=ast.parse(Path('main.py').read_text(encoding='utf-8'))
        cls=next(node for node in tree.body if isinstance(node,ast.ClassDef) and any(isinstance(item,ast.AsyncFunctionDef) and item.name=='_setup_rules_message' for item in node.body))
        methods=[item for item in cls.body if isinstance(item,ast.AsyncFunctionDef) and item.name in ('setup_rules','_setup_rules_message')]
        source=ast.Module(body=methods,type_ignores=[])
        channel=MagicMock()
        old=NS(id=234,author=NS(id=7),components=[{'components':[{'custom_id':'nexus:rules:next'}]}],
               embeds=[discord.Embed(title='📖 형법 · 다음 페이지')],edit=AsyncMock())
        channel.history.return_value.__aiter__.return_value=[old]
        channel.send=AsyncMock()
        library=NS(publish=AsyncMock())
        leader=BytesIO(b'fake')
        insert=MagicMock()
        namespace=dict(asyncio=asyncio,discord=discord,logging=NS(),cursor=object(),db=object(),
            create_rules_embed=lambda cursor:(discord.Embed(title='헌법'),leader),
            select_one=lambda *args:None,insert_data=insert,update_data=MagicMock(),commit=MagicMock(),
            find_existing_message=find_existing_message)
        exec(compile(source,'main.py','exec'),namespace)
        bot=NS(rules_channel_id=88,user=NS(id=7),rules_view=object(),get_channel=lambda ident:channel,get_cog=lambda name:library)
        bot._setup_rules_message=lambda:namespace['_setup_rules_message'](bot)
        await namespace['setup_rules'](bot)
        old.edit.assert_awaited_once()
        channel.send.assert_not_awaited()
        self.assertEqual(insert.call_args.args[2]['value'],'234')
        self.assertTrue(leader.closed)

    async def test_title_fallback_ignores_other_bots(self):
        """버튼 없는 예전 규칙도 제목으로 복구하되 다른 봇 메시지는 제외한다."""
        channel=MagicMock()
        other=NS(id=1,author=NS(id=9),components=[],embeds=[discord.Embed(title='📜 Nexus 유저용 규칙')])
        expected=NS(id=2,author=NS(id=7),components=[],embeds=other.embeds)
        channel.history.return_value.__aiter__.return_value=[other,expected]
        result=await find_existing_message(channel,7,titles=('📜 Nexus 유저용 규칙',))
        self.assertIs(result,expected)
        channel.history.assert_called_once_with(limit=None)
