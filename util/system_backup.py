"""온라인 SQLite 백업 묶음과 봇 종료 후 선택 복원을 제공한다."""

from contextlib import closing,ExitStack
from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid

from util.bot_instance_lock import NexusInstanceLock
from util.reform_preparation import backup_database,integrity
from util.system_runtime import ROOT,settings,change_state,read_state


def database_paths(root=ROOT):
    """공개 경로 설정으로 백업할 국가·음성·토론 DB만 고정한다."""
    root=Path(root)
    from util.public_config import load_public_config
    public=load_public_config(root/'config.json') if (root/'config.json').exists() else {}
    elections=json.loads((root/'config/elections.json').read_text(encoding='utf-8-sig')) if (root/'config/elections.json').exists() else {}
    paths=dict(nexus=root/'data/nexus.db',orbit=Path(public.get('ORBIT_DATABASE_PATH') or 'data/orbit/orbit.db'),
        debate=Path(elections.get('debate',{}).get('bridge_path') or 'data/election_debate.db'))
    for name,path in paths.items():
        if not path.is_absolute():path=root/path if name!='nexus' else path
        path=path.resolve()
        if path.suffix not in ('.db','.sqlite','.sqlite3') or any(word in path.name.lower() for word in ('.env','secret','token')):
            raise ValueError('백업 대상은 공개 설정의 SQLite DB 경로여야 합니다.')
        paths[name]=path
    if len(set(paths.values()))!=len(paths):raise ValueError('국가·음성·토론 DB 경로가 중복됩니다.')
    return paths


def backup_directory(root=ROOT):
    """원본 데이터 및 토큰과 분리된 백업 디렉터리를 반환한다."""
    return Path(root)/'backup/system'


def checksum(path):
    """큰 DB도 메모리에 모두 읽지 않고 SHA-256을 계산한다."""
    digest=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):digest.update(block)
    return digest.hexdigest()


def validate_backup(ident,root=ROOT):
    """선택한 백업 경로·DB 종류·해시·SQLite 무결성을 모두 확인한다."""
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,100}',ident):raise ValueError('백업 목록의 ID를 선택하세요.')
    directory=backup_directory(root).resolve()/ident
    if directory.resolve().parent!=backup_directory(root).resolve():raise ValueError('잘못된 백업 경로입니다.')
    manifest=json.loads((directory/'manifest.json').read_text(encoding='utf-8'))
    expected=database_paths(root)
    if manifest.get('format')!=1 or not isinstance(manifest.get('databases'),dict) or 'nexus' not in manifest['databases']:
        raise ValueError('이 프로그램에서 만든 국가 DB 백업이 아닙니다.')
    for name,item in manifest['databases'].items():
        if name not in expected or item.get('file')!=name+'.sqlite3':raise ValueError('백업 DB 종류가 올바르지 않습니다.')
        path=directory/item['file']
        if path.resolve().parent!=directory.resolve() or checksum(path)!=item['sha256']:raise ValueError('백업이 손상되었거나 변경되었습니다.')
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:integrity(db)
    return manifest,directory


def list_backups(root=ROOT):
    """완료된 백업의 공개 메타데이터만 최신순으로 읽는다."""
    result=[]
    for path in backup_directory(root).glob('*/manifest.json'):
        try:
            value=json.loads(path.read_text(encoding='utf-8'))
            if value.get('format')==1:result.append(dict(id=path.parent.name,created_at=value['created_at'],reason=value.get('reason',''),databases=list(value['databases'])))
        except (ValueError,OSError,KeyError):continue
    return sorted(result,key=lambda row:(row['created_at'],row['id']),reverse=True)


