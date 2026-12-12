"""봇·운영 DB를 실행하지 않고 실제 명령 정의에서 두 봇의 사용 안내서를 생성한다."""

import importlib
from pathlib import Path
import sys
from types import ModuleType,SimpleNamespace

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


def command_sets():
    """명령 정의만 로드하고 운영 DB 모듈은 접근할 수 없는 대역으로 교체한다."""
    if 'util.db_setup' in sys.modules:raise RuntimeError('이 문서 생성기는 독립 프로세스에서 실행해주세요.')
    module=ModuleType('util.db_setup');module.db=object();sys.modules['util.db_setup']=module
    from discord import app_commands
    official=importlib.import_module('cogs.official_commands').OfficialCommands
    nexus=list(official.__cog_app_commands__)
    for name,cls,attr in [('cogs.stock_market','StockMarketCog','stocks'),('cogs.political_games','Politics','elections'),
                         ('cogs.political_games','Politics','revolutions'),('cogs.content','Content','quests'),
                         ('cogs.profiles','Profiles','profiles'),('cogs.work','Work','work'),('cogs.quotes','Quotes','quote'),
                         ('cogs.events','Events','events'),('cogs.message_builder','MessageBuilder','messages')]:
        nexus.append(getattr(getattr(importlib.import_module(name),cls),attr))
    tickets=object.__new__(importlib.import_module('cogs.tickets').Tickets)
    profiles=object.__new__(importlib.import_module('cogs.profiles').Profiles)
    nexus.extend([app_commands.ContextMenu(name='메시지 신고',callback=tickets.report_message),
                  app_commands.ContextMenu(name='사용자 신고',callback=tickets.report_user),
                  app_commands.ContextMenu(name='프로필 보기',callback=profiles.context_profile)])
    orbit=list(importlib.import_module('orbit.commands').OrbitCommands.__cog_app_commands__)
    return {'Nexus':nexus,'ORBIT':orbit}


def generate():
    """모든 등록 명령의 설명·권한·사용법·인자를 UTF-8 문서로 출력한다."""
    from util.command_guide import apply_command_guide,leaf_commands,command_entry
    lines=['# Nexus·ORBIT 명령어 사용 안내','',
        '실제 등록되는 명령 정의에서 생성한 안내서입니다. `<인자>`는 필수, `[인자]`는 선택입니다.',
        '관리자 전용 명령은 지정 서버의 모든 채널에서 사용할 수 있으며 기능별 관리자 권한이 필요합니다.',
        'Nexus에서는 `/도움말` 또는 `/도움말 명령어:계좌 송금`으로 같은 사용법을 확인할 수 있습니다.','']
    count=0
    for bot,commands in command_sets().items():
        tree=SimpleNamespace(get_commands=lambda **kwargs:commands)
        apply_command_guide(tree,None);entries=[command_entry(command) for command in leaf_commands(tree,None)]
        lines.extend([f'## {bot} ({len(entries)}개)',''])
        for entry in entries:
            lines.extend([f'### {entry["name"]}','',entry['description'],'',f'- 권한: {entry["permission"]}',f'- 사용: `{entry["usage"]}`'])
            if entry['parameters']:
                lines.extend(f'- 인자 `{name}`: {description}' for name,description in entry['parameters'])
            else:lines.append('- 입력 인자: 없음. 우클릭 명령은 선택한 메시지·사용자가 대상입니다.' if '우클릭' in entry['usage'] else '- 입력 인자: 없음.')
            lines.append('');count+=1
    (ROOT/'docs/COMMAND_GUIDE.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    print(f'Generated {count} command entries without gateway or production DB')


if __name__=='__main__':
    generate()
