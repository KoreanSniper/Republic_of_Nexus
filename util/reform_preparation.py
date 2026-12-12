"""운영 코드를 실행하지 않고 개편 의존성·일관된 백업·복사본 전환을 준비한다."""

import ast
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
import zipfile

from util.reform_schema import migrate_reform_schema,MIGRATIONS


RETIRED = (
    'cogs.parties', 'util.parties', 'cogs.government_staffing', 'util.government_staffing',
    'cogs.election_advertising', 'util.election_advertising', 'cogs.election_law',
    'util.election_law', 'util.election_law_views', 'util.election_law_enforcement',
    'util.election_law_recovery', 'util.election_salary', 'util.treasury',
)
REWORK = (
    'main', 'cogs.official_commands', 'util.db_setup', 'cogs.citizens', 'cogs.archived_goods',
    'cogs.civic_services', 'util.civic_runtime', 'cogs.economy', 'util.economy',
    'util.config_discovery', 'cogs.nation', 'util.nation', 'util.national_history', 'util.citizen_residence',
    'cogs.election_candidates', 'util.election_candidates', 'util.election_schedule',
    'cogs.election_runtime', 'util.election_runtime', 'util.election_permissions',
    'cogs.election_voting', 'util.election_voting', 'util.election_vote_views',
    'cogs.election_results', 'util.election_results', 'util.election_rerun_views',
    'cogs.election_public_records', 'util.election_public_records',
    'cogs.election_debate', 'util.election_debate', 'orbit.debate',
    'ElectionTest', 'util.election_sandbox', 'cogs.election_test', 'util.history_sandbox',
)
ARCHIVE_TABLE = re.compile(
    r'^(parties|party_.*|officials|government_.*|elections|candidates|candidate_.*|'
    r'election_.*|votes|bill_.*|bills|laws|law_threads|protest.*|treasury.*)$')


def source_files(root):
    """정해진 소스 디렉터리만 탐색하고 비밀 파일과 운영 자료는 열지 않는다."""
    root = Path(root)
    paths = list(root.glob('*.py'))
    for directory in ('cogs', 'util', 'orbit'):
        paths.extend((root / directory).rglob('*.py'))
    return sorted(path for path in paths if not any(
        word in path.stem.lower() for word in ('secret', 'credential', 'password', 'env')))


def inventory(root):
    """정적 AST로 모듈 의존성·명령·작업자·뷰·스키마 선언 위치를 수집한다."""
    root = Path(root)
    modules = {}
    for path in source_files(root):
        relative = path.relative_to(root)
        name = '.'.join(relative.with_suffix('').parts)
        tree = ast.parse(path.read_text(encoding='utf-8-sig'), filename=str(relative))
        imports, loaded, commands, workers, views, schemas = set(), set(), [], [], [], []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module)
            elif isinstance(node, ast.ClassDef):
                bases = [ast.unparse(base) for base in node.bases]
                if any('View' in base or 'Modal' in base for base in bases):
                    views.append({'name': node.name, 'line': node.lineno})
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decorators = [ast.unparse(item) for item in node.decorator_list]
                if any('.command(' in item or '.context_menu(' in item for item in decorators):
                    commands.append({'function': node.name, 'line': node.lineno, 'decorators': decorators})
                if any('tasks.loop(' in item or '.listener(' in item for item in decorators):
                    workers.append({'function': node.name, 'line': node.lineno, 'decorators': decorators})
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == 'load_extension' and node.args and isinstance(node.args[0], ast.Constant):
                    loaded.add(node.args[0].value)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                schemas.extend(re.findall(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_]\w*)', node.value, re.I))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'create_table':
                if len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                    schemas.append(node.args[1].value)
        modules[name] = dict(path=relative.as_posix(), imports=sorted(imports),
            loaded=sorted(loaded), commands=commands, workers=workers, views=views,
            schema_declarations=sorted(set(schemas)),
            action='제거' if name in RETIRED else '개편' if name in REWORK else '보존')
    for name, module in modules.items():
        module['referenced_by'] = sorted(other for other, detail in modules.items()
            if name in detail['imports'] or name in detail['loaded'])
    from util.public_config import load_public_config
    public = load_public_config(root/'config.json')
    keys = [key for key in public if any(word in key for word in (
        'ELECTION', 'GOVERNMENT', 'PARTY', 'PARLIAMENT', 'GOVERNOR', 'LEGISLATOR',
        'CIVIL_SERVANT', 'TREASURY', 'ROYAL', 'COURT', 'PROTEST', 'LAW'))]
    return dict(modules=modules, political_public_settings={key: public[key] for key in keys})