def make_backup(root=ROOT,reason='정기 백업',key=None):
    """WAL의 확정 거래를 SQLite Backup API로 저장하고 완료 manifest를 마지막에 발행한다."""
    root=Path(root);base=backup_directory(root);base.mkdir(parents=True,exist_ok=True)
    ident=key or datetime.now(timezone.utc).strftime('b-%Y%m%dT%H%M%S-')+uuid.uuid4().hex[:8]
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,100}',ident):raise ValueError('잘못된 백업 ID입니다.')
    with NexusInstanceLock(base/'backup.lock',message='다른 백업 작업이 진행 중입니다. 잠시 후 다시 시도하세요.'):
        target=base/ident
        if target.resolve().parent!=base.resolve():raise ValueError('백업 대상 경로가 올바르지 않습니다.')
        if (target/'manifest.json').exists():validate_backup(ident,root);return ident
        if target.exists():
            # 실패한 예정 작업은 같은 식별자에 안전하게 다시 생성한다.
            for old in target.iterdir():
                if old.name not in ('nexus.sqlite3','orbit.sqlite3','debate.sqlite3'):raise ValueError('백업 폴더에 알 수 없는 파일이 있습니다.')
                old.unlink()
        target.mkdir(exist_ok=True)
        sources=database_paths(root)
        if not sources['nexus'].is_file():raise ValueError('국가 DB가 없어 백업하지 않았습니다.')
        manifest=dict(format=1,created_at=int(time.time()),reason=reason[:200],databases={})
        for name,source in sources.items():
            if not source.is_file():continue
            output=target/(name+'.sqlite3')
            backup_database(source,output)
            manifest['databases'][name]=dict(file=output.name,sha256=checksum(output),size=output.stat().st_size)
        (target/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
        return ident


def prune_backups(root=ROOT):
    """예약된 복원과 직전 복원 안전 백업을 보호하며 보관 개수를 적용한다."""
    keep=settings(root)['backup_keep'];state=read_state(root)
    protected={state.get('pending_restore'),state.get('last_restore_safety')}
    base=backup_directory(root).resolve()
    for row in list_backups(root)[keep:]:
        if row['id'] in protected:continue
        path=base/row['id']
        if path.resolve().parent!=base:raise ValueError('백업 정리 경로가 올바르지 않습니다.')
        entries=list(path.iterdir())
        if any(p.name not in ('manifest.json','nexus.sqlite3','orbit.sqlite3','debate.sqlite3') or p.is_dir() or p.is_symlink() for p in entries):continue
        for item in entries:item.unlink()
        path.rmdir()


def copy_into(source,destination):
    """완전히 닫힌 운영 DB에 검증된 SQLite 스냅샷을 원자적 Backup API로 반영한다."""
    destination.parent.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(source.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as origin,closing(sqlite3.connect(destination,timeout=3)) as target:
        deadline=time.monotonic()+60

        def progress(status,remaining,total):
            """외부 프로그램이 DB를 잡고 있으면 복원이 무한 대기하지 않게 한다."""
            if time.monotonic()>deadline:raise TimeoutError('복원 대기 제한을 초과했습니다.')

        origin.backup(target,pages=256,progress=progress)
        integrity(target)
        target.execute('PRAGMA wal_checkpoint(TRUNCATE)')


def restore_backup(ident,root=ROOT):
    """두 봇이 종료된 경우만 복원하고 사전 안전 백업·복원 감사 이력을 남긴다."""
    root=Path(root)
    with ExitStack() as stack:
        for name in ('nexus.gateway.lock','orbit.gateway.lock'):
            stack.enter_context(NexusInstanceLock(root/'data/runtime'/name,message='복원하려면 Nexus와 ORBIT을 모두 종료하세요.'))
        manifest,directory=validate_backup(ident,root)
        paths=database_paths(root)
        for name in manifest['databases']:
            path=paths[name]
            if path.exists():
                with closing(sqlite3.connect(path,timeout=1)) as db:
                    busy=db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                    if busy and busy[0]:raise ValueError('DB가 사용 중입니다. 두 봇과 DB 편집기를 종료하세요.')
                    db.execute('BEGIN EXCLUSIVE');db.rollback()
        safety=make_backup(root,'복원 직전 안전 백업')
        safety_manifest,safety_dir=validate_backup(safety,root)
        change_state(root,maintenance=True,reason='DB 복원 후 점검 중입니다.',last_restore_safety=safety)
        changed=[]
        existed={name:paths[name].exists() for name in manifest['databases']}
        try:
            for name,item in manifest['databases'].items():
                changed.append(name);copy_into(directory/item['file'],paths[name])
        except BaseException:
            for name in reversed(changed):
                if name in safety_manifest['databases']:copy_into(safety_dir/safety_manifest['databases'][name]['file'],paths[name])
                elif not existed[name]:
                    for suffix in ('','-wal','-shm'):
                        path=Path(str(paths[name])+suffix)
                        if path.parent.resolve()!=paths[name].parent.resolve():raise ValueError('복원 롤백 경로가 올바르지 않습니다.')
                        path.unlink(missing_ok=True)
            raise
        journal=root/'data/runtime/restore-history.jsonl';journal.parent.mkdir(parents=True,exist_ok=True)
        with journal.open('a',encoding='utf-8') as stream:stream.write(json.dumps(dict(backup=ident,safety=safety,at=int(time.time()),databases=list(manifest['databases'])),ensure_ascii=False)+'\n')
        change_state(root,pending_restore=None,last_restore=ident,last_restore_at=int(time.time()))
        return safety
