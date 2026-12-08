"""저장소를 다운로드·업데이트하고 콘솔 통합 실행부로 실행을 넘긴다."""

import hashlib
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

REPOSITORY = 'https://github.com/KoreanSniper/Republic_of_Nexus.git'
BRANCH = 'main'
HERE = Path(__file__).resolve().parent
MISSING = object()


def merge_settings(base, local, incoming):
    """로컬에서 변경한 값만 우선하고 나머지는 원격 최신 값과 새 키를 반영한다."""
    if local == base:
        return incoming
    if local is MISSING:
        return MISSING if base is not MISSING else incoming
    if isinstance(local, dict) and isinstance(incoming, dict):
        original = base if isinstance(base, dict) else {}
        result = {}
        for key in list(incoming) + [key for key in local if key not in incoming]:
            value = merge_settings(original.get(key, MISSING), local.get(key, MISSING), incoming.get(key, MISSING))
            if value is not MISSING:
                result[key] = value
        return result
    if isinstance(local, list) and isinstance(incoming, list):
        for key in ('id', 'key', 'value'):
            lists = (local, incoming, base if isinstance(base, list) else [])
            if all(all(isinstance(item, dict) and isinstance(item.get(key), (str, int)) for item in items)
                   and len({item[key] for item in items}) == len(items) for items in lists):
                original = {item[key]: item for item in lists[2]}
                left, right = {item[key]: item for item in local}, {item[key]: item for item in incoming}
                order = list(right) + [ident for ident in left if ident not in right]
                result = []
                for ident in order:
                    value = merge_settings(original.get(ident, MISSING), left.get(ident, MISSING), right.get(ident, MISSING))
                    if value is not MISSING:
                        result.append(value)
                return result
    return local


def atomic_json(path, value):
    """JSON을 같은 폴더의 임시 파일로 기록한 뒤 원자적으로 교체한다."""
    temporary = path.with_suffix(path.suffix + '.tmp')
    with temporary.open('w', encoding='utf-8', newline='\n') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


@contextmanager
def update_lock(target):
    """같은 저장소를 두 실행기가 동시에 갱신하지 못하게 OS 잠금을 유지한다."""
    if not (target / '.git').is_dir():
        raise RuntimeError('일반 Git 체크아웃에서 실행하세요. 이 설정 보호 기능은 worktree를 지원하지 않습니다.')
    with (target / '.git' / 'nexus-starter.lock').open('a+b') as stream:
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError('다른 Starter가 업데이트 중입니다. 완료 후 다시 실행하세요.') from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def protect_settings(git, target):
    """공개 설정만 백업하고 복구 저널 저장 이후 작업 사본의 충돌 요인을 제거한다."""
    staged = run_command([git, 'diff', '--cached', '--name-only'], target, capture=True)
    if staged:
        raise RuntimeError('스테이징된 변경사항이 있습니다. 커밋 또는 스테이징 해제 후 실행하세요.')
    tracked = set(run_command([git, 'ls-tree', '-r', '--name-only', 'HEAD'], target, capture=True).splitlines())
    paths = [target / 'config.json']
    if (target / 'config').is_symlink():
        raise RuntimeError('config 폴더가 심볼릭 링크라 자동 설정 보호를 중단합니다.')
    paths += sorted((target / 'config').glob('*.json'))
    files = []
    head = run_command([git, 'rev-parse', 'HEAD'], target, capture=True)
    backup = target / '.git' / 'nexus-starter-backups' / str(time.time_ns())
    for path in paths:
        if any(word in path.name.lower() for word in ('secret', 'env', 'token', 'password', 'credential')):
            continue
        if path.is_symlink():
            raise RuntimeError('공개 설정이 심볼릭 링크라 자동 갱신하지 않습니다.')
        if not path.is_file():
            continue
        relative = path.relative_to(target).as_posix()
        data = path.read_bytes()
        json.loads(data.decode('utf-8-sig'))
        base = run_command([git, 'show', f'HEAD:{relative}'], target, capture=True) if relative in tracked else None
        if base is not None:
            json.loads(base)
        destination = backup / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        digest = hashlib.sha256(data).hexdigest()
        if hashlib.sha256(destination.read_bytes()).hexdigest() != digest:
            raise RuntimeError('설정 백업 검증에 실패했습니다. 원본을 변경하지 않습니다.')
        files.append(dict(path=relative, base=base, tracked=relative in tracked, sha256=digest))
    # 수동으로 받은 실행기가 원격의 공식 파일과 정확히 같은 경우만 자체 업데이트 충돌을 피한다.
    own_path = target / 'Starter.py'
    if 'Starter.py' in tracked and own_path.is_file() and not own_path.is_symlink():
        dirty = run_command([git,'diff','--name-only','--','Starter.py'],target,capture=True)
        if dirty:
            local_blob = run_command([git,'hash-object','--path=Starter.py','Starter.py'],target,capture=True)
            remote_blob = run_command([git,'rev-parse',f'origin/{BRANCH}:Starter.py'],target,capture=True)
            if local_blob == remote_blob:
                data = own_path.read_bytes()
                saved = backup / 'Starter.py'
                saved.parent.mkdir(parents=True,exist_ok=True)
                with saved.open('xb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                files.append(dict(path='Starter.py',base=None,tracked=True,kind='upstream_copy',
                                  sha256=hashlib.sha256(data).hexdigest()))
    journal = dict(head=head, backup=str(backup.relative_to(target)), files=files)
    atomic_json(target / '.git' / 'nexus-starter-update.json', journal)
    for record in files:
        if record['tracked']:
            run_command([git, 'restore', '--source=HEAD', '--worktree', '--', record['path']], target)
        else:
            (target / record['path']).unlink()
    return journal


