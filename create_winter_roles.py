"""Nexus 봇 계정으로 겨울 역할 40개를 생성하고 역할 ID를 출력한다."""

import asyncio
import json
import os
from pathlib import Path
import sys

import discord

from util.public_config import load_public_config

ROOT = Path(__file__).resolve().parent
# 지역 번호, 이모지, 역할명, 색상
ROLE_SPECS = [
    (1, '❄️', '첫눈의 방문자', 'D6EAF8'),
    (1, '🌨️', '설원의 방랑자', 'AED6F1'),
    (1, '💎', '서리의 수호자', '85C1E9'),
    (1, '👑', '설국의 군주', '3498DB'),
    (2, '🌲', '겨울 숲의 주민', 'A3B18A'),
    (2, '🍃', '서리잎', '81B29A'),
    (2, '🦌', '설림의 사슴', '588157'),
    (2, '🌲', '백색 숲의 수호자', '344E41'),
    (3, '🧊', '얼음 조각', 'CAF0F8'),
    (3, '💠', '빙하의 결정', '90E0EF'),
    (3, '🏔️', '만년설', '48CAE4'),
    (3, '💎', '영원의 빙하', '0096C7'),
    (4, '🌙', '겨울달', 'C8B6E2'),
    (4, '⭐', '설야의 별', 'A2A2D0'),
    (4, '🌌', '극야의 여행자', '645CBB'),
    (4, '🔮', '극야의 지배자', '483D8B'),
    (5, '☕', '겨울의 온기', 'DDB892'),
    (5, '🕯️', '눈 속의 등불', 'E9C46A'),
    (5, '🔥', '벽난로의 불꽃', 'F4A261'),
    (5, '☀️', '한겨울의 태양', 'E76F51'),
    (6, '🎄', '겨울 축제', '52B788'),
    (6, '🎁', '눈꽃 선물', 'E5989B'),
    (6, '🔔', '성야의 종소리', 'D4AF37'),
    (6, '🎅', '성탄의 전설', 'C1121F'),
    (7, '☁️', '겨울 구름', 'CED4DA'),
    (7, '🌬️', '북풍의 전령', 'ADB5BD'),
    (7, '🌪️', '눈보라의 기사', '778DA9'),
    (7, '⚜️', '혹한의 대공', '415A77'),
    (8, '🐧', '눈밭의 펭귄', 'BDE0FE'),
    (8, '🦊', '북극여우', 'E2E8F0'),
    (8, '🐻‍❄️', '설원의 백곰', '94A3B8'),
    (8, '🐺', '백야의 늑대', '64748B'),
    (9, '🌟', '오로라의 조각', '80FFDB'),
    (9, '🌈', '극광의 여행자', '64DFDF'),
    (9, '✨', '오로라의 수호자', '9D4EDD'),
    (9, '🌌', '천상의 극광', '7B2CBF'),
    (10, '🥀', '얼어붙은 장미', 'FFC8DD'),
    (10, '🌸', '서리꽃', 'CDB4DB'),
    (10, '🪞', '수정의 정원', 'A2D2FF'),
    (10, '👑', '겨울의 황제', 'B8C0FF'),
]


