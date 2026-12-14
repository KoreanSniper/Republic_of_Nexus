"""민원 접수 설정·임베드·권한·전용 DB 스키마를 제공한다."""

import json
import discord


def ticket_config(values):
    """선택 목록과 관리자 역할을 검사하고 비어 있는 채널 설정은 비활성화한다."""
    result = {"roles": [], "types": values.get("TICKET_TYPES", [])}
    for key, name in (("TICKET_CHANNEL_ID", "channel"), ("TICKET_CATEGORY_ID", "category")):
        raw = str(values.get(key) or "").strip()
        if raw and (not raw.isascii() or not raw.isdecimal() or not 0 < int(raw) < 2**63):
            raise ValueError(f"{key}에는 채널 ID를 입력하세요.")
        result[name] = int(raw) if raw else None
    roles = values.get("TICKET_ADMIN_ROLE_IDS", [])
    if not isinstance(roles, list):
        raise ValueError("TICKET_ADMIN_ROLE_IDS는 역할 ID 목록이어야 합니다.")
    for raw in roles:
        raw = str(raw)
        if not raw.isascii() or not raw.isdecimal() or not 0 < int(raw) < 2**63:
            raise ValueError("관리자 역할 ID를 확인하세요.")
        result["roles"].append(int(raw))
    types = result["types"]
    if not isinstance(types, list) or len(types) > 25:
        raise ValueError("민원·신고 종류는 최대 25개 목록이어야 합니다.")
    seen = set()
    for item in types:
        if not isinstance(item, dict) or item.get("kind") not in ("민원", "신고"):
            raise ValueError("접수 종류의 kind는 민원 또는 신고여야 합니다.")
        if not isinstance(item.get("name"), str) or not 1 <= len(item["name"]) <= 90:
            raise ValueError("접수 종류 이름은 1~90자여야 합니다.")
        value = item.get("value")
        if not isinstance(value, str) or not 1 <= len(value) <= 100 or value in seen:
            raise ValueError("접수 종류 value는 중복되지 않는 1~100자여야 합니다.")
        seen.add(value)
    result["roles"] = sorted(set(result["roles"]))
    return result


