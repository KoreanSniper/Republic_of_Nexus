"""봇 임베드 수정의 반복 조회를 막고 같은 수정 이벤트 조회를 공유한다."""

import asyncio
import json
from collections import OrderedDict


def automated_ids(bot):
    """두 Nexus Cog가 공유하는 최대 만 개의 자동 메시지 ID 목록을 준비한다."""
    cache = getattr(bot,"_automated_edit_ids",None)
    if not isinstance(cache,OrderedDict):
        cache = OrderedDict()
        bot._automated_edit_ids = cache
    return cache


def remember_automated(bot, message_id):
    """봇·웹훅 작성자임이 확인된 메시지 ID만 기억한다."""
    cache = automated_ids(bot)
    cache[message_id] = None
    cache.move_to_end(message_id)
    while len(cache)>10000:
        cache.popitem(last=False)


def remember_message_author(bot, message):
    """새 메시지를 관측할 때 자동 메시지만 저장하여 이후 수정 GET을 피한다."""
    if message.author.bot or message.webhook_id:
        remember_automated(bot,message.id)


def ignore_automated_edit(bot, payload):
    """Gateway 작성자 정보·캐시·관측 ID로 자동 수정 이벤트를 조회 전에 제외한다."""
    cached = payload.cached_message
    author = payload.data.get("author") or {}
    if author.get("bot") or payload.data.get("webhook_id") or (cached and (cached.author.bot or cached.webhook_id)):
        remember_automated(bot,payload.message_id)
        return True
    return payload.message_id in automated_ids(bot)


async def edited_message(bot, payload):
    """동시에 들어온 동일 이벤트의 채팅 검사·감사 조회를 한 요청으로 합친다."""
    if ignore_automated_edit(bot,payload):
        return None
    tasks = getattr(bot,"_edit_fetch_tasks",None)
    if not isinstance(tasks,dict):
        tasks = {}
        bot._edit_fetch_tasks = tasks
    signature = json.dumps(payload.data,sort_keys=True,default=str)
    key = (payload.channel_id,payload.message_id,signature)
    if key not in tasks:
        async def fetch():
            """메시지를 한 번 가져오고 자동 작성자이면 이후 조회를 막는다."""
            channel = bot.get_channel(payload.channel_id) or await bot.fetch_channel(payload.channel_id)
            message = await channel.fetch_message(payload.message_id)
            remember_message_author(bot,message)
            return message
        task = asyncio.create_task(fetch())
        tasks[key] = task
        def finished(completed):
            """완료한 임시 요청만 제거하고 다음 인간 메시지 수정에는 새 상태를 읽는다."""
            if tasks.get(key) is completed:
                tasks.pop(key,None)
        task.add_done_callback(finished)
    return await tasks[key]
