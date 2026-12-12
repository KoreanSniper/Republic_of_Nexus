"""토큰을 읽거나 봇을 실행하지 않는 콘솔 백업·선택 복원 관리 도구다."""

import argparse
from pathlib import Path
import sqlite3
import sys

from util.system_backup import make_backup,list_backups,restore_backup
from util.system_runtime import ROOT,read_state,set_maintenance


def main(argv=None):
    """선택한 백업을 명시적으로 확인한 경우만 종료된 봇의 DB에 복원한다."""
    parser=argparse.ArgumentParser(description='Nexus·ORBIT 운영 데이터 관리 (토큰 불필요)')
    parser.add_argument('action',choices=['backups','backup','restore','restore-pending','maintenance-on','maintenance-off'])
    parser.add_argument('backup_id',nargs='?')
    parser.add_argument('--confirm',action='store_true',help='복원으로 데이터가 선택 시점으로 돌아감을 확인합니다.')
    parser.add_argument('--reason',default='콘솔 관리자 점검')
    args=parser.parse_args(argv)
    if args.action=='backups':
        for row in list_backups():print(f'{row["id"]} · {row["reason"]} · {", ".join(row["databases"])}')
    elif args.action=='backup':print('백업 완료:',make_backup(reason='콘솔 수동 백업'))
    elif args.action in ('restore','restore-pending'):
        ident=args.backup_id if args.action=='restore' else read_state().get('pending_restore')
        if not ident or not args.confirm:parser.error('백업 ID와 --confirm이 필요합니다. 먼저 두 봇을 종료하세요.')
        safety=restore_backup(ident)
        print(f'복원 완료: {ident}\n복원 직전 안전 백업: {safety}\n두 봇을 시작한 뒤 /시스템상태에서 점검을 해제하세요.')
    else:
        set_maintenance(args.action=='maintenance-on',args.reason,'console')
        print('유지보수 모드 변경 완료')


if __name__=='__main__':
    try:main()
    except (ValueError,RuntimeError,OSError,sqlite3.Error) as error:
        print('작업을 완료하지 못했습니다:',error,file=sys.stderr)
        raise SystemExit(1)
