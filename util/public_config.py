"""토큰을 받지 않는 공개 JSON 설정과 원자적 저장을 제공한다."""

import json
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"


def validate_public_config(values):
    """공개 설정에 토큰·비밀번호 성격의 키가 섞이지 않도록 검사한다."""
    if not isinstance(values, dict):
        raise ValueError("config.json 최상위 값은 JSON 객체여야 합니다.")
    for key, value in values.items():
        if any(word in key.upper() for word in ("TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")):
            raise ValueError("비밀 설정은 config.json에 저장하지 말고 환경변수 또는 .env에 두세요.")
        if isinstance(value, dict):
            validate_public_config(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    validate_public_config(item)
    return values


def load_public_config(path=CONFIG_PATH):
    """환경 파일을 열지 않고 공개 JSON만 읽어 ID 숫자를 문자열로 정규화한다."""
    values = validate_public_config(json.loads(Path(path).read_text(encoding="utf-8-sig")))
    return {key: str(value) if isinstance(value, (int, float)) else "" if value is None else value
            for key, value in values.items()}


def update_public_config(changes, path=CONFIG_PATH, remove_keys=()):
    """기존 공개 설정을 보존하여 같은 디렉터리의 임시 파일로 원자적 교체한다."""
    path = Path(path)
    values = load_public_config(path)
    values.update(changes)
    for key in remove_keys:
        values.pop(key, None)
    validate_public_config(values)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".public-config-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(values, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()
    return load_public_config(path)
