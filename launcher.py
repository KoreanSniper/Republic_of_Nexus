"""Nexus GUI 실행기의 진입점과 비밀 파일을 제외하는 코드 변경 감시 함수를 제공한다."""

import hashlib
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENTRYPOINT = ROOT / "main.py"
IGNORED_DIRECTORIES = {
    ".venv", "venv", ".git", "__pycache__", "data", "backup", "backups",
    "asset", "docs", "logs", ".pytest_cache", ".ruff_cache",
}
SENSITIVE_NAMES = ("secret", "token", "credential", "env")


def source_snapshot(previous=None, project="Nexus"):
    """실행기·비밀 파일·데이터 폴더를 제외한 Python 코드의 내용 지문을 수집한다."""
    previous = previous or {}
    snapshot = {}
    for directory, subdirectories, filenames in os.walk(ROOT, followlinks=False):
        parent = Path(directory)
        subdirectories[:] = [
            name for name in subdirectories
            if name.lower() not in IGNORED_DIRECTORIES
            and not any(marker in name.lower() for marker in SENSITIVE_NAMES)
            and not (parent / name).is_symlink()
        ]
        for filename in filenames:
            if not filename.lower().endswith(".py") or any(marker in filename.lower() for marker in SENSITIVE_NAMES):
                continue
            path = parent / filename
            if path in (Path(__file__).resolve(), ROOT / "launcher_window.py") or path.is_symlink():
                continue
            relative = path.relative_to(ROOT).as_posix()
            orbit_source = relative.startswith(("orbit/", "tests/test_orbit")) or relative in {"orbit_main.py", "orbit_launcher.py"}
            decoy_source = relative.startswith(("decoy/", "tests/test_decoy")) or relative == "decoy_main.py"
            source_project = "ORBIT" if orbit_source else "DECOY" if decoy_source else "Nexus"
            if project != source_project:
                continue
            try:
                snapshot[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                # 편집기가 저장 중인 파일은 직전 지문을 유지하고 다음 주기에 다시 읽는다.
                if relative in previous:
                    snapshot[relative] = previous[relative]
    return snapshot


def changed_paths(before, after):
    """새 파일·수정 파일·삭제 파일의 상대 경로를 정렬해서 반환한다."""
    return sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))


def main():
    """콘솔 대신 tkinter 실행기 창을 연다."""
    try:
        from launcher_window import main as open_launcher
        open_launcher()
    except Exception as error:
        if os.name != "nt":
            raise
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, f"실행기 창을 열지 못했습니다.\n\n{error}", "Nexus 실행 오류", 0x10)


if __name__ == "__main__":
    main()