def quote_identifier(value):
    """SQLite가 반환한 식별자를 큰따옴표로 안전하게 감싼다."""
    return '"' + value.replace('"', '""') + '"'


def fingerprint(db):
    """개인 정보 원문을 출력하지 않고 모든 테이블의 열·건수·행 지문을 비교한다."""
    tables = {}
    for name, sql in db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall():
        quoted = quote_identifier(name)
        digest = hashlib.sha256()
        columns = [row[1] for row in db.execute(f'PRAGMA table_info({quoted})')]
        # 모든 열 기준 정렬은 WITHOUT ROWID 테이블과 삽입 순서 차이도 지원한다.
        order = ','.join(str(index + 1) for index in range(len(columns)))
        count = 0
        for row in db.execute(f'SELECT * FROM {quoted} ORDER BY {order}'):
            serialized = json.dumps(tuple(row), ensure_ascii=False, default=bytes.hex, separators=(',', ':')).encode('utf-8')
            digest.update(len(serialized).to_bytes(8, 'big'))
            digest.update(serialized)
            count += 1
        tables[name] = dict(columns=columns, rows=count, sha256=digest.hexdigest(), schema=sql)
    return tables


def integrity(db):
    """백업 파일의 전체 무결성 검사에 실패하면 후속 전환을 중단한다."""
    result = [row[0] for row in db.execute('PRAGMA integrity_check')]
    if result != ['ok']:
        raise ValueError('SQLite 무결성 검사 실패: 원본을 변경하지 않고 준비를 중단합니다.')
    return 'ok'


def backup_database(source, target):
    """WAL의 확정 거래를 포함한 읽기 전용 원본 스냅샷을 Backup API로 생성한다."""
    source, target = Path(source).resolve(), Path(target).resolve()
    if not source.is_file() or target.exists() or source == target:
        raise ValueError('존재하는 원본과 새 백업 경로가 필요합니다. 덮어쓰지 않습니다.')
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=15)) as origin:
        journal = origin.execute('PRAGMA journal_mode').fetchone()[0]
        with closing(sqlite3.connect(target)) as backup:
            deadline = time.monotonic() + 60
            def progress(status, remaining, total):
                """원본의 장시간 잠금 때문에 백업 작업이 무한 대기하지 않게 한다."""
                if time.monotonic() > deadline:
                    raise TimeoutError('백업 잠금 대기 제한을 초과했습니다. 원본은 변경하지 않았습니다.')
            origin.backup(backup, pages=256, progress=progress)
            integrity(backup)
    return journal


def rehearse_baseline(db, stamp):
    """복사본에서만 전환 기준 원장을 추가하며 정책 정산이나 기능 전환은 실행하지 않는다."""
    reserved = {'nexus_reform_migrations', 'nexus_reform_baseline'}
    found = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if reserved & found:
        raise ValueError('개편 원장 이름이 이미 존재합니다. 기존 자료 충돌을 검토하세요.')
    before = fingerprint(db)
    db.execute('BEGIN IMMEDIATE')
    try:
        db.execute('''CREATE TABLE nexus_reform_migrations(
            version INTEGER PRIMARY KEY CHECK(version>0),name TEXT NOT NULL,
            applied_at INTEGER NOT NULL,mode TEXT NOT NULL CHECK(mode='rehearsal'))''')
        db.execute('''CREATE TABLE nexus_reform_baseline(
            table_name TEXT PRIMARY KEY,row_count INTEGER NOT NULL CHECK(row_count>=0),
            digest TEXT NOT NULL CHECK(length(digest)=64),captured_at INTEGER NOT NULL)''')
        db.executemany('INSERT INTO nexus_reform_baseline VALUES (?,?,?,?)',
            [(name, row['rows'], row['sha256'], stamp) for name, row in before.items()])
        db.execute("INSERT INTO nexus_reform_migrations VALUES (1,'전환 전 데이터 보존 기준',?,'rehearsal')", (stamp,))
        after = fingerprint(db)
        if any(after.get(name) != value for name, value in before.items()):
            raise ValueError('기존 테이블 지문이 달라져 복사본 변경을 취소합니다.')
        integrity(db)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return before


