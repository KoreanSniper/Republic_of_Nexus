"""GUI 없이 콘솔 하나에서 Nexus·ORBIT·DECOY를 독립적으로 실행한다."""

import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent


def python_executable():
    """프로젝트 가상환경이 있으면 우선 사용하고 없으면 현재 Python을 사용한다."""
    candidate = ROOT / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if candidate.is_file():
        return str(candidate)
    executable = Path(sys.executable)
    if executable.name.lower() == 'pythonw.exe':
        executable = executable.with_name('python.exe')
    return str(executable)


def print_log(name, line):
    """각 봇의 출력 출처를 콘솔에 표시한다."""
    print(f'[{name}] {line.rstrip()}', flush=True)


def read_logs(name, process):
    """봇별 로그 파이프를 계속 비워 한 봇의 출력이 다른 봇을 막지 않게 한다."""
    try:
        for line in process.stdout:
            print_log(name, line)
    except (OSError, ValueError):
        pass
    finally:
        process.stdout.close()


def spawn_bot(name, entrypoint, executable=None):
    """모듈을 직접 가져오지 않고 별도 Python 프로세스로 봇을 시작한다."""
    options = dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == 'nt' else dict(start_new_session=True)
    process = subprocess.Popen(
        [executable or python_executable(), '-u', '-X', 'utf8', str(entrypoint), '--launcher-control'],
        cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding='utf-8', errors='replace', bufsize=1, **options)
    reader = threading.Thread(target=read_logs, args=(name, process), daemon=True)
    reader.start()
    print_log('Start', f'{name} 시작 · PID {process.pid}')
    return process, reader


def request_stop(process):
    """기존 봇의 제어 파이프로 정상 종료를 요청한다."""
    try:
        process.stdin.write('NEXUS_STOP\n')
        process.stdin.flush()
        process.stdin.close()
    except (OSError, ValueError):
        pass


def stop_bots(children, timeout=12):
    """모든 봇에 동시에 정상 종료를 요청하고 응답하지 않는 자식만 강제 종료한다."""
    writers = {}
    for name, process, reader in children:
        if process.poll() is None:
            writer = threading.Thread(target=request_stop, args=(process,), daemon=True)
            writers[process] = writer
            writer.start()
    deadline = time.monotonic() + timeout
    for name, process, reader in children:
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            print_log('Start', f'{name} 종료 대기 시간 초과 · 강제 종료')
            if os.name == 'nt':
                # 이 실행기가 만든 PID의 하위 FFmpeg 등만 정리한다.
                try:
                    subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if process.poll() is None:
                process.kill()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                print_log('Start', f'{name} 종료 상태를 확인하지 못했습니다.')
        reader.join(timeout=1)
        writer = writers.get(process)
        if writer:
            writer.join(timeout=0.2)
        if writer is None or not writer.is_alive():
            process.stdin.close()


def main():
    """세 봇을 독립적으로 시작하고 Ctrl+C가 오면 함께 종료한다."""
    children = []
    result = 0
    print_log('Start', 'Nexus · ORBIT · DECOY 콘솔 실행 · 함께 종료하려면 Ctrl+C')
    try:
        for name, filename in (('Nexus', 'main.py'), ('ORBIT', 'orbit_main.py'), ('DECOY', 'decoy_main.py')):
            try:
                process, reader = spawn_bot(name, ROOT / filename)
                children.append((name, process, reader))
            except OSError as error:
                print_log('Start', f'{name} 실행 실패: {error}')
                result = 1
        reported = set()
        while True:
            running = False
            for name, process, reader in children:
                code = process.poll()
                if code is None:
                    running = True
                elif name not in reported:
                    print_log('Start', f'{name} 종료 · 코드 {code}')
                    reported.add(name)
                    if code:
                        result = 1
            if not running:
                break
            time.sleep(0.2)
    except KeyboardInterrupt:
        print_log('Start', '봇들을 종료합니다.')
    finally:
        # 종료 처리 중 다시 누른 Ctrl+C가 자식 정리를 끊지 않게 한다.
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            stop_bots(children)
        finally:
            signal.signal(signal.SIGINT, previous)
    return result


if __name__ == '__main__':
    raise SystemExit(main())
