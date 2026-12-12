"""개편 1·2단계 조사와 DB 복사본 예행연습만 실행하는 독립 준비 도구."""

import argparse
from datetime import datetime, timezone
from pathlib import Path

from util.reform_preparation import prepare


def main():
    """봇·비밀 설정을 로드하지 않고 원본 읽기 전용 준비 작업을 실행한다."""
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description='운영 DB 변경 없이 개편 조사·백업·복사본 기준 전환을 준비합니다.')
    parser.add_argument('--source', type=Path, default=root / 'data/nexus.db', help='읽기 전용 원본 DB')
    parser.add_argument('--output', type=Path, default=None, help='새로 만들 결과 폴더; 기존 폴더 덮어쓰기 금지')
    args = parser.parse_args()
    output = args.output or root / 'backup/reform' / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    report = prepare(root, args.source, output)
    print(f'개편 준비 완료: {output}')
    print(f'SQLite 무결성 정상 · 기존 {report["preserved_tables"]}개 테이블 전부 보존')
    print(f'기존 외래 키 문제 {report["existing_foreign_key_issues"]}건 · 정산 검토 분류 {len(report["holds"])}개')
    print('운영 DB·Discord·실행 설정은 변경하지 않았습니다. 실제 전환은 별도 승인 후 진행합니다.')


if __name__ == '__main__':
    main()
