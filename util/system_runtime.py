"""공통 정기 작업·운영 오류·유지보수 상태를 영속적으로 관리한다."""

import asyncio
from contextlib import nullcontext
import hashlib
import json
import logging
from pathlib import Path
import time
import uuid

from util.bot_instance_lock import NexusInstanceLock
from util.database_runtime import migrate_namespace

ROOT=Path(__file__).resolve().parents[1]
LOGGER=logging.getLogger(__name__)
MIGRATIONS=[(1,'공통 운영 작업과 오류',[
    '''CREATE TABLE system_jobs(name TEXT PRIMARY KEY,interval_seconds INTEGER NOT NULL CHECK(interval_seconds>0),
       last_processed INTEGER,next_due INTEGER NOT NULL,lease_until INTEGER NOT NULL DEFAULT 0,owner TEXT,
       attempts INTEGER NOT NULL DEFAULT 0,error_id TEXT)''',
    '''CREATE TABLE system_errors(id TEXT PRIMARY KEY,component TEXT NOT NULL,error_type TEXT NOT NULL,
       message TEXT NOT NULL,created_at INTEGER NOT NULL)'''])]


def migrate_system(db):
    """기존 기능별 스키마를 유지하며 공통 이름공간의 버전만 순차 적용한다."""
    migrate_namespace(db,'system',MIGRATIONS)


def settings(root=ROOT):
    """토큰 없이 공개 시스템 설정을 읽고 잘못된 운영 값을 거부한다."""
    value=json.loads((Path(root)/'config/system.json').read_text(encoding='utf-8-sig'))
    for key in ('backup_interval_seconds','backup_keep','scheduler_poll_seconds'):
        if type(value.get(key)) is not int or value[key]<1:raise ValueError(f'config/system.json의 {key}는 양의 정수여야 합니다.')
    return value


def state_path(root=ROOT):
    """DB 복원에도 유지되어야 하는 운영 상태 경로를 반환한다."""
    return Path(root)/'data/runtime/system-state.json'


def read_state(root=ROOT):
    """운영 상태가 없으면 정상 모드로 시작하고 손상되었으면 임의 실행을 거부한다."""
    path=state_path(root)
    if not path.exists():return dict(maintenance=False,reason='',notices=[])
    value=json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value,dict) or type(value.get('maintenance')) is not bool or not isinstance(value.get('notices',[]),list):
        raise ValueError('운영 상태 파일 형식이 올바르지 않습니다.')
    return value


def mutate_state(root,update):
    """상태를 읽는 시점부터 저장할 때까지 잠가 동시 갱신 유실을 막는다."""
    path=state_path(root);path.parent.mkdir(parents=True,exist_ok=True)
    with NexusInstanceLock(path.with_suffix('.lock'),message='다른 운영 설정 변경이 진행 중입니다. 잠시 후 다시 시도하세요.'):
        value=read_state(root);update(value)
        temporary=path.with_name(path.name+'.tmp')
        temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')
        temporary.replace(path)
        return value


def change_state(root=ROOT,**changes):
    """지정한 운영 필드만 원자적으로 변경하고 나머지는 보존한다."""
    return mutate_state(root,lambda value:value.update(changes))


def set_maintenance(enabled,reason,actor,root=ROOT,restore=None):
    """점검 상태와 게시할 공지를 한 번에 저장하며 복원 예약을 명시적으로 관리한다."""
    def update(value):
        """현재 공지 대기열에 새 공지를 추가하고 모드를 함께 바꾼다."""
        notices=list(value.get('notices',[]))
        notices.append(dict(id=uuid.uuid4().hex,enabled=bool(enabled),reason=reason[:1000],at=int(time.time())))
        value.update(maintenance=bool(enabled),reason=reason[:1000],actor=actor,updated_at=int(time.time()),notices=notices,pending_restore=restore if enabled else None)
    return mutate_state(root,update)


def acknowledge_notice(ident,root=ROOT):
    """동시에 새 공지가 추가되어도 전송한 공지 하나만 제거한다."""
    def update(value):
        """다른 공지는 순서와 내용을 그대로 유지한다."""
        value['notices']=[n for n in value.get('notices',[]) if n['id']!=ident]
    return mutate_state(root,update)


def record_error(db,component,error):
    """민감한 예외 본문 대신 추적 번호·종류를 저장하고 상세 스택은 운영 로그에 남긴다."""
    ident=uuid.uuid4().hex[:12]
    LOGGER.error('운영 오류 %s · %s',ident,component,exc_info=(type(error),error,error.__traceback__))
    if db.in_transaction:return ident
    with db:
        db.execute('INSERT INTO system_errors VALUES (?,?,?,?,?)',(ident,component[:100],type(error).__name__,'운영 로그에서 추적 번호를 확인하세요.',int(time.time())))
        db.execute('DELETE FROM system_errors WHERE id NOT IN (SELECT id FROM system_errors ORDER BY created_at DESC LIMIT 200)')
    return ident