def recover_settings(git, target):
    """업데이트 성공·실패·중단 이후 백업 설정을 현재 코드 기준으로 복구한다."""
    journal_path = target / '.git' / 'nexus-starter-update.json'
    if not journal_path.exists():
        return
    journal = json.loads(journal_path.read_text(encoding='utf-8'))
    backup = (target / journal['backup']).resolve()
    allowed = (target / '.git' / 'nexus-starter-backups').resolve()
    if not backup.is_relative_to(allowed):
        raise RuntimeError('설정 백업 경로가 잘못되어 복구를 중단합니다.')
    for record in journal['files']:
        saved = (backup / record['path']).resolve()
        if not saved.is_relative_to(backup) or hashlib.sha256(saved.read_bytes()).hexdigest() != record['sha256']:
            raise RuntimeError('설정 백업이 손상되어 자동 복구를 중단합니다. 백업 폴더를 확인하세요.')
    head = run_command([git, 'rev-parse', 'HEAD'], target, capture=True)
    for record in journal['files']:
        path = target / record['path']
        if not path.resolve().is_relative_to(target.resolve()) or path.is_symlink():
            raise RuntimeError('설정 복구 대상 경로를 확인하세요.')
        original = (backup / record['path']).read_bytes()
        if head == journal['head']:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(original)
            continue
        if record.get('kind') == 'upstream_copy':
            continue
        base = json.loads(record['base']) if record['base'] is not None else MISSING
        local = json.loads(original.decode('utf-8-sig'))
        incoming = json.loads(path.read_text(encoding='utf-8-sig')) if path.is_file() else MISSING
        merged = merge_settings(base, local, incoming)
        if merged is not MISSING:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_json(path, merged)
    journal_path.unlink()
    announce('공개 설정 복구·병합 완료 · 로컬 변경 우선, 원격 새 키 반영')


def pull_preserving_settings(git, target):
    """공개 설정을 보호하며 fast-forward 갱신하고 실패 시에도 원본을 복원한다."""
    with update_lock(target):
        recover_settings(git, target)
        try:
            run_command([git,'fetch','origin',BRANCH],target)
            protect_settings(git, target)
            run_command([git, 'pull', '--ff-only', 'origin', BRANCH], target)
        finally:
            recover_settings(git, target)


def announce(message):
    """다운로드·설치 진행 상황을 콘솔에 표시한다."""
    print(f'[Starter] {message}', flush=True)


