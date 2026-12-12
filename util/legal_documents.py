"""승인된 헌법·법률·요약 규칙을 버전별로 보존하고 기존 규칙 DB에 연결한다."""

import hashlib
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def split_text(text, limit=3400):
    """문단 경계를 우선하여 UTF-16 제한보다 짧은 표시 페이지를 만든다."""
    pages, chunk, units = [], '', 0
    for line in text.splitlines(keepends=True):
        length = len(line.encode('utf-16-le')) // 2
        if chunk and units + length > limit:
            pages.append(chunk.rstrip())
            chunk, units = '', 0
        for char in line:
            size = 2 if ord(char) > 0xffff else 1
            if units + size > limit:
                pages.append(chunk.rstrip())
                chunk, units = '', 0
            chunk += char
            units += size
    if chunk.strip():
        pages.append(chunk.rstrip())
    return pages or ['내용이 없습니다.']


def migrate_legal_documents(db, path=None, now=None):
    """이전 규칙 원문을 보관하고 승인된 새 버전만 한 번 원자적으로 반영한다."""
    payload = json.loads(Path(path or ROOT / 'config/legal_documents.json').read_text(encoding='utf-8'))
    docs = payload['documents']
    expected = {'constitution', 'criminal', 'channels', 'procedure', 'economy', 'elections', 'citizenship', 'supplement', 'user_rules'}
    if {doc['key'] for doc in docs} != expected or len(docs) != len(expected):
        raise ValueError('헌법·법률 문서의 필수 목록을 확인하세요.')
    if any(not doc['content'].strip() or not doc['title'].strip() for doc in docs):
        raise ValueError('법률 문서 제목과 본문은 비울 수 없습니다.')
    checksum = hashlib.sha256(json.dumps(docs, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    now = int(time.time()) if now is None else now
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('''CREATE TABLE IF NOT EXISTS legal_versions (
            version TEXT PRIMARY KEY,checksum TEXT NOT NULL,installed_at INTEGER NOT NULL,documents TEXT NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS legal_rule_archive (
            version TEXT PRIMARY KEY,saved_at INTEGER NOT NULL,rules TEXT NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS legal_documents (
            key TEXT PRIMARY KEY,title TEXT NOT NULL,content TEXT NOT NULL,version TEXT NOT NULL,updated_at INTEGER NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS legal_publications (
            key TEXT PRIMARY KEY,channel_id INTEGER,message_id INTEGER,thread_id INTEGER)''')
        previous = db.execute('SELECT checksum FROM legal_versions WHERE version=?', (payload['version'],)).fetchone()
        if previous:
            if previous[0] != checksum:
                raise ValueError('설치된 법률 버전을 덮어쓸 수 없습니다. 문안을 변경했다면 새 버전을 지정하세요.')
            return False
        old = db.execute('SELECT id,page,title,content,updated_at FROM rules ORDER BY page').fetchall()
        db.execute('INSERT INTO legal_rule_archive VALUES (?,?,?)',
                   (payload['version'], now, json.dumps([list(row) for row in old], ensure_ascii=False)))
        db.execute('INSERT INTO legal_versions VALUES (?,?,?,?)',
                   (payload['version'], checksum, now, json.dumps(docs, ensure_ascii=False)))
        for doc in docs:
            db.execute('''INSERT INTO legal_documents VALUES (?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
                title=excluded.title,content=excluded.content,version=excluded.version,updated_at=excluded.updated_at''',
                       (doc['key'], doc['title'], doc['content'], payload['version'], now))
        constitution = next(doc for doc in docs if doc['key'] == 'constitution')
        supplement = next(doc for doc in docs if doc['key'] == 'supplement')
        pages = split_text(constitution['content'] + '\n\n# 부칙\n' + supplement['content'])
        db.execute('DELETE FROM rules')
        for page, content in enumerate(pages, 1):
            db.execute('INSERT INTO rules(page,title,content,updated_at) VALUES (?,?,?,?)',
                       (page, '📖 Nexus 헌법', content, now))
        return True