class Scheduler:
    """마지막 처리·다음 예정 시각과 임대를 저장하는 재시도 가능한 작업자다."""

    def __init__(self,db):
        """호출자가 지정한 DB만 사용하고 작업 소유자를 구분한다."""
        self.db=db;self.handlers={};self.owner=uuid.uuid4().hex

    def register(self,name,interval,handler,now=None):
        """재시작 시 예정 시각은 유지하고 현재 실행 함수만 연결한다."""
        now=int(time.time()) if now is None else now
        with self.db:
            self.db.execute('INSERT INTO system_jobs(name,interval_seconds,next_due) VALUES (?,?,?) ON CONFLICT(name) DO UPDATE SET interval_seconds=excluded.interval_seconds',
                (name,interval,now))
        self.handlers[name]=handler

    async def tick(self,now=None):
        """임대한 작업만 실행하고 실패 시 같은 예정 건을 유지하여 다시 처리한다."""
        now=int(time.time()) if now is None else now
        for name,handler in list(self.handlers.items()):
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                row=self.db.execute('SELECT * FROM system_jobs WHERE name=?',(name,)).fetchone()
                if not row or row['next_due']>now or row['lease_until']>now:continue
                self.db.execute('UPDATE system_jobs SET owner=?,lease_until=?,attempts=attempts+1 WHERE name=?',(self.owner,now+300,name))
            try:
                await handler(row['next_due'])
            except asyncio.CancelledError:
                with self.db:self.db.execute('UPDATE system_jobs SET lease_until=0 WHERE name=? AND owner=?',(name,self.owner))
                raise
            except Exception as error:
                ident=record_error(self.db,name,error)
                with self.db:self.db.execute('UPDATE system_jobs SET error_id=?,lease_until=? WHERE name=? AND owner=?',(ident,now+30,name,self.owner))
            else:
                # 백업·체크포인트 같은 운영 작업은 장기 중단 뒤 현재 상태로 한 번 병합한다.
                next_due=row['next_due']+((max(now,row['next_due'])-row['next_due'])//row['interval_seconds']+1)*row['interval_seconds']
                with self.db:self.db.execute('UPDATE system_jobs SET last_processed=?,next_due=?,lease_until=0,owner=NULL,error_id=NULL WHERE name=? AND owner=?',
                    (row['next_due'],next_due,name,self.owner))


async def allow_interaction(bot,interaction,root=ROOT):
    """유지보수 중 일반 사용자의 명령·기존 버튼·모달을 막고 관리자는 허용한다."""
    from util.command_guide import is_staff,command_path
    if interaction.guild_id!=bot.target_guild.id:return False
    from util.tutorial import allow_tutorial
    if not await allow_tutorial(bot,interaction,root):return False
    try:value=read_state(root)
    except (ValueError,OSError):value=dict(maintenance=True,reason='운영 설정 확인 중입니다.')
    if not value['maintenance']:return True
    if command_path(interaction) in ('봇정보','시스템상태','도움말'):return True
    member=interaction.user
    if getattr(member,'guild',None) and is_staff(member,getattr(bot,'public_config',{})):return True
    import discord
    if interaction.type==discord.InteractionType.autocomplete:await interaction.response.autocomplete([])
    else:
        text='현재 서버 기능을 점검 중입니다. 잠시 후 다시 이용해주세요.'
        if value.get('reason'):text+='\n'+discord.utils.escape_mentions(value['reason'])[:1000]
        if interaction.response.is_done():await interaction.followup.send(text,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
        else:await interaction.response.send_message(text,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
    return False


def install_interaction_guard(bot,root=ROOT):
    """현재 discord.py ViewStore 진입점을 감싸 영구·동적 버튼과 모달에도 점검 제한을 적용한다."""
    store=bot._connection._view_store
    if getattr(store,'_nexus_guard',False):return
    original_view,original_modal=store.dispatch_view,store.dispatch_modal

    async def guarded_view(component_type,custom_id,interaction):
        """일반·DynamicItem 버튼을 실행하기 전에 운영 상태를 검사한다."""
        if await allow_interaction(bot,interaction,root):original_view(component_type,custom_id,interaction)

    async def guarded_modal(custom_id,interaction,components,resolved):
        """열어 둔 모달도 제출 시점에 점검 여부를 다시 확인한다."""
        if await allow_interaction(bot,interaction,root):original_modal(custom_id,interaction,components,resolved)

    def dispatch_view(component_type,custom_id,interaction):
        """Discord의 동기 디스패치 요청을 관리되는 비동기 작업으로 보낸다."""
        store.add_task(asyncio.create_task(guarded_view(component_type,custom_id,interaction)))

    def dispatch_modal(custom_id,interaction,components,resolved):
        """모달 디스패치 요청을 관리되는 비동기 작업으로 보낸다."""
        store.add_task(asyncio.create_task(guarded_modal(custom_id,interaction,components,resolved)))

    store.dispatch_view=dispatch_view;store.dispatch_modal=dispatch_modal;store._nexus_guard=True