def run_command(arguments, cwd=None, capture=False):
    """셸 문자열 없이 명령을 실행하고 실패하면 다음 단계를 중단한다."""
    result = subprocess.run(arguments, cwd=cwd, check=True, text=True, encoding='utf-8',
                            errors='replace', stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else None


def repository_path():
    """기존 체크아웃 안에서는 현재 폴더를 쓰고 단독 배포 시 하위 폴더를 쓴다."""
    if (HERE / '.git').exists():
        return HERE
    return HERE / 'Republic_of_Nexus'


def update_repository(target):
    """최초에는 복제하고 이후에는 지정 저장소 main을 덮어쓰기 없이 갱신한다."""
    git = shutil.which('git')
    if git is None:
        raise RuntimeError('Git을 먼저 설치하고 콘솔을 다시 열어주세요.')
    if not (target / '.git').exists():
        if target.exists() and (not target.is_dir() or any(target.iterdir())):
            raise RuntimeError(f'다운로드 대상이 비어 있지 않습니다: {target}\n기존 파일을 옮기거나 다른 폴더에 Starter.py를 놓으세요.')
        announce(f'최초 다운로드: {target}')
        run_command([git, 'clone', '--branch', BRANCH, '--single-branch', REPOSITORY, str(target)])
    else:
        remote = run_command([git, 'remote', 'get-url', 'origin'], target, capture=True)
        allowed = {REPOSITORY.casefold(), REPOSITORY.removesuffix('.git').casefold(),
                   'git@github.com:koreansniper/republic_of_nexus.git',
                   'ssh://git@github.com/koreansniper/republic_of_nexus.git'}
        if remote.rstrip('/').casefold() not in allowed:
            raise RuntimeError('origin이 Nexus 공식 저장소와 다릅니다. 자동 업데이트를 중단합니다.')
        branch = run_command([git, 'branch', '--show-current'], target, capture=True)
        if branch != BRANCH:
            raise RuntimeError('main 브랜치가 아닙니다. 작업 중인 브랜치를 보존하기 위해 중단합니다.')
        announce('GitHub 최신 코드 확인: git pull --ff-only origin main')
        pull_preserving_settings(git, target)
    if not (target / 'Start.py').is_file():
        raise RuntimeError('내려받은 저장소에 Start.py가 없습니다.')


def prepare_python(target):
    """가상환경을 준비하고 최초 실행 또는 의존성 변경 시 두 봇의 모듈을 설치한다."""
    python = target / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if not python.is_file():
        announce('Python 가상환경을 생성합니다.')
        run_command([sys.executable, '-m', 'venv', str(target / '.venv')], target)
    requirements = [target / name for name in ('requirements.txt', 'requirements-orbit.txt')]
    digest = hashlib.sha256()
    for path in requirements:
        digest.update(path.name.encode('utf-8'))
        digest.update(path.read_bytes())
    signature = digest.hexdigest()
    marker = target / '.venv' / 'starter-requirements.json'
    try:
        installed = json.loads(marker.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        installed = {}
    if installed.get('sha256') != signature:
        announce('Nexus와 ORBIT의 필요 모듈을 설치합니다.')
        run_command([str(python), '-m', 'pip', 'install', '-r', str(requirements[0]),
                     '-r', str(requirements[1])], target)
        marker.write_text(json.dumps({'sha256': signature}) + '\n', encoding='utf-8')
    return python


def main():
    """업데이트와 설치가 성공한 경우에만 Start.py로 실행을 넘긴다."""
    try:
        target = repository_path()
        update_repository(target)
        python = prepare_python(target)
        announce('Start.py 실행 · Nexus와 ORBIT을 함께 시작합니다. 종료: Ctrl+C')
        os.chdir(target)
        # 통합 실행부가 직접 콘솔과 Ctrl+C를 처리하도록 중간 실행기를 교체한다.
        os.execv(str(python), [str(python), '-u', '-X', 'utf8', str(target / 'Start.py')])
    except KeyboardInterrupt:
        announce('사용자가 준비 작업을 취소했습니다.')
        return 130
    except subprocess.CalledProcessError as error:
        announce(f'명령 실행 실패 · 종료 코드 {error.returncode}. 봇을 시작하지 않습니다.')
        announce('공개 설정은 백업에서 복구합니다. 다른 코드 충돌·브랜치 분기는 수동 정리가 필요합니다.')
        return 1
    except (OSError, RuntimeError, ValueError) as error:
        announce(f'준비 실패: {error}')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
