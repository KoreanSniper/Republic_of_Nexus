import sqlite3
import re
from pathlib import Path
def _identifier(name: str):
    """
    테이블명 또는 열 이름이 안전한 SQL 식별자인지 확인한다.
    잘못된 이름이 입력되면 ValueError를 발생시킨다.
    """
    if not isinstance(name, str) or not re.fullmatch(
        r"[a-zA-Z_][a-zA-Z0-9_]*", name
    ):
        raise ValueError(f"잘못된 SQL 이름: {name}")

    return f'"{name}"'


def _where(conditions: dict | None):
    """
    딕셔너리를 SQL WHERE 조건으로 변환한다.
    여러 조건은 AND로 연결한다.
    None 값은 IS NULL 조건으로 처리한다.
    """
    if not conditions:
        return "", ()

    parts = []
    values = []

    for key, value in conditions.items():
        if value is None:
            parts.append(f"{_identifier(key)} IS NULL")
        else:
            parts.append(f"{_identifier(key)} = ?")
            values.append(value)

    return " WHERE " + " AND ".join(parts), tuple(values)


def connect(db_path: str = "data/nexus.db"):
    """
    데이터베이스에 연결한다.
    파일이나 상위 폴더가 존재하지 않으면 자동으로 생성한다.
    연결 객체와 커서 객체를 반환한다.
    """
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row

    cursor = conn.cursor()
    cursor.execute("PRAGMA foreign_keys = ON")
    cursor.execute("PRAGMA journal_mode = WAL")

    return conn, cursor


