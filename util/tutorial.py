"""실제 시민 활동과 연결되는 튜토리얼 진행·전용 교통비·최초 보상을 관리한다."""

import json
import hashlib
import sqlite3
import time
import uuid
from pathlib import Path

from util.config_values import nex_value
from util.economy import active_account, midnight, move_money
from util.moderation import transaction

BLOCKED = '튜토리얼을 완수하고 와주세요'
TITLES = ('헌법과 규칙', '오늘의 출석', '첫 소득 벌기', '국영 지역상점', '퀘스트 수락',
          '비행기로 목적지 이동', '퀘스트 완료', '비행기로 돌아오기', '광장에서 인사',
          '다른 기능 알아보기', '튜토리얼 완료 보상')


def migrate_tutorial(db):
    """기존 재산·활동 기록을 보존하고 사용자별 진행과 일회 지급 원장을 추가한다."""
    with transaction(db) as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS tutorial_progress(
            user_id INTEGER PRIMARY KEY,session_id TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1,
            stage INTEGER NOT NULL DEFAULT 0 CHECK(stage BETWEEN 0 AND 10),page INTEGER NOT NULL DEFAULT 0,
            origin INTEGER NOT NULL,destination INTEGER,quest_run TEXT,started_at INTEGER NOT NULL,
            completed_count INTEGER NOT NULL DEFAULT 0,rewarded_at INTEGER,
            rules_seen INTEGER NOT NULL DEFAULT 0,shop_seen INTEGER NOT NULL DEFAULT 0,
            greeted INTEGER NOT NULL DEFAULT 0,extras_seen INTEGER NOT NULL DEFAULT 0,
            channel_id INTEGER,message_id INTEGER)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS tutorial_flights(
            session_id TEXT NOT NULL,leg INTEGER NOT NULL CHECK(leg IN (5,7)),
            user_id INTEGER NOT NULL,request_key TEXT NOT NULL UNIQUE,price INTEGER NOT NULL,
            history_id INTEGER,PRIMARY KEY(session_id,leg))''')


def progress(cursor, user):
    """튜토리얼이 도입되기 전 DB도 변경하지 않고 현재 진행을 조회한다."""
    if not cursor.execute("SELECT 1 FROM sqlite_master WHERE name='tutorial_progress'").fetchone():
        return None
    row = cursor.execute('SELECT * FROM tutorial_progress WHERE user_id=?', (user,)).fetchone()
    return dict(row) if row else None


def pinned_quest(cursor, user, run):
    """진행 중 튜토리얼이 선택한 퀘스트만 기한 만료로 막히지 않게 식별한다."""
    row = progress(cursor, user)
    return bool(row and row['active'] and row['quest_run'] == run)


def require_quest_action(cursor, user, run=None, accepting=False):
    """현재 단계의 수락·선택한 의뢰 완료 외의 퀘스트 변경을 차단한다."""
    row = progress(cursor, user)
    if not row or not row['active']:
        return
    valid = row['stage'] == 4 if accepting else row['stage'] == 6 and row['quest_run'] == run
    if not valid:
        raise ValueError(BLOCKED)


def sponsor_flight(cursor, user, quote, request, stamp):
    """허용된 왕복 비행기만 같은 결제 트랜잭션에서 지원하여 다른 지출을 막는다."""
    row = progress(cursor, user)
    if not row or not row['active']:
        return
    leg = row['stage']
    departure, destination = ((row['origin'], row['destination']) if leg == 5 else
                              (row['destination'], row['origin']))
    if (leg not in (5, 7) or quote['name'] != '비행기' or
            (quote['departure'], quote['destination']) != (departure, destination)):
        raise ValueError(BLOCKED)
    old = cursor.execute('SELECT * FROM tutorial_flights WHERE session_id=? AND leg=?',
                         (row['session_id'], leg)).fetchone()
    if old:
        raise ValueError('이미 출발한 튜토리얼 이동입니다. 도착 후 다음으로 진행해주세요.')
    cursor.execute('INSERT INTO tutorial_flights(session_id,leg,user_id,request_key,price) VALUES (?,?,?,?,?)',
                   (row['session_id'], leg, user, request, quote['price']))
    move_money(cursor, 'mint', f'user:{user}', quote['price'], 'tutorial_transport',
               f"tutorial:{row['session_id']}:flight:{leg}", stamp, '튜토리얼 전용 교통비 지원')


class TutorialService:
    """화면 이동과 실제 활동 확인을 분리하여 버튼 연타와 재시작을 처리한다."""

    def __init__(self, db):
        """호출자가 제공한 공통 DB만 사용한다."""
        self.db = db

    def get(self, user):
        """현재 사용자의 최신 진행을 조회한다."""
        return progress(self.db.cursor(), user)

    def start(self, user, stamp=None):
        """미완료는 이어가고 완료 이력이 있는 시민만 새 회차를 시작한다."""
        stamp = int(time.time()) if stamp is None else stamp
        with transaction(self.db) as cursor:
            account = active_account(cursor, user)
            old = progress(cursor, user)
            if old and old['active']:
                return old
            if cursor.execute('SELECT 1 FROM travel WHERE user_id=?', (user,)).fetchone():
                raise ValueError('이동을 마친 뒤 튜토리얼을 시작해주세요.')
            from util.civic_runtime import has_active_prison_sentence
            if has_active_prison_sentence(self.db, user, stamp):
                raise ValueError('석방된 뒤 튜토리얼을 시작해주세요.')
            cursor.execute('''INSERT INTO tutorial_progress(user_id,session_id,origin,started_at)
                VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET session_id=excluded.session_id,
                origin=excluded.origin,started_at=excluded.started_at,active=1,stage=0,page=0,
                destination=NULL,quest_run=NULL,rules_seen=0,shop_seen=0,greeted=0,extras_seen=0''',
                           (user, uuid.uuid4().hex, account['department'], stamp))
        return self.get(user)

    def mark(self, user, field):
        """실제 조회나 인사 콜백에서만 허용된 확인 항목을 저장한다."""
        if field not in ('rules_seen', 'shop_seen', 'greeted', 'extras_seen'):
            raise ValueError('알 수 없는 튜토리얼 확인 항목입니다.')
        with transaction(self.db) as cursor:
            cursor.execute(f'UPDATE tutorial_progress SET {field}=1 WHERE user_id=? AND active=1', (user,))

    def bind(self, user, channel, message):
        """개인 진행 메시지 위치를 저장해 재시작 후에도 연결한다."""
        with transaction(self.db) as cursor:
            cursor.execute('UPDATE tutorial_progress SET channel_id=?,message_id=? WHERE user_id=?',
                           (channel, message, user))

    def dismiss(self, user, session, message):
        """삭제된 화면 연결만 해제하며 완료 이력과 보상 지급 기록은 보존한다."""
        with transaction(self.db) as cursor:
            cursor.execute('''UPDATE tutorial_progress SET channel_id=NULL,message_id=NULL
                WHERE user_id=? AND session_id=? AND message_id=? AND active=0 AND completed_count>0''',
                           (user, session, message))

    def require_step_done(self, cursor, row, stamp):
        """단계별 실제 활동 기록을 확인하며 다음 버튼만으로 완료시키지 않는다."""
        user, stage = row['user_id'], row['stage']
        done = False
        if stage == 0:
            done = row['rules_seen']
        elif stage == 1:
            done = cursor.execute('SELECT 1 FROM attendance_records WHERE user_id=? AND day=?',
                                  (user, midnight(stamp))).fetchone()
        elif stage == 2:
            done = cursor.execute("SELECT 1 FROM simple_work_sessions WHERE user_id=? AND status='COMPLETED' AND completed_at>=?",
                                  (user, min(row['started_at'], stamp - 21600))).fetchone()
        elif stage == 3:
            done = row['shop_seen']
        elif stage == 4:
            done = row['quest_run']
        elif stage in (5, 7):
            done = cursor.execute('''SELECT 1 FROM tutorial_flights f JOIN travel_history h ON h.id=f.history_id
                WHERE f.session_id=? AND f.leg=? AND h.status='completed' ''', (row['session_id'], stage)).fetchone()
        elif stage == 6:
            done = cursor.execute("SELECT 1 FROM citizen_quests WHERE id=? AND user_id=? AND status='DONE'",
                                  (row['quest_run'], user)).fetchone()
        elif stage == 8:
            done = row['greeted']
        elif stage == 9:
            done = row['extras_seen']
        elif stage == 10:
            done = True
        if not done:
            raise ValueError('이 단계의 안내에 따라 활동을 마친 뒤 다음을 눌러주세요.')

    def navigate(self, user, action, expected_session, expected_page, stamp=None):
        """표시 판본을 확인하고 단계 확정 및 최초 보상을 한 번의 거래로 처리한다."""
        stamp = int(time.time()) if stamp is None else stamp
        with transaction(self.db) as cursor:
            row = progress(cursor, user)
            if not row or row['session_id'] != expected_session:
                raise ValueError('현재 튜토리얼 화면을 이용해주세요. 채널에 시작을 입력하면 이어갑니다.')
            if not row['active']:
                return row
            if row['page'] != expected_page:
                return row
            if action == 'exit':
                if not row['completed_count']:
                    raise ValueError('최초 튜토리얼을 완료한 뒤 종료할 수 있습니다.')
                cursor.execute('UPDATE tutorial_progress SET active=0 WHERE user_id=?', (user,))
            elif action == 'previous':
                cursor.execute('UPDATE tutorial_progress SET page=max(0,page-1) WHERE user_id=?', (user,))
            elif action == 'next' and row['active']:
                active_account(cursor, user)
                if row['page'] < row['stage']:
                    cursor.execute('UPDATE tutorial_progress SET page=page+1 WHERE user_id=?', (user,))
                else:
                    self.require_step_done(cursor, row, stamp)
                    if row['stage'] == 10:
                        if row['rewarded_at'] is None:
                            move_money(cursor, 'mint', f'user:{user}', nex_value('tutorial.completion_reward', 100),
                                       'tutorial_reward', f'tutorial:first:{user}', stamp, '최초 튜토리얼 완료 보상')
                        cursor.execute('''UPDATE tutorial_progress SET active=0,completed_count=completed_count+1,
                            rewarded_at=COALESCE(rewarded_at,?) WHERE user_id=?''', (stamp, user))
                    else:
                        cursor.execute('UPDATE tutorial_progress SET stage=stage+1,page=page+1 WHERE user_id=?', (user,))
            else:
                raise ValueError('현재 화면에서 이용할 수 없는 동작입니다.')
        return self.get(user)

    def candidates(self, cursor, user, stamp):
        """현재 지역에서 수락하고 비행기 한 번으로 진행할 수 있는 실제 의뢰만 고른다."""
        row = progress(cursor, user)
        if not row or not row['active'] or row['stage'] != 4:
            return None
        quests = cursor.execute('''SELECT q.* FROM regional_quests q WHERE q.region=? AND q.opens_at<=?
            AND min(q.accept_until,q.deadline)>? AND NOT EXISTS(SELECT 1 FROM citizen_quests r
                WHERE r.user_id=? AND r.quest_id=q.id)''', (row['origin'], stamp, stamp, user)).fetchall()
        return [dict(quest) for quest in quests if json.loads(quest['definition']).get('tutorial_user', user) == user
                and self.quest_destination(cursor, row, json.loads(quest['definition']))]

    def ensure_quest(self, user, stamp):
        """이미 완료한 주간 의뢰만 남았어도 기존 방문 레시피로 개인 실습 의뢰를 준비한다."""
        with transaction(self.db) as cursor:
            row = progress(cursor, user)
            if not row or not row['active'] or row['stage'] != 4 or row['quest_run']:
                return
            if self.candidates(cursor, user, stamp):
                return
            from util.content import week_start
            definition = dict(id='tutorial-visit', name='첫 비행 여행', client='Nexus 생활 안내소',
                description='비행기를 타고 이웃 지역을 방문한 뒤 내 퀘스트에서 완료해주세요.',
                region=row['origin'], kind='travel', target=1, conditions={}, reward={}, tutorial_user=user)
            destination = self.quest_destination(cursor, row, definition)
            if not destination:
                raise ValueError('튜토리얼 왕복 비행기 노선이 준비되지 않았습니다. 관리자에게 문의해주세요.')
            definition['destination'] = destination
            week = week_start(stamp)
            seed = hashlib.sha256(f'nexus-quests:{week}'.encode()).hexdigest()
            cursor.execute('INSERT OR IGNORE INTO quest_weeks VALUES (?,?,?)', (week, stamp, seed))
            key = 'tutorial:' + row['session_id']
            cursor.execute('''INSERT OR IGNORE INTO regional_quests VALUES (?,?,?,?,?,?,?,?)''',
                (key, week, row['origin'], key, json.dumps(definition, ensure_ascii=False), stamp,
                 stamp + 7 * 86400, stamp + 7 * 86400))

    def quest_destination(self, cursor, row, definition):
        """배송 또는 한 번 방문 의뢰에 사용할 활성 비행기 목적지를 결정한다."""
        if definition.get('kind') not in ('delivery', 'travel') or definition.get('target') != 1:
            return None
        destinations = [definition['destination']] if definition.get('destination') else list(range(1, 11))
        for destination in destinations:
            if destination == row['origin']:
                continue
            if self.flight(cursor, row['origin'], destination) and self.flight(cursor, destination, row['origin']):
                return destination
        return None

    def flight(self, cursor, departure, destination):
        """현재 실제 교통 엔진에 등록된 비행기 노선만 조회한다."""
        row = cursor.execute('''SELECT s.*,t.name FROM transport_services s JOIN transport_types t ON t.id=s.transport_id
            WHERE s.departure=? AND s.destination=? AND t.name='비행기' AND s.is_active=1 AND t.is_active=1 ORDER BY s.id LIMIT 1''',
                             (departure, destination)).fetchone()
        return dict(row) if row else None

    def select_quest(self, cursor, user, quest, run, stamp):
        """수락과 같은 트랜잭션 안에서 의뢰와 왕복 목적지를 고정한다."""
        row = progress(cursor, user)
        if not row or not row['active']:
            return
        allowed = self.candidates(cursor, user, stamp)
        if row['stage'] != 4 or row['quest_run'] or not any(item['id'] == quest['id'] for item in allowed or []):
            raise ValueError('튜토리얼 목록의 방문·배송 의뢰 한 개만 선택해주세요.')
        destination = self.quest_destination(cursor, row, json.loads(quest['definition']))
        cursor.execute('UPDATE tutorial_progress SET quest_run=?,destination=? WHERE user_id=?', (run, destination, user))


async def allow_tutorial(bot, interaction, root=None):
    """공통 진입점에서 현재 단계에 필요한 명령·버튼만 허용한다."""
    cog = bot.get_cog('Tutorial') if hasattr(bot, 'get_cog') else None
    if cog:
        return await cog.allow(interaction)
    # ORBIT도 운영 DB를 초기화하지 않고 진행 여부만 읽는다.
    path = (Path(root) if root is not None else Path(__file__).resolve().parents[1]) / 'data/nexus.db'
    if not path.exists():
        return True
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    try:
        row = progress(db.cursor(), interaction.user.id)
    finally:
        db.close()
    if not row or not row['active']:
        return True
    await deny(interaction)
    return False


async def deny(interaction):
    """중단된 상호작용에 동일한 비공개 안내를 보낸다."""
    import discord
    if interaction.type == discord.InteractionType.autocomplete:
        await interaction.response.autocomplete([])
    elif interaction.response.is_done():
        await interaction.followup.send(BLOCKED, ephemeral=True)
    else:
        await interaction.response.send_message(BLOCKED, ephemeral=True)
