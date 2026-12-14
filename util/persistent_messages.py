"""저장된 연결이 누락되어도 같은 봇의 기존 공용 메시지를 찾아 재사용한다."""

import discord


def component_ids(components):
    """중첩된 Discord 컴포넌트에서 버튼과 선택 메뉴 식별자를 수집한다."""
    found = []
    for component in components:
        if isinstance(component, dict):
            ident = component.get('custom_id')
            children = component.get('components', [])
        else:
            ident = getattr(component, 'custom_id', None)
            children = getattr(component, 'children', [])
        if ident:
            found.append(ident)
        found.extend(component_ids(children))
    return found


async def find_existing_message(channel, author_id, *, custom_prefixes=(), titles=(), footers=()):
    """전체 기록에서 봇 작성자와 패널 표식을 확인하며 조회 실패는 그대로 전달한다."""
    async for message in channel.history(limit=None):
        if message.author.id != author_id:
            continue
        identifiers = component_ids(message.components)
        if custom_prefixes and any(ident.startswith(custom_prefixes) for ident in identifiers):
            return message
        for embed in message.embeds:
            if embed.title in titles or embed.footer.text in footers:
                return message
    return None
