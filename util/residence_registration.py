"""시민권 이전의 최초 거주지 선택과 기존 시민 거주지 보존을 담당한다."""

from util.moderation import transaction, audit_change


def migrate_registration(db):
    """계좌를 만들지 않는 최초 등록 원장을 추가하고 기존 시민의 선택은 보존한다."""
    with transaction(db) as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS residence_registrations(
            user_id INTEGER PRIMARY KEY,department INTEGER NOT NULL REFERENCES departments(id),
            registered_at INTEGER NOT NULL,source TEXT NOT NULL)''')
        cursor.execute('''INSERT OR IGNORE INTO residence_registrations
            SELECT user_id,COALESCE(registered_department,department),joined_at,'existing_citizen' FROM citizens''')


def initial_region(cursor, user):
    """기존 시민은 현재 보존된 거주지를, 신규 신청자는 선등록한 거주지만 사용한다."""
    citizen = cursor.execute('SELECT department FROM citizens WHERE user_id=?', (user,)).fetchone()
    if citizen:
        return citizen[0]
    row = cursor.execute('SELECT department FROM residence_registrations WHERE user_id=?', (user,)).fetchone()
    if row is None:
        raise ValueError('시민권 신청 전에 거주지등록 채널에서 최초 거주지를 등록하세요.')
    return row[0]


def register_once(db, user, department, stamp):
    """시민 계좌나 Nex를 생성하지 않고 최초 무료 거주지를 한 번만 확정한다."""
    with transaction(db) as cursor:
        if cursor.execute('SELECT 1 FROM citizens WHERE user_id=?', (user,)).fetchone() or cursor.execute('SELECT 1 FROM residence_registrations WHERE user_id=?', (user,)).fetchone():
            raise ValueError('이미 거주지가 등록되어 있습니다. 변경은 기존 이동 시스템을 이용하세요.')
        if cursor.execute('SELECT 1 FROM departments WHERE id=?', (department,)).fetchone() is None:
            raise ValueError('존재하지 않는 행정구역입니다.')
        cursor.execute("INSERT INTO residence_registrations VALUES (?,?,?,'first_registration')", (user, department, stamp))
        audit_change(cursor, user, '최초 무료 거주지 등록', f'지역 {department}')
