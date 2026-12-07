"""저장소를 다운로드·업데이트하고 콘솔 통합 실행부로 실행을 넘긴다."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

REPOSITORY = 'https://github.com/KoreanSniper/Republic_of_Nexus.git'
BRANCH = 'main'
HERE = Path(__file__).resolve().parent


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
        run_command([git, 'pull', '--ff-only', 'origin', BRANCH], target)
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
        announce('pull 충돌이면 로컬 변경사항을 먼저 정리하세요. 자동 stash·reset·강제 덮어쓰기는 하지 않습니다.')
        return 1
    except (OSError, RuntimeError, ValueError) as error:
        announce(f'준비 실패: {error}')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