def create_table(cursor, table_name: str, columns: dict):
    """
    테이블을 생성한다.
    이미 존재하는 테이블은 변경하지 않는다.

    columns는 열 이름과 SQL 자료형을 딕셔너리로 받는다.

    예시:
    {"id": "INTEGER PRIMARY KEY", "name": "TEXT"}
    """
    if not columns:
        raise ValueError("열을 하나 이상 지정해야 합니다.")

    column_sql = ", ".join(
        f"{_identifier(name)} {data_type}"
        for name, data_type in columns.items()
    )

    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {_identifier(table_name)} (
            {column_sql}
        )
    """)


def drop_table(cursor, table_name: str):
    """
    지정한 테이블과 해당 테이블의 모든 데이터를 삭제한다.
    테이블이 존재하지 않으면 아무 작업도 하지 않는다.
    """
    cursor.execute(
        f"DROP TABLE IF EXISTS {_identifier(table_name)}"
    )


def table_exists(cursor, table_name: str):
    """
    지정한 테이블이 존재하는지 확인한다.
    존재하면 True, 존재하지 않으면 False를 반환한다.
    """
    cursor.execute("""
        SELECT name FROM sqlite_master
        WHERE type = 'table' AND name = ?
    """, (table_name,))

    return cursor.fetchone() is not None


def get_tables(cursor):
    """
    데이터베이스에 존재하는 모든 사용자 테이블의
    이름을 리스트로 반환한다.
    """
    cursor.execute("""
        SELECT name FROM sqlite_master
        WHERE type = 'table'
        AND name NOT LIKE 'sqlite_%'
        ORDER BY name
    """)

    return [row[0] for row in cursor.fetchall()]


def get_columns(cursor, table_name: str):
    """
    지정한 테이블의 열 정보를 조회한다.
    열 이름, 자료형, 기본값, 기본 키 여부 등을 반환한다.
    """
    cursor.execute(
        f"PRAGMA table_info({_identifier(table_name)})"
    )

    return [dict(row) for row in cursor.fetchall()]


def add_column(
    cursor,
    table_name: str,
    column_name: str,
    data_type: str
):
    """
    기존 테이블에 새로운 열을 추가한다.
    이미 해당 열이 존재하면 아무 작업도 하지 않는다.
    """
    columns = get_columns(cursor, table_name)

    if any(c["name"] == column_name for c in columns):
        return

    cursor.execute(f"""
        ALTER TABLE {_identifier(table_name)}
        ADD COLUMN {_identifier(column_name)} {data_type}
    """)


def insert_data(cursor, table_name: str, data: dict):
    """
    테이블에 새로운 데이터 한 행을 추가한다.
    data는 열 이름과 저장할 값으로 이루어진 딕셔너리이다.
    추가된 행의 rowid를 반환한다.
    """
    if not data:
        raise ValueError("추가할 데이터가 없습니다.")

    columns = ", ".join(
        _identifier(key) for key in data
    )
    placeholders = ", ".join("?" for _ in data)
    values = tuple(data.values())

    cursor.execute(f"""
        INSERT INTO {_identifier(table_name)}
        ({columns})
        VALUES ({placeholders})
    """, values)

    return cursor.lastrowid


def select_data(
    cursor,
    table_name: str,
    columns: list[str] | None = None,
    conditions: dict | None = None
):
    """
    테이블에서 조건에 맞는 모든 데이터를 조회한다.
    columns를 지정하지 않으면 모든 열을 조회한다.
    conditions를 지정하지 않으면 모든 행을 조회한다.
    결과는 딕셔너리 리스트로 반환한다.
    """
    column_sql = (
        ", ".join(_identifier(c) for c in columns)
        if columns else "*"
    )

    where_sql, values = _where(conditions)

    cursor.execute(f"""
        SELECT {column_sql}
        FROM {_identifier(table_name)}
        {where_sql}
    """, values)

    return [dict(row) for row in cursor.fetchall()]


def select_one(
    cursor,
    table_name: str,
    conditions: dict,
    columns: list[str] | None = None
):
    """
    조건에 맞는 데이터 한 행을 조회한다.
    결과가 존재하면 딕셔너리를 반환하고,
    존재하지 않으면 None을 반환한다.
    """
    column_sql = (
        ", ".join(_identifier(c) for c in columns)
        if columns else "*"
    )

    where_sql, values = _where(conditions)

    cursor.execute(f"""
        SELECT {column_sql}
        FROM {_identifier(table_name)}
        {where_sql}
        LIMIT 1
    """, values)

    row = cursor.fetchone()

    return dict(row) if row is not None else None


def update_data(
    cursor,
    table_name: str,
    data: dict,
    conditions: dict
):
    """
    조건에 맞는 데이터의 값을 수정한다.
    data는 변경할 열과 값이다.
    conditions는 변경할 행을 선택하는 조건이다.
    변경된 행의 개수를 반환한다.
    """
    if not conditions:
        raise ValueError("수정 조건을 지정해야 합니다.")

    if not data:
        raise ValueError("수정할 데이터가 없습니다.")

    set_sql = ", ".join(
        f"{_identifier(key)} = ?" for key in data
    )

    where_sql, where_values = _where(conditions)
    values = tuple(data.values()) + where_values

    cursor.execute(f"""
        UPDATE {_identifier(table_name)}
        SET {set_sql}
        {where_sql}
    """, values)

    return cursor.rowcount


def delete_data(
    cursor,
    table_name: str,
    conditions: dict
):
    """
    조건에 맞는 데이터를 삭제한다.
    실수로 전체 데이터가 삭제되지 않도록 조건을 필수로 받는다.
    삭제된 행의 개수를 반환한다.
    """
    if not conditions:
        raise ValueError("삭제 조건을 지정해야 합니다.")

    where_sql, values = _where(conditions)

    cursor.execute(f"""
        DELETE FROM {_identifier(table_name)}
        {where_sql}
    """, values)

    return cursor.rowcount


def count_data(
    cursor,
    table_name: str,
    conditions: dict | None = None
):
    """
    조건에 맞는 데이터의 개수를 반환한다.
    조건이 없으면 테이블의 전체 행 개수를 반환한다.
    """
    where_sql, values = _where(conditions)

    cursor.execute(f"""
        SELECT COUNT(*)
        FROM {_identifier(table_name)}
        {where_sql}
    """, values)

    return cursor.fetchone()[0]


def exists_data(
    cursor,
    table_name: str,
    conditions: dict
):
    """
    조건에 맞는 데이터가 존재하는지 확인한다.
    존재하면 True, 존재하지 않으면 False를 반환한다.
    """
    where_sql, values = _where(conditions)

    cursor.execute(f"""
        SELECT 1
        FROM {_identifier(table_name)}
        {where_sql}
        LIMIT 1
    """, values)

    return cursor.fetchone() is not None


def increase_data(
    cursor,
    table_name: str,
    column_name: str,
    amount: int | float,
    conditions: dict
):
    """
    조건에 맞는 숫자 열의 값을 지정한 양만큼 증가시킨다.
    amount가 음수이면 값을 감소시킨다.
    변경된 행의 개수를 반환한다.
    """
    if not conditions:
        raise ValueError("변경 조건을 지정해야 합니다.")

    where_sql, where_values = _where(conditions)
    column = _identifier(column_name)

    cursor.execute(f"""
        UPDATE {_identifier(table_name)}
        SET {column} = {column} + ?
        {where_sql}
    """, (amount,) + where_values)

    return cursor.rowcount


def commit(conn):
    """
    데이터베이스의 변경 사항을 저장한다.
    """
    conn.commit()


def rollback(conn):
    """
    마지막 저장 이후 발생한 변경 사항을 취소한다.
    """
    conn.rollback()


def close(conn):
    """
    데이터베이스 연결을 종료한다.
    저장하지 않은 변경 사항은 저장되지 않는다.
    """
    conn.close()