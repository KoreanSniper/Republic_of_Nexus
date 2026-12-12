"""생활 시뮬레이션 전환용 순차 스키마를 기존 자료 삭제 없이 설치한다."""

import hashlib
from contextlib import closing
from pathlib import Path
import sqlite3
import time
from util.content_schema import STATEMENTS as CONTENT_STATEMENTS


MIGRATIONS = (
    (1, '단일 대통령 선거와 가상 혁명', (
        '''CREATE TABLE nexus_president_elections(
            id TEXT PRIMARY KEY,phase TEXT NOT NULL CHECK(phase IN
            ('REGISTRATION','CAMPAIGN','DEBATE','SILENCE','VOTING','RESULT')),
            revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
            starts_at INTEGER NOT NULL,ends_at INTEGER NOT NULL CHECK(ends_at>=starts_at),
            schedule_json TEXT NOT NULL,policy_json TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
            outcome TEXT,result_json TEXT,created_at INTEGER NOT NULL,completed_at INTEGER)''',
        'CREATE UNIQUE INDEX nexus_one_president_election ON nexus_president_elections(active) WHERE active=1',
        '''CREATE TABLE nexus_president_candidates(
            id TEXT PRIMARY KEY,election_id TEXT NOT NULL REFERENCES nexus_president_elections(id),
            user_id INTEGER NOT NULL REFERENCES citizens(user_id),number INTEGER NOT NULL CHECK(number>0),
            status TEXT NOT NULL CHECK(status IN ('REGISTERED','WITHDRAWN','DISQUALIFIED')),
            introduction TEXT NOT NULL,pledges TEXT NOT NULL,slogan TEXT NOT NULL,
            fee INTEGER NOT NULL CHECK(fee>=0),created_at INTEGER NOT NULL,
            UNIQUE(election_id,user_id),UNIQUE(election_id,number),UNIQUE(election_id,id))''',
        '''CREATE TABLE nexus_president_votes(
            election_id TEXT NOT NULL REFERENCES nexus_president_elections(id),
            voter_id INTEGER NOT NULL REFERENCES citizens(user_id),candidate_id TEXT NOT NULL,
            support INTEGER NOT NULL CHECK(support IN (0,1)),confirmed_at INTEGER NOT NULL,
            PRIMARY KEY(election_id,voter_id),
            FOREIGN KEY(election_id,candidate_id) REFERENCES nexus_president_candidates(election_id,id))''',
        '''CREATE TABLE nexus_president_refunds(
            election_id TEXT NOT NULL,candidate_id TEXT NOT NULL,request_key TEXT NOT NULL UNIQUE,
            amount INTEGER NOT NULL CHECK(amount>=0),fraction_tenths INTEGER NOT NULL DEFAULT 0
            CHECK(fraction_tenths BETWEEN 0 AND 9),settled_at INTEGER NOT NULL,
            PRIMARY KEY(election_id,candidate_id),
            FOREIGN KEY(election_id,candidate_id) REFERENCES nexus_president_candidates(election_id,id))''',
        '''CREATE TABLE nexus_president_transitions(
            election_id TEXT NOT NULL REFERENCES nexus_president_elections(id),phase TEXT NOT NULL,
            due_at INTEGER NOT NULL,processed_at INTEGER NOT NULL,result_json TEXT NOT NULL,
            PRIMARY KEY(election_id,phase))''',
        '''CREATE TABLE nexus_president_terms(
            id TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES citizens(user_id),
            election_id TEXT NOT NULL UNIQUE REFERENCES nexus_president_elections(id),
            starts_at INTEGER NOT NULL,ends_at INTEGER NOT NULL CHECK(ends_at>starts_at),
            active INTEGER NOT NULL CHECK(active IN (0,1)),ended_at INTEGER,ended_reason TEXT)''',
        'CREATE UNIQUE INDEX nexus_one_president_term ON nexus_president_terms(active) WHERE active=1',
        '''CREATE TABLE nexus_game_revolutions(
            id TEXT PRIMARY KEY,creator_id INTEGER NOT NULL REFERENCES citizens(user_id),
            president_term_id TEXT NOT NULL REFERENCES nexus_president_terms(id),name TEXT NOT NULL,
            description TEXT NOT NULL,state TEXT NOT NULL CHECK(state IN
            ('IDLE','RECRUITING','RESOLVING','SUCCESS','FAILED','CANCELLED')),
            revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),created_at INTEGER NOT NULL,
            ends_at INTEGER NOT NULL,policy_json TEXT NOT NULL,result_json TEXT,resolved_at INTEGER)''',
        '''CREATE UNIQUE INDEX nexus_one_game_revolution ON nexus_game_revolutions((1))
            WHERE state IN ('RECRUITING','RESOLVING')''',
        '''CREATE TABLE nexus_game_revolution_members(
            revolution_id TEXT NOT NULL REFERENCES nexus_game_revolutions(id),
            user_id INTEGER NOT NULL REFERENCES citizens(user_id),joined_at INTEGER NOT NULL,
            PRIMARY KEY(revolution_id,user_id))''',
        '''CREATE TABLE nexus_political_slot(
            id INTEGER PRIMARY KEY CHECK(id=1),election_id TEXT UNIQUE REFERENCES nexus_president_elections(id),
            revolution_id TEXT UNIQUE REFERENCES nexus_game_revolutions(id),
            CHECK(election_id IS NULL OR revolution_id IS NULL))''',
        'INSERT INTO nexus_political_slot(id) VALUES (1)',
        '''CREATE TRIGGER nexus_election_mutex_insert BEFORE INSERT ON nexus_president_elections
            WHEN NEW.active=1 BEGIN
            SELECT CASE WHEN EXISTS(SELECT 1 FROM nexus_game_revolutions WHERE state IN ('RECRUITING','RESOLVING'))
            THEN RAISE(ABORT,'혁명 진행 중에는 선거를 시작할 수 없습니다.') END; END''',
        '''CREATE TRIGGER nexus_election_mutex_update BEFORE UPDATE OF active ON nexus_president_elections
            WHEN NEW.active=1 BEGIN
            SELECT CASE WHEN EXISTS(SELECT 1 FROM nexus_game_revolutions WHERE state IN ('RECRUITING','RESOLVING'))
            THEN RAISE(ABORT,'혁명 진행 중에는 선거를 시작할 수 없습니다.') END; END''',
        '''CREATE TRIGGER nexus_revolution_mutex_insert BEFORE INSERT ON nexus_game_revolutions
            WHEN NEW.state IN ('RECRUITING','RESOLVING') BEGIN
            SELECT CASE WHEN EXISTS(SELECT 1 FROM nexus_president_elections WHERE active=1)
            THEN RAISE(ABORT,'선거 진행 중에는 혁명을 시작할 수 없습니다.') END;
            SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM nexus_president_terms WHERE id=NEW.president_term_id AND active=1)
            THEN RAISE(ABORT,'현직 대통령이 필요합니다.') END; END''',
        '''CREATE TRIGGER nexus_revolution_mutex_update BEFORE UPDATE OF state ON nexus_game_revolutions
            WHEN NEW.state IN ('RECRUITING','RESOLVING') BEGIN
            SELECT CASE WHEN EXISTS(SELECT 1 FROM nexus_president_elections WHERE active=1)
            THEN RAISE(ABORT,'선거 진행 중에는 혁명을 시작할 수 없습니다.') END;
            SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM nexus_president_terms WHERE id=NEW.president_term_id AND active=1)
            THEN RAISE(ABORT,'현직 대통령이 필요합니다.') END; END''',
        '''CREATE TRIGGER nexus_election_slot_insert AFTER INSERT ON nexus_president_elections
            WHEN NEW.active=1 BEGIN UPDATE nexus_political_slot SET election_id=NEW.id WHERE id=1; END''',
        '''CREATE TRIGGER nexus_election_slot_update AFTER UPDATE OF active ON nexus_president_elections
            BEGIN UPDATE nexus_political_slot SET election_id=CASE WHEN NEW.active=1 THEN NEW.id ELSE NULL END
            WHERE id=1 AND (NEW.active=1 OR election_id=NEW.id); END''',
        '''CREATE TRIGGER nexus_revolution_slot_insert AFTER INSERT ON nexus_game_revolutions
            WHEN NEW.state IN ('RECRUITING','RESOLVING')
            BEGIN UPDATE nexus_political_slot SET revolution_id=NEW.id WHERE id=1; END''',
        '''CREATE TRIGGER nexus_revolution_slot_update AFTER UPDATE OF state ON nexus_game_revolutions
            BEGIN UPDATE nexus_political_slot SET revolution_id=CASE WHEN NEW.state IN ('RECRUITING','RESOLVING')
            THEN NEW.id ELSE NULL END WHERE id=1 AND
            (NEW.state IN ('RECRUITING','RESOLVING') OR revolution_id=NEW.id); END''',
        '''CREATE TABLE nexus_game_outbox(
            event_key TEXT PRIMARY KEY,kind TEXT NOT NULL,payload TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING','DONE')),
            next_at INTEGER NOT NULL,attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
            last_error TEXT,completed_at INTEGER)''',
        'CREATE INDEX nexus_game_outbox_due ON nexus_game_outbox(status,next_at)',
    )),
    (2, '직업 선택·성장·세션·급여 원장', (
        '''CREATE TABLE nexus_job_progress(
            user_id INTEGER NOT NULL REFERENCES citizens(user_id),job_id TEXT NOT NULL
            CHECK(job_id IN ('office','construction','farming','technical','management')),
            level INTEGER NOT NULL DEFAULT 1 CHECK(level>0),xp INTEGER NOT NULL DEFAULT 0 CHECK(xp>=0),
            lifetime_reward INTEGER NOT NULL DEFAULT 0 CHECK(lifetime_reward>=0),
            statistics TEXT NOT NULL DEFAULT '{}',unlocks TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY(user_id,job_id))''',
        '''CREATE TABLE nexus_job_selection(
            user_id INTEGER PRIMARY KEY REFERENCES citizens(user_id),job_id TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),changed_at INTEGER NOT NULL,
            FOREIGN KEY(user_id,job_id) REFERENCES nexus_job_progress(user_id,job_id))''',
        '''CREATE TABLE nexus_job_sessions(
            id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,job_id TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('READY','ACTIVE','PAUSED','COMPLETED','SETTLED','ABANDONED')),
            revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),seed TEXT NOT NULL,
            policy_json TEXT NOT NULL,payload TEXT NOT NULL,created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,last_input_at INTEGER,completed_at INTEGER,settled_at INTEGER,
            FOREIGN KEY(user_id,job_id) REFERENCES nexus_job_progress(user_id,job_id))''',
        '''CREATE UNIQUE INDEX nexus_one_unfinished_job ON nexus_job_sessions(user_id)
            WHERE state IN ('READY','ACTIVE','PAUSED','COMPLETED')''',
        'CREATE INDEX nexus_job_sessions_owner ON nexus_job_sessions(user_id,job_id,created_at)',
        '''CREATE TABLE nexus_job_rewards(
            reward_id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,job_id TEXT NOT NULL,
            session_id TEXT REFERENCES nexus_job_sessions(id),source_type TEXT NOT NULL,source_id TEXT NOT NULL,
            earned INTEGER NOT NULL CHECK(earned>=0),paid INTEGER NOT NULL DEFAULT 0 CHECK(paid>=0 AND paid<=earned),
            xp INTEGER NOT NULL CHECK(xp>=0),earned_at INTEGER NOT NULL,settled_at INTEGER,
            UNIQUE(job_id,source_type,source_id),
            FOREIGN KEY(user_id,job_id) REFERENCES nexus_job_progress(user_id,job_id))''',
        'CREATE INDEX nexus_job_rewards_pending ON nexus_job_rewards(user_id,settled_at,earned_at)',
        '''CREATE TABLE nexus_job_reward_payments(
            request_key TEXT PRIMARY KEY,reward_id TEXT NOT NULL REFERENCES nexus_job_rewards(reward_id),
            user_id INTEGER NOT NULL REFERENCES citizens(user_id),kst_day TEXT NOT NULL,
            amount INTEGER NOT NULL CHECK(amount>0),created_at INTEGER NOT NULL)''',
        'CREATE INDEX nexus_job_daily_payments ON nexus_job_reward_payments(user_id,kst_day)',
        '''CREATE TABLE nexus_job_upgrades(
            user_id INTEGER NOT NULL,job_id TEXT NOT NULL,upgrade_id TEXT NOT NULL,
            level INTEGER NOT NULL CHECK(level>0),purchased_at INTEGER NOT NULL,
            PRIMARY KEY(user_id,job_id,upgrade_id),
            FOREIGN KEY(user_id,job_id) REFERENCES nexus_job_progress(user_id,job_id))''',
    )),
    (3, '다섯 직업별 게임 영속 데이터', (
        '''CREATE TABLE nexus_office_problems(
            id TEXT PRIMARY KEY,session_id TEXT NOT NULL REFERENCES nexus_job_sessions(id),
            ordinal INTEGER NOT NULL CHECK(ordinal>=0),kind TEXT NOT NULL,seed TEXT NOT NULL,
            prompt TEXT NOT NULL,answer_json TEXT NOT NULL,difficulty INTEGER NOT NULL CHECK(difficulty>0),
            reward INTEGER NOT NULL CHECK(reward>=0),answered_at INTEGER,correct INTEGER CHECK(correct IN (0,1)),
            UNIQUE(session_id,ordinal))''',
        '''CREATE TABLE nexus_construction_state(
            user_id INTEGER PRIMARY KEY REFERENCES citizens(user_id),hp INTEGER NOT NULL CHECK(hp>=0),
            max_hp INTEGER NOT NULL CHECK(max_hp>0 AND hp<=max_hp),hp_updated_at INTEGER NOT NULL,
            recovery_remainder INTEGER NOT NULL DEFAULT 0 CHECK(recovery_remainder>=0))''',
        '''CREATE TABLE nexus_farm_plots(
            id TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES citizens(user_id),
            slot INTEGER NOT NULL CHECK(slot>=0),unlocked_at INTEGER NOT NULL,UNIQUE(user_id,slot),UNIQUE(id,user_id))''',
        '''CREATE TABLE nexus_farm_crops(
            crop_id TEXT PRIMARY KEY,owner_id INTEGER NOT NULL REFERENCES citizens(user_id),plot_id TEXT NOT NULL,
            species_id TEXT NOT NULL,seed TEXT NOT NULL,planted_at INTEGER NOT NULL,
            growth_duration INTEGER NOT NULL CHECK(growth_duration BETWEEN 1 AND 604800),
            harvest_ready_at INTEGER NOT NULL CHECK(harvest_ready_at=planted_at+growth_duration),
            base_yield INTEGER NOT NULL CHECK(base_yield>0),size INTEGER NOT NULL CHECK(size>0),
            quality INTEGER NOT NULL CHECK(quality>0),rarity TEXT NOT NULL,
            bonus_yield INTEGER NOT NULL CHECK(bonus_yield>=0),policy_json TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('GROWING','HARVESTED')),harvested_at INTEGER,
            FOREIGN KEY(plot_id,owner_id) REFERENCES nexus_farm_plots(id,user_id))''',
        "CREATE UNIQUE INDEX nexus_one_crop_per_plot ON nexus_farm_crops(plot_id) WHERE status='GROWING'",
        'CREATE INDEX nexus_farm_owner ON nexus_farm_crops(owner_id,status,harvest_ready_at)',
        '''CREATE TABLE nexus_farm_collection(
            user_id INTEGER NOT NULL REFERENCES citizens(user_id),species_id TEXT NOT NULL,
            harvests INTEGER NOT NULL CHECK(harvests>0),total_yield INTEGER NOT NULL CHECK(total_yield>0),
            max_size INTEGER NOT NULL CHECK(max_size>0),max_yield INTEGER NOT NULL CHECK(max_yield>0),
            rare_records TEXT NOT NULL,PRIMARY KEY(user_id,species_id))''',
        '''CREATE TABLE nexus_technical_problems(
            id TEXT PRIMARY KEY,session_id TEXT NOT NULL REFERENCES nexus_job_sessions(id),
            ordinal INTEGER NOT NULL CHECK(ordinal>=0),kind TEXT NOT NULL,
            judge TEXT NOT NULL CHECK(judge IN ('EXACT_MATCH','ACCEPTED_ANSWERS','AST_MATCH','MULTIPLE_CHOICE','WIRING')),
            prompt TEXT NOT NULL,answer_json TEXT NOT NULL,wiring_json TEXT NOT NULL DEFAULT '{}',
            reward INTEGER NOT NULL CHECK(reward>=0),completed_at INTEGER,UNIQUE(session_id,ordinal))''',
        '''CREATE TABLE nexus_management_npcs(
            id TEXT PRIMARY KEY,session_id TEXT NOT NULL REFERENCES nexus_job_sessions(id),
            name TEXT NOT NULL,speed INTEGER NOT NULL CHECK(speed>=0),accuracy INTEGER NOT NULL CHECK(accuracy>=0),
            skill INTEGER NOT NULL CHECK(skill>=0),stamina INTEGER NOT NULL CHECK(stamina>=0),
            fatigue INTEGER NOT NULL CHECK(fatigue>=0),UNIQUE(session_id,id))''',
        '''CREATE TABLE nexus_management_tasks(
            id TEXT PRIMARY KEY,session_id TEXT NOT NULL REFERENCES nexus_job_sessions(id),
            required_work INTEGER NOT NULL CHECK(required_work>0),attribute_weights TEXT NOT NULL,
            resource_cost INTEGER NOT NULL CHECK(resource_cost>=0),budget_cost INTEGER NOT NULL CHECK(budget_cost>=0),
            priority INTEGER NOT NULL CHECK(priority>=0),progress INTEGER NOT NULL CHECK(progress>=0 AND progress<=required_work),
            status TEXT NOT NULL CHECK(status IN ('PENDING','ACTIVE','DONE','DEFERRED')),
            policy_json TEXT NOT NULL,UNIQUE(session_id,id))''',
        '''CREATE TABLE nexus_management_assignments(
            session_id TEXT NOT NULL,npc_id TEXT NOT NULL,task_id TEXT NOT NULL,
            PRIMARY KEY(session_id,npc_id),
            FOREIGN KEY(session_id,npc_id) REFERENCES nexus_management_npcs(session_id,id),
            FOREIGN KEY(session_id,task_id) REFERENCES nexus_management_tasks(session_id,id))''',
        '''CREATE TABLE nexus_management_events(
            id TEXT PRIMARY KEY,session_id TEXT NOT NULL REFERENCES nexus_job_sessions(id),
            turn INTEGER NOT NULL CHECK(turn>=0),kind TEXT NOT NULL,payload TEXT NOT NULL,
            selected_choice TEXT,resolved_at INTEGER,UNIQUE(session_id,turn))''',
    )),
    (4, '광고 유지와 개인 게임 운영 보조 원장', (
        '''CREATE TABLE nexus_president_refund_payments(
            election_id TEXT NOT NULL,candidate_id TEXT NOT NULL,paid INTEGER NOT NULL CHECK(paid>=0),
            PRIMARY KEY(election_id,candidate_id),FOREIGN KEY(election_id,candidate_id)
            REFERENCES nexus_president_refunds(election_id,candidate_id))''',
        'INSERT INTO nexus_president_refund_payments SELECT election_id,candidate_id,amount FROM nexus_president_refunds',
        '''CREATE TABLE nexus_president_electorate(
            election_id TEXT NOT NULL REFERENCES nexus_president_elections(id),
            user_id INTEGER NOT NULL REFERENCES citizens(user_id),qualified_at INTEGER NOT NULL,
            PRIMARY KEY(election_id,user_id))''',
        '''CREATE TABLE nexus_voice_ads(
            id TEXT PRIMARY KEY,election_id TEXT NOT NULL REFERENCES nexus_president_elections(id),
            user_id INTEGER NOT NULL REFERENCES citizens(user_id),text TEXT NOT NULL,
            price INTEGER NOT NULL CHECK(price>=0),created_at INTEGER NOT NULL,expires_at INTEGER NOT NULL,
            channel_id INTEGER UNIQUE,status TEXT NOT NULL CHECK(status IN ('PENDING','ACTIVE','EXPIRED')))''',
        '''CREATE TABLE nexus_ad_messages(message_id INTEGER PRIMARY KEY,created_at INTEGER NOT NULL)''',
        '''CREATE TABLE nexus_ad_posts(id TEXT PRIMARY KEY,payload TEXT NOT NULL,
            created_at INTEGER NOT NULL,status TEXT NOT NULL CHECK(status IN ('PENDING','DONE')),next_at INTEGER NOT NULL)''',
        'CREATE INDEX nexus_ads_due ON nexus_ad_posts(status,next_at)',
        '''CREATE TABLE nexus_job_operations(
            request_key TEXT PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES citizens(user_id),
            operation TEXT NOT NULL,created_at INTEGER NOT NULL)''',
    )),
    (5, '시민 프로필 공개 설정과 꾸미기', (
        '''CREATE TABLE citizen_profiles(
            user_id INTEGER PRIMARY KEY REFERENCES citizens(user_id),preferences TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK(revision>0),created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL)''',
    )),
    (6, '가상 인벤토리와 활동 목표 및 메시지 제작', CONTENT_STATEMENTS),
    (7, '주간 지역 퀘스트 원격 열람권', (
        '''CREATE TABLE quest_remote_passes(
            user_id INTEGER NOT NULL REFERENCES citizens(user_id),region INTEGER NOT NULL CHECK(region BETWEEN 1 AND 10),
            week INTEGER NOT NULL,expires_at INTEGER NOT NULL,price INTEGER NOT NULL CHECK(price>=0),
            purchased_at INTEGER NOT NULL,request_key TEXT NOT NULL UNIQUE,PRIMARY KEY(user_id,region,week))''',
    )),
)