def migrate_tickets(db):
    """기존 시민·경제 데이터를 보존하며 민원과 삭제 예약을 추가한다."""
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS service_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
            request_id TEXT NOT NULL UNIQUE, opener_id INTEGER NOT NULL,
            kind TEXT NOT NULL, type_value TEXT NOT NULL, type_name TEXT NOT NULL,
            channel_id INTEGER UNIQUE, message_id INTEGER,
            status TEXT NOT NULL DEFAULT 'creating', created_at INTEGER NOT NULL,
            delete_at INTEGER, delete_by INTEGER, retry_at INTEGER NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT ''
        )""")
        columns={row[1] for row in db.execute('PRAGMA table_info(service_tickets)')}
        if 'report_json' not in columns:
            db.execute("ALTER TABLE service_tickets ADD COLUMN report_json TEXT NOT NULL DEFAULT '{}'")


def report_text(value,limit=1000):
    """신고 원문을 멘션 알림·서식 위장 없이 길이 제한 안에서 표시한다."""
    text=discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)))
    return text if len(text)<=limit else text[:limit-1]+'…'


def add_report_fields(embed,report):
    """보존한 신고 대상·설명·메시지 증거를 접수 안내에 함께 표시한다."""
    if not report:return
    embed.add_field(name='신고 대상',value=f"{report_text(report['target_name'],100)}\n사용자 ID: `{report['target_id']}`",inline=False)
    description=report_text(report['description'],1800)
    embed.add_field(name='신고 설명',value=description[:1000],inline=False)
    if len(description)>1000:embed.add_field(name='신고 설명 · 계속',value=description[1000:],inline=False)
    if report.get('evidence'):embed.add_field(name='추가 증거·참고 자료',value=report_text(report['evidence'],800),inline=False)
    if report['source']=='message':
        embed.add_field(name='신고 메시지',value=f"[원본 메시지 보기]({report['message_url']})\n채널: <#{report['channel_id']}> · 메시지 ID: `{report['message_id']}`",inline=False)
        embed.add_field(name='접수 당시 메시지 내용',value=report_text(report.get('content') or '(텍스트 없음)',1000),inline=False)
        attachments=report.get('attachments',[])
        if attachments:embed.add_field(name='첨부파일 정보',value=report_text('\n'.join(attachments),800),inline=False)
    embed.add_field(name='접수 시각',value=f"<t:{report['submitted_at']}:F>",inline=False)


def ticket_staff(member, role_ids):
    """서버 소유자와 지정된 관리자 역할 보유자에게만 삭제를 허용한다."""
    return not member.bot and (member.id == member.guild.owner_id or
                              any(role.id in role_ids and not role.is_default() for role in member.roles))


def ticket_overwrites(guild, opener, roles, bot_member=None):
    """카테고리 공개 권한을 상속하지 않고 접수자·관리자·국왕·봇만 보이게 한다."""
    result = {guild.default_role: discord.PermissionOverwrite(view_channel=False)}
    for member in (opener, guild.owner, bot_member or guild.me):
        if member is not None:
            result[member] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                read_message_history=True, attach_files=True, embed_links=True)
    for role in roles:
        if role.is_default():
            raise ValueError("@everyone은 민원 관리자 역할로 지정할 수 없습니다.")
        result[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
            read_message_history=True, attach_files=True, embed_links=True)
    return result


def require_ticket_creation_permissions(category, member):
    """채널 생성과 명시적 허용에 실제로 부족한 권한만 안내한다."""
    guild_permissions=member.guild_permissions
    category_permissions=category.permissions_for(member)
    if guild_permissions.administrator:
        return
    names={'manage_channels':'채널 관리','view_channel':'채널 보기','send_messages':'메시지 보내기',
           'read_message_history':'메시지 기록 보기','attach_files':'파일 첨부','embed_links':'링크 첨부(Embed)'}
    missing=[label for key,label in names.items() if getattr(guild_permissions,key,None) is False
             and getattr(category_permissions,key,None) is False]
    if missing:
        raise ValueError('민원 채널을 만들 수 없습니다. 봇 역할 또는 민원 카테고리에서 다음 권한을 허용하세요: '+', '.join(missing))


def intake_embed():
    """공개 접수 패널에 개인정보 없이 종류 선택 방법을 안내한다."""
    embed = discord.Embed(title="📮 민원 · 신고 접수", color=0x245C66,
        description="아래 목록에서 접수 종류를 선택해주세요.\n접수자와 지정 관리자·국왕이 대화할 수 있는 전용 채널이 생성됩니다.\n\n자세한 내용과 자료는 생성된 채널에 자유롭게 남겨주세요.")
    embed.set_footer(text="접수 내용은 공개 채널에 작성하지 마세요.")
    return embed


def ticket_embed(row, owner_id, roles, deleting=False):
    """전용 채널에 접수 종류와 관리자 호출·삭제 정책을 표시한다."""
    embed = discord.Embed(title=f"📂 {row['kind']} #{row['id']:06d} · {row['type_name']}", color=0x245C66,
        description=f"접수자: <@{row['opener_id']}>\n담당자: <@{owner_id}> " + " ".join(f"<@&{role.id}>" for role in roles))
    embed.add_field(name="상담 안내", value="이 채널에서 내용과 자료를 자유롭게 남겨주세요. 지정 관리자와 국왕이 확인합니다.", inline=False)
    report=json.loads(dict(row).get('report_json') or '{}')
    add_report_fields(embed,report)
    embed.add_field(name="채널 삭제", value="삭제 예약됨 · 예약 시각 10초 후 채널과 대화 내용이 삭제됩니다." if deleting else
                    "지정 관리자 또는 국왕이 삭제 버튼을 누르면 10초 후 이 채널과 대화 내용이 삭제됩니다.", inline=False)
    embed.set_footer(text="서버 관리자 권한 보유자는 Discord 권한에 따라 채널을 볼 수 있습니다.")
    return embed
