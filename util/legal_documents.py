"""승인된 헌법·법률·요약 규칙을 버전별로 보존하고 기존 규칙 DB에 연결한다."""

import hashlib
import json
import re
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


def refresh_constitution_pages(db, now=None):
    """헌법·세부 법률·부칙을 원문 변경 없이 하나의 페이지 목록으로 구성한다."""
    constitution=db.execute("SELECT content FROM legal_documents WHERE key='constitution'").fetchone()
    supplement=db.execute("SELECT content FROM legal_documents WHERE key='supplement'").fetchone()
    if not constitution or not supplement:
        raise ValueError('헌법과 부칙 원문이 필요합니다.')
    text=constitution[0]
    headings=list(re.finditer(r'^## (전문|제\d+장[^\n]*)\s*$',text,re.MULTILINE))
    if not headings:
        raise ValueError('헌법의 전문·장 제목을 찾을 수 없습니다.')
    sections=[]
    for index,heading in enumerate(headings):
        end=headings[index+1].start() if index+1<len(headings) else len(text)
        sections.append(('📖 Nexus 헌법 · '+heading.group(1).strip(),text[heading.end():end].strip()))
    for key in ('criminal','channels','procedure','economy','elections','citizenship'):
        law=db.execute('SELECT title,content FROM legal_documents WHERE key=?',(key,)).fetchone()
        if law is None:
            raise ValueError('필수 세부 법률이 없습니다: '+key)
        title='📖 '+re.sub(r'^제\d+편\s+','',law[0])
        chapters=list(re.finditer(r'^## (제\d+장[^\n]*)\s*$',law[1],re.MULTILINE))
        if not chapters:
            sections.append((title,law[1]))
        else:
            for index,heading in enumerate(chapters):
                end=chapters[index+1].start() if index+1<len(chapters) else len(law[1])
                sections.append((title+' · '+heading.group(1).strip(),law[1][heading.end():end].strip()))
    sections.append(('📖 Nexus 헌법 · 부칙',supplement[0]))
    pages=[]
    for title,body in sections:
        chunks=split_text(body)
        for index,chunk in enumerate(chunks):
            suffix=f' ({index+1}/{len(chunks)})' if len(chunks)>1 else ''
            pages.append((title+suffix,chunk))
    current=db.execute('SELECT title,content FROM rules ORDER BY page').fetchall()
    if [tuple(row) for row in current]==pages:
        return False
    stamp=int(time.time()) if now is None else now
    db.execute('DELETE FROM rules')
    for page,(title,content) in enumerate(pages,1):
        db.execute('INSERT INTO rules(page,title,content,updated_at) VALUES (?,?,?,?)',(page,title,content,stamp))
    return True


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
            refresh_constitution_pages(db,now)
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
        refresh_constitution_pages(db,now)
        return True