def schema_checksums():
    """이미 적용한 스키마 변경을 감지하기 위해 각 버전의 고정 지문을 반환한다."""
    return {version: hashlib.sha256('\n'.join(statements).encode('utf-8')).hexdigest()
            for version, name, statements in MIGRATIONS}


def backup_before_upgrade(db):
    """파일 DB에서 아직 적용하지 않은 스키마가 있으면 WAL 포함 백업을 먼저 만든다."""
    existing=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nexus_reform_schema_versions'").fetchone()
    applied=[row[0] for row in db.execute('SELECT version FROM nexus_reform_schema_versions')] if existing else []
    if set(applied)=={version for version,name,statements in MIGRATIONS}:return
    source=next((row[2] for row in db.execute('PRAGMA database_list') if row[1]=='main'),None)
    if not source:return
    path=Path(source).resolve();directory=path.parent/'reform-backups';directory.mkdir(exist_ok=True)
    target=directory/f'{path.stem}-before-v{max(version for version,name,statements in MIGRATIONS)}-{time.time_ns()}.sqlite3'
    with closing(sqlite3.connect(target)) as backup:db.backup(backup)


def migrate_reform_schema(db, stamp=None):
    """호출자가 승인한 DB 연결에만 순차 스키마를 원자적으로 추가한다."""
    if db.in_transaction:
        raise ValueError('개편 마이그레이션은 다른 거래 밖에서 실행해야 합니다.')
    backup_before_upgrade(db)
    stamp = int(time.time()) if stamp is None else stamp
    checksums = schema_checksums()
    db.execute('PRAGMA foreign_keys=ON')
    before_fk = set(db.execute('PRAGMA foreign_key_check'))
    db.execute('BEGIN IMMEDIATE')
    try:
        db.execute('''CREATE TABLE IF NOT EXISTS nexus_reform_schema_versions(
            version INTEGER PRIMARY KEY CHECK(version>0),name TEXT NOT NULL,
            checksum TEXT NOT NULL,applied_at INTEGER NOT NULL)''')
        previous = {row[0]: row[1] for row in db.execute('SELECT version,checksum FROM nexus_reform_schema_versions')}
        if any(checksums.get(version) != checksum for version, checksum in previous.items()):
            raise ValueError('알 수 없거나 변경된 개편 스키마 이력입니다.')
        if sorted(previous) != list(range(1, len(previous) + 1)):
            raise ValueError('개편 스키마 적용 순서가 연속적이지 않습니다.')
        for version, name, statements in MIGRATIONS:
            if version in previous:
                continue
            for sql in statements:
                db.execute(sql)
            db.execute('INSERT INTO nexus_reform_schema_versions VALUES (?,?,?,?)',
                       (version, name, checksums[version], stamp))
        if set(db.execute('PRAGMA foreign_key_check')) - before_fk:
            raise ValueError('개편 스키마 적용으로 새로운 외래 키 문제가 생겼습니다.')
        db.commit()
    except BaseException:
        db.rollback()
        raise
