"""지역 퀘스트 포럼의 안내 게시글과 버튼을 중복 없이 유지한다."""

import asyncio
import json
import discord
from util.moderation import transaction

LOCKS={}


async def ensure_forum_board(bot,db,forum,region,embed,view):
    """저장된 게시글·시작 메시지를 복원하고 주간 갱신은 같은 메시지에 반영한다."""
    key=f'content.quest.forum.{region}.{forum.id}'
    async with LOCKS.setdefault(key,asyncio.Lock()):
        row=db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone();record=json.loads(row[0]) if row else {}
        thread=None;message=None;title='📜 주간 퀘스트 안내'
        if record.get('thread_id'):
            thread=forum.guild.get_thread(int(record['thread_id']))
            if thread is None:
                try:thread=await forum.guild.fetch_channel(int(record['thread_id']))
                except discord.NotFound:pass
            if thread and (not isinstance(thread,discord.Thread) or thread.parent_id!=forum.id or thread.owner_id!=bot.user.id):
                raise ValueError('저장된 퀘스트 게시글이 현재 포럼의 봇 게시글과 다릅니다.')
        if thread is None:
            # 생성 후 저장 전 중단도 제목·작성자·영구 버튼으로 재연결한다.
            candidates=[item for item in await forum.guild.active_threads() if item.parent_id==forum.id]
            async for item in forum.archived_threads(limit=None):candidates.append(item)
            for candidate in candidates:
                if candidate.owner_id!=bot.user.id or candidate.name!=title:continue
                try:starter=await candidate.fetch_message(candidate.id)
                except discord.NotFound:continue
                if starter.author.id==bot.user.id and f'nexus:content:{region}:quests' in str([part.to_dict() for part in starter.components]):
                    thread,message=candidate,starter;break
        if thread is not None:
            if thread.locked:raise ValueError('관리자가 잠근 퀘스트 게시글입니다. 자동으로 잠금을 해제하지 않습니다.')
            if thread.archived:await thread.edit(archived=False,reason='주간 퀘스트 안내 갱신')
            if message is None:
                try:message=await thread.fetch_message(int(record.get('message_id') or thread.id))
                except discord.NotFound:pass
            if message is not None and message.author.id!=bot.user.id:raise ValueError('퀘스트 안내 메시지가 봇 소유가 아닙니다.')
        if thread is None:
            tags=[]
            if forum.flags.require_tag:
                me=forum.guild.me
                available=[tag for tag in forum.available_tags if not tag.moderated or (me and forum.permissions_for(me).manage_threads)]
                if not available:raise ValueError('퀘스트 포럼의 필수 태그 설정을 확인해주세요.')
                tags=available[:1]
            created=await forum.create_thread(name=title,embed=embed,view=view,applied_tags=tags,
                allowed_mentions=discord.AllowedMentions.none(),reason='Nexus 지역 퀘스트 안내 게시글')
            thread,message=created.thread,created.message
        elif message is None:
            message=await thread.send(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
        else:await message.edit(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
        value=json.dumps(dict(thread_id=str(thread.id),message_id=str(message.id)))
        with transaction(db) as cursor:cursor.execute('INSERT INTO settings(key,value,description) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            (key,value,'지역 퀘스트 포럼 안내 게시글'))
        return thread,message
