"""시민의 등록 거주지와 이동 이력을 보존한다."""

import json

from util.db_utils import add_column


def record_residence(cursor,user,department,stamp,source):
    """확인된 등록 거주지와 적용 시각만 저장하고 개인 재산은 변경하지 않는다."""
    cursor.execute('UPDATE citizens SET registered_department=?,registered_department_source=? WHERE user_id=?',(department,source,user))
    cursor.execute('INSERT OR REPLACE INTO citizen_residence_history(user_id,effective_at,department,source) VALUES (?,?,?,?)',(user,stamp,department,source))


def migrate_residences(cursor):
    """최초 시민 등록 요청·기존 이동 기록·현재 DB 순서로 기존 거주지를 보존한다."""
    add_column(cursor,'citizens','registered_department','INTEGER REFERENCES departments(id)')
    add_column(cursor,'citizens','registered_department_source','TEXT')
    cursor.execute('''CREATE TABLE IF NOT EXISTS citizen_residence_history(user_id INTEGER NOT NULL REFERENCES citizens(user_id),
        effective_at INTEGER NOT NULL,department INTEGER NOT NULL REFERENCES departments(id),source TEXT NOT NULL,
        PRIMARY KEY(user_id,effective_at))''')
    for row in cursor.execute('SELECT * FROM citizens WHERE registered_department IS NULL').fetchall():
        region,source=None,None
        for request in cursor.execute("SELECT signature FROM economy_requests WHERE actor_id=? AND operation='open' ORDER BY created_at,request_key",(row['user_id'],)).fetchall():
            try:
                candidate=json.loads(request[0]).get('department')
            except (ValueError,TypeError,AttributeError):
                continue
            if type(candidate) is int and cursor.execute('SELECT 1 FROM departments WHERE id=?',(candidate,)).fetchone():
                region,source=candidate,'first_citizenship_request'
                break
        if region is None:
            trip=cursor.execute('SELECT departure FROM travel_history WHERE user_id=? ORDER BY started_at,id LIMIT 1',(row['user_id'],)).fetchone()
            region,source=(trip[0],'first_recorded_departure') if trip else (row['department'],'legacy_department')
        record_residence(cursor,row['user_id'],region,row['joined_at'],source)


def registered_region(cursor,user,stamp=None):
    """요청한 기준 시점의 등록 거주지를 읽는다."""
    if stamp is not None:
        row=cursor.execute('SELECT department FROM citizen_residence_history WHERE user_id=? AND effective_at<=? ORDER BY effective_at DESC LIMIT 1',(user,stamp)).fetchone()
        if row:
            return row[0]
    row=cursor.execute('SELECT registered_department FROM citizens WHERE user_id=?',(user,)).fetchone()
    if row is None or row[0] is None:
        raise ValueError('등록 거주지 기록이 없습니다. 시민 등록 상태를 확인하세요.')
    return row[0]
