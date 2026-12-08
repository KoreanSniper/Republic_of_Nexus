"""설정 불일치별 안내와 사용자가 선택한 서버·키워드 정합화를 제공한다."""

import hashlib
import json
import os
from pathlib import Path

import discord

from util.config_discovery import normalized, snapshot_guild
from util.embed import create_embed


def write_json(path, value):
    """같은 폴더의 임시 파일을 교체해 JSON 저장 도중 손상을 방지한다."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(temporary, path)


def fingerprint(value):
    """이름·종류·연결·규칙 변경을 확인할 안정적인 식별값을 만든다."""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def review_target(guild, config, rules, key, ident):
    """현재 연결된 대상과 규칙을 확인해 오래된 알림의 적용을 막는다."""
    rule = next((rule for rule in rules if rule['key'] == key), None)
    value = config.get(key)
    values = value if isinstance(value, list) else [value]
    if rule is None or str(ident) not in {str(value) for value in values}:
        raise ValueError('연결 ID 또는 규칙이 변경됐습니다. 봇 재시작 후 새 알림을 확인하세요.')
    snapshot = snapshot_guild(guild)
    item = {**snapshot['channels'], **snapshot['roles']}.get(int(ident))
    if item is None or item.get('managed') or item.get('default'):
        raise ValueError('대상이 없거나 봇이 관리할 수 없는 기본·연동 역할입니다.')
    return rule, item, fingerprint(dict(rule=rule, item=item, value=value))


def review_embed(key, item, rule, result=None):
    """불일치 한 건의 현재 값·예상 값과 두 반응의 의미를 간결하게 표시한다."""
    embed = create_embed('🔧 서버 설정 확인',
        '✅ **서버 기준** · 봇의 탐색 키워드·종류를 현재 서버에 맞춥니다.\n'
        '❎ **봇 기준** · 서버의 이름·종류·지역 카테고리를 기존 규칙에 맞춥니다.\n'
        '봇을 제외한 사용자 한 명의 반응으로 처리됩니다.', discord.Color.orange())
    embed.add_field(name='설정', value=f'`{key}`', inline=False)
    embed.add_field(name='현재 서버', value=f'{discord.utils.escape_mentions(item["name"])} · `{item["kind"]}`\nID: `{item["id"]}`', inline=False)
    names = rule.get('keywords') or ['이름 미지정']
    embed.add_field(name='봇의 예상', value=f'{", ".join(names)[:600]} · `{rule["kind"]}`\n지역: {", ".join(rule.get("categories", [])) or "제한 없음"}', inline=False)
    if result:
        embed.add_field(name='처리 결과', value=str(result)[:1000], inline=False)
    embed.set_footer(text='Nexus | 설정 동기화 • 채널 종류 변경 시 기존 채널은 보존합니다.')
    return embed


def adapt_rule(document, key, item):
    """실제 이름·종류·부모 위치를 지정 규칙에만 반영한다."""
    rule = next(rule for rule in document['rules'] if rule['key'] == key)
    if rule['kind'] == 'roles' and item['kind'] != 'role':
        raise ValueError('역할 ID 목록 설정은 채널 규칙으로 바꿀 수 없습니다.')
    rule['kind'] = 'roles' if rule['kind'] == 'roles' else item['kind']
    if 'allowed_kinds' in rule and item['kind'] not in rule['allowed_kinds']:
        rule.pop('allowed_kinds')
    rule['keywords'] = list(dict.fromkeys(rule.get('keywords', []) + [item['name']])) if rule['kind'] == 'roles' else [item['name']]
    rule['match'] = 'contains'
    if item['kind'] in ('text', 'voice', 'stage_voice'):
        rule['create_name'] = item['name']
        for field in ('categories', 'create_categories'):
            if field in rule:
                rule[field] = [item['category_name']] if item.get('category_name') else []
    else:
        for field in ('categories', 'create_categories', 'create_name'):
            rule.pop(field, None)
    return document


async def adapt_server(guild, item, rule):
    """이름·위치를 수정하고 종류가 다르면 기존 대상을 보존하며 새 대상을 만든다."""
    wanted = 'role' if rule['kind'] == 'roles' else rule['kind']
    name = rule.get('create_name') or next(iter(rule.get('keywords', [])), None)
    if not name:
        raise ValueError('예상 이름이 없어 서버를 수정할 수 없습니다.')
    parent = None
    category_names = rule.get('categories', [])
    if wanted in ('text', 'voice', 'stage_voice'):
        category_names = category_names or rule.get('create_categories', [])
        if category_names:
            aliases = {normalized(value).lstrip('0123456789') for value in category_names}
            parents = [category for category in guild.categories if any(alias in normalized(category.name).lstrip('0123456789') for alias in aliases)]
            if len(parents) != 1:
                raise ValueError('예상 부모 카테고리를 하나로 정할 수 없어 서버 수정을 보류했습니다.')
            parent = parents[0]
        elif item.get('category_id'):
            parent = guild.get_channel(item['category_id'])
    target = guild.get_role(item['id']) if item['kind'] == 'role' else guild.get_channel(item['id'])
    if target is None:
        raise ValueError('서버에서 대상을 찾을 수 없습니다.')
    reason = 'Nexus 설정 확인 알림의 ❎ 반응 적용'
    if item['kind'] in rule.get('allowed_kinds',[wanted]):
        kwargs = dict(name=name, reason=reason)
        if wanted in ('text', 'voice', 'stage_voice') and parent and item.get('category_id') != parent.id:
            kwargs.update(category=parent, sync_permissions=True)
        await target.edit(**kwargs)
        return target.id
    # Discord는 텍스트↔음성 변환을 지원하지 않으므로 원본과 기록을 남긴다.
    if wanted in ('text', 'voice', 'stage_voice'):
        factory = guild.create_text_channel if wanted == 'text' else guild.create_stage_channel if wanted == 'stage_voice' else guild.create_voice_channel
        kwargs = dict(reason=reason)
        if parent:
            kwargs.update(category=parent, overwrites=dict(parent.overwrites))
        elif item['kind'] != 'role':
            kwargs['overwrites'] = dict(target.overwrites)
        else:
            raise ValueError('역할을 채널로 대체하려면 생성할 카테고리를 규칙에 지정하세요.')
        created = await factory(name, **kwargs)
        if parent:
            await created.edit(sync_permissions=True, reason=reason)
        return created.id
    raise ValueError('역할·카테고리 종류 간 대체는 자동 처리하지 않습니다. 설정 ID를 직접 수정하세요.')