async def provision_roles(guild):
    """지정된 역할을 순서대로 생성·재사용하고 매 건 ID와 최종 목록을 출력한다."""
    member = guild.me
    if member is None or not member.guild_permissions.manage_roles:
        raise ValueError('Nexus 봇에 역할 관리 권한이 필요합니다.')
    roles = await guild.fetch_roles()
    planned = []
    # 중복 이름과 관리 불가능한 역할은 서버 수정 전에 먼저 검사한다.
    for region, emoji, title, hex_color in ROLE_SPECS:
        name = f'{emoji}ㅣ{title}'
        matches = [role for role in roles if role.name == name]
        if len(matches) > 1:
            raise ValueError(f'같은 이름의 역할이 여러 개입니다: {name}. 중복 역할을 먼저 정리하세요.')
        existing = matches[0] if matches else None
        if existing and (existing.managed or existing.is_default() or existing >= member.top_role):
            raise ValueError(f'봇이 관리할 수 없는 역할입니다: {name}. 역할 순위를 확인하세요.')
        planned.append((region, name, int(hex_color, 16), existing))
    results = []
    for region, name, color, role in planned:
        if role is None:
            role = await guild.create_role(name=name, colour=discord.Colour(color),
                permissions=discord.Permissions.none(), hoist=False, mentionable=False,
                reason='Nexus 지역 겨울 한정 역할 등록')
            status = '생성'
        else:
            status = '기존 역할'
            if role.colour.value != color:
                await role.edit(colour=discord.Colour(color), reason='Nexus 겨울 역할 지정 색상 적용')
                status = '색상 수정'
        row = dict(region=region, name=name, color=f'#{color:06X}', role_id=str(role.id))
        results.append(row)
        print(f'[{status}] 지역 {region:02d} | {name} | #{color:06X} | ID: {role.id}', flush=True)
    print('\n=== 역할 ID 전체 목록 (JSON) ===', flush=True)
    print(json.dumps(results, ensure_ascii=False, indent=2), flush=True)
    return results


class WinterRoleClient(discord.Client):
    """한 번만 역할을 등록한 뒤 자동으로 접속을 종료하는 전용 클라이언트다."""

    def __init__(self, guild_id):
        """지정 서버 캐시에 필요한 최소 인텐트와 실행 상태를 준비한다."""
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents)
        self.guild_id = guild_id
        self.executed = False
        self.failed = False

    async def on_ready(self):
        """재접속 중 중복 실행을 막고 성공·실패에 관계없이 연결을 종료한다."""
        if self.executed:
            return
        self.executed = True
        try:
            guild = self.get_guild(self.guild_id)
            if guild is None:
                raise ValueError('NEXUS_GUILD_ID의 서버를 찾을 수 없습니다. 봇 초대와 설정을 확인하세요.')
            print(f'[Nexus] {guild.name}에서 겨울 역할 40개 등록을 시작합니다.', flush=True)
            await provision_roles(guild)
            print('[완료] 역할 ID를 위에 출력했습니다. 접속을 종료합니다.', flush=True)
        except Exception as error:
            self.failed = True
            print(f'[중단] {error}\n이미 출력된 역할 ID는 유지됩니다. 문제를 수정한 후 재실행하면 기존 역할을 재사용합니다.', flush=True)
        finally:
            await self.close()


async def run_client(token, guild_id):
    """정상 종료 시 WebSocket과 HTTP 연결을 함께 정리한다."""
    async with WinterRoleClient(guild_id) as client:
        await client.start(token)
        return 1 if client.failed else 0


def main():
    """사용자가 실행한 시점에만 토큰을 불러와 지정 서버 역할을 등록한다."""
    import dotenv
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    dotenv.load_dotenv(ROOT / '.env')
    token = os.getenv('NEXUS_BOT_TOKEN', '').strip()
    config = load_public_config()
    guild_id = str(config.get('NEXUS_GUILD_ID') or '').strip()
    if not token or not guild_id.isascii() or not guild_id.isdecimal() or not 0 < int(guild_id) < 2**63:
        print('NEXUS_BOT_TOKEN과 config.json의 NEXUS_GUILD_ID를 설정하세요.', flush=True)
        return 1
    try:
        return asyncio.run(run_client(token, int(guild_id)))
    except discord.LoginFailure:
        print('Nexus 봇 토큰이 올바르지 않습니다.', flush=True)
        return 1
    except KeyboardInterrupt:
        print('\n사용자가 역할 등록을 중단했습니다.', flush=True)
        return 130
    except (discord.HTTPException, OSError) as error:
        print(f'Discord 접속 실패: {type(error).__name__}', flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