def transition_holds(db):
    """기존 정치 원장의 미정산 가능성을 집계하고 정책 결정 없이 그대로 보존한다."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    holds = []
    queries = (
        ('parties', 'balance', 'SELECT count(*) FROM parties WHERE balance<>0', '잔액을 가진 정당'),
        ('candidate_fee_payments', 'refunded_at', 'SELECT count(*) FROM candidate_fee_payments WHERE refunded_at IS NULL AND amount>0', '미정산 후보 등록금 납부'),
        ('officials', 'is_active', 'SELECT count(*) FROM officials WHERE is_active=1', '재직 중인 구 체계 공직'),
        ('election_voice_ads', 'status', "SELECT count(*) FROM election_voice_ads WHERE status='active'", '진행 중인 유료 광고'),
    )
    for table, column, query, label in queries:
        if table in tables and column in {row[1] for row in db.execute(f'PRAGMA table_info({quote_identifier(table)})')}:
            count = db.execute(query).fetchone()[0]
            if count:
                holds.append(dict(kind=table, label=label, count=count))
    if 'elections' in tables:
        columns = {row[1] for row in db.execute('PRAGMA table_info(elections)')}
        if 'status' in columns:
            statuses = [dict(status=row[0], count=row[1]) for row in db.execute('SELECT status,count(*) FROM elections GROUP BY status')]
            holds.append(dict(kind='elections', label='구 선거 상태별 정산·이전 검토', states=statuses))
    return holds


def backup_code(root, target):
    """비밀 파일·운영 DB·기존 ZIP을 제외한 실행 코드와 공개 설정을 별도 보관한다."""
    root = Path(root)
    paths = source_files(root)
    paths += [path for path in root.glob('*.md')]
    paths += [root / 'config.json', root / 'requirements.txt', root / 'requirements-orbit.txt']
    for folder in ('config', 'docs'):
        paths += [path for path in (root / folder).rglob('*') if path.suffix.lower() in ('.json', '.md')]
    with zipfile.ZipFile(target, 'x', compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(set(paths)):
            if path.is_file() and not any(word in path.name.lower() for word in ('secret', 'credential', '.env', 'password')):
                archive.write(path, path.relative_to(root).as_posix())
    with zipfile.ZipFile(target) as archive:
        if archive.testzip() is not None:
            raise ValueError('실행 코드 백업 ZIP 검사에 실패했습니다.')


def prepare(root, source, destination):
    """고유 출력 폴더에 정적 조사·백업·복사본 기준 전환 결과를 남긴다."""
    root, destination = Path(root).resolve(), Path(destination).resolve()
    destination.mkdir(parents=True, exist_ok=False)
    analysis = inventory(root)
    (destination / 'dependencies.json').write_text(json.dumps(analysis, ensure_ascii=False, indent=2), encoding='utf-8')
    backup_code(root, destination / 'code-public-settings.zip')
    journal = backup_database(source, destination / 'original.sqlite3')
    backup_database(destination / 'original.sqlite3', destination / 'rehearsal.sqlite3')
    stamp = int(datetime.now(timezone.utc).timestamp())
    with closing(sqlite3.connect(destination / 'rehearsal.sqlite3')) as db:
        original_fk = list(db.execute('PRAGMA foreign_key_check'))
        before = rehearse_baseline(db, stamp)
        migrate_reform_schema(db, stamp)
        # 실제 전환 스키마도 다시 실행하여 중복 적용 없이 유지되는지 확인한다.
        migrate_reform_schema(db, stamp)
        after = fingerprint(db)
        if any(after.get(name) != detail for name, detail in before.items()):
            raise ValueError('전환 스키마 적용 중 기존 자료가 변경되었습니다.')
        integrity(db)
        if original_fk != list(db.execute('PRAGMA foreign_key_check')):
            raise ValueError('복사본 외래 키 상태가 변경되었습니다.')
        holds = transition_holds(db)
    report = dict(created_at=stamp, source_journal_mode=journal, integrity='ok',
        rehearsal='현재 신규 스키마 복사본 적용·재적용; 운영 전환·정산·게임 실행 미실행',
        schema_versions=[version for version,name,statements in MIGRATIONS], new_tables=sorted(set(after) - set(before)),
        preserved_tables=len(before), tables=before, existing_foreign_key_issues=len(original_fk),
        legacy_tables=[name for name in before if ARCHIVE_TABLE.fullmatch(name)],
        holds=holds, production_changed=False, approval_required=True)
    (destination / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report
