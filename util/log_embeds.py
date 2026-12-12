"""사용자 지정 양식에 맞춰 간결한 운영 로그 임베드를 구성한다."""

from datetime import datetime
import json
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import discord

from util.audit_logs import redact_content


def log_text(value, limit=1000, quote=False):
    """비밀값·멘션·서식을 가리고 필드 길이에 맞춰 표시한다."""
    text = discord.utils.escape_markdown(discord.utils.escape_mentions(redact_content(value)))
    text = text or "없음"
    if quote:
        text = "> " + text.replace("\n", "\n> ")
    return text[:limit]


def log_time(stamp):
    """기록 시각을 한국 표준시의 간결한 문자열로 바꾼다."""
    return datetime.fromtimestamp(stamp, ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M:%S")


def log_author(embed, user_id, name=None, avatar_url=None):
    """저장된 작성자 정보가 있으면 사용하고 없으면 ID로 대체한다."""
    options = {"name": log_text(name if isinstance(name, str) and name else f"사용자 {user_id or '정보 없음'}", 256)}
    if isinstance(avatar_url, str) and avatar_url.startswith("https://"):
        options["icon_url"] = avatar_url
    embed.set_author(**options)


def cached_author(bot, user_id):
    """추가 API 호출 없이 캐시에 있는 대상의 표시 이름과 아바타를 가져온다."""
    guild = bot.get_guild(bot.target_guild.id) if hasattr(bot, "get_guild") else None
    user = guild.get_member(user_id) if guild and hasattr(guild, "get_member") else None
    if user is None and hasattr(bot, "get_user"):
        user = bot.get_user(user_id)
    return {"name": getattr(user, "display_name", None), "avatar_url": str(user.display_avatar.url) if user and hasattr(user, "display_avatar") else None}


def attachment_metadata(attachments):
    """파일을 다운로드하지 않고 첨부 이름과 Discord 이미지 주소만 수집한다."""
    records = []
    for item in list(attachments)[:20]:
        filename = item.get("filename", "첨부파일") if isinstance(item, dict) else getattr(item, "filename", "첨부파일")
        url = item.get("url", "") if isinstance(item, dict) else getattr(item, "url", "")
        content_type = item.get("content_type", "") if isinstance(item, dict) else getattr(item, "content_type", "")
        image = str(content_type or "").startswith("image/") or str(filename).lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))
        valid_url = isinstance(url, str) and urlsplit(url).scheme == "https" and urlsplit(url).hostname in {"cdn.discordapp.com", "media.discordapp.net"}
        records.append({"filename": redact_content(filename)[:160], "image_url": url if image and valid_url else None})
    return records


def punishment_embed(action, payload, author):
    """집행·변경·실패를 구분하면서 사용자 처벌 로그 양식을 적용한다."""
    names = {"warn": "경고", "fine": "벌금", "timeout": "감옥", "ban": "처형", "review": "관리자 검토", "deferred": "벌금 연동 대기", "invalid": "정책 오류", "confiscate": "재산몰수"}
    kind = names.get(action['punishment_type'], action['punishment_type'])
    colors = {"경고": 0xFFA500, "벌금": 0xFF6600, "감옥": 0xFF2200, "처형": 0xCC0000, "재산몰수":0xC0392B}
    event, result = payload['event'], payload['result']
    successful = result in {"success", "partial"} and action.get('sanction_status') in {"success", "partial"}
    title = f"⚖️ 처벌 집행 로그 | {kind}" if event == '집행 완료' and successful else f"⚖️ {event} 로그 | {kind}"
    if event == '집행 완료' and not successful:
        title = f"⚖️ 처벌 처리 로그 | {kind}"
    embed = discord.Embed(title=title[:256], color=colors.get(kind, 0x95A5A6))
    log_author(embed, action['user_id'], author.get('name'), author.get('avatar_url'))
    actor = payload.get('actor_id') or action.get('executor_id') or author.get('bot_id')
    embed.add_field(name="👤 처벌 대상", value=f"<@{action['user_id']}>", inline=True)
    embed.add_field(name="🛡️ 집행자", value=f"<@{actor}>" if actor else "자동 제재", inline=True)
    embed.add_field(name="🕒 집행 시간" if event == '집행 완료' else "🕒 처리 시간", value=log_time(payload['occurred_at']), inline=False)
    embed.add_field(name="⚖️ 처벌 종류", value=f"**{kind}**", inline=True)
    detail = "경고 통지"
    if kind == "경고" and action.get('warning_message'):
        detail = action['warning_message']
    elif kind == '벌금':
        detail = f"{action.get('fine_amount', 0):,} Nex · 납부 {action.get('fine_paid', 0):,} Nex · 미납 {action.get('fine_due', 0):,} Nex"
    elif kind == '재산몰수':
        detail=f"보유 Nex 전액 몰수 · {action.get('confiscated_amount',0):,} Nex"
    elif kind == '감옥':
        detail = '무기징역' if action.get('timeout_seconds') == -1 else f"{action.get('timeout_seconds', 0):,}초"
    elif kind == '처형':
        detail = "서버 영구 추방" if event == '집행 완료' and successful else payload.get('detail') or event
    elif kind != '경고':
        detail = payload.get('detail') or event
    if event != '집행 완료' or not successful or result == 'partial':
        results = {'success': '완료', 'partial': '일부 처리', 'failed': '실패', 'interrupted': '결과 확인 필요', 'scheduled': '예약 대기', 'review': '관리자 검토'}
        detail += f"\n{event} · {results.get(result, result)}"
        if payload.get('detail') and kind != '처형':
            detail += f"\n{payload['detail']}"
    embed.add_field(name="📋 처벌 내용", value=log_text(detail), inline=True)
    reason = action.get('reason') or '미입력'
    if action.get('matched_words'):
        words = action['matched_words']
        try:
            parsed = json.loads(words)
            words = ', '.join(map(str, parsed)) if isinstance(parsed, list) else words
        except (ValueError, TypeError):
            pass
        reason = reason[:600] + f"\n감지 단어: {str(words)[:250]}"
    if action.get('source') == 'spam':
        reasons = json.loads(action.get('spam_reasons') or '[]')
        count = action.get('spam_count') or 0
        reason = reason[:450] + f"\n도배 감지: {', '.join(reasons)[:300]}\n최근 24시간 {count}회"
        if count >= 5:
            reason += ' · 관리자 검토 필요'
    embed.add_field(name="📄 처벌 사유", value=log_text(reason, quote=True), inline=False)
    embed.add_field(name="대상 ID", value=f"`{action['user_id']}`", inline=True)
    embed.add_field(name="집행자 ID", value=f"`{actor}`" if actor else "자동 제재", inline=True)
    embed.set_footer(text=f"Nexus | 사법 관리 시스템 • 사건번호 #{action['id']:06d}")
    return embed
