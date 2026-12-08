# db.py
import os
from util.db_utils import *


os.makedirs("data", exist_ok=True)
db, cursor = connect()

# 국가 및 봇 설정
create_table(cursor, "settings", {
    "key": "TEXT PRIMARY KEY NOT NULL",
    "value": "TEXT NOT NULL",
    "description": "TEXT"
})

# 행정구역 정보
create_table(cursor, "departments", {
    "id": "INTEGER PRIMARY KEY CHECK(id BETWEEN 1 AND 10)",
    "name": "TEXT NOT NULL UNIQUE",
    "description": "TEXT",
    "role_id": "INTEGER UNIQUE",
    "category_id": "INTEGER",
    "transport_channel_id": "INTEGER",
    "party_display_channel_id": "INTEGER",
    "is_capital": "INTEGER NOT NULL DEFAULT 0"
})

# 시민 정보
create_table(cursor, "citizens", {
    "user_id": "INTEGER PRIMARY KEY",
    "citizen_id": "INTEGER NOT NULL UNIQUE",
    "balance": "INTEGER NOT NULL DEFAULT 0 CHECK(balance >= 0)",
    "department": "INTEGER NOT NULL REFERENCES departments(id)",
    "joined_at": "INTEGER NOT NULL",
    "weekly_income": "INTEGER NOT NULL DEFAULT 0",
    "total_income": "INTEGER NOT NULL DEFAULT 0",
    "total_tax": "INTEGER NOT NULL DEFAULT 0",
    "last_allowance": "INTEGER NOT NULL",
    "is_active": "INTEGER NOT NULL DEFAULT 1"
})

# 정기 작업 관리
create_table(cursor, "scheduler", {
    "task_name": "TEXT PRIMARY KEY NOT NULL",
    "last_run": "INTEGER",
    "next_run": "INTEGER",
    "interval_seconds": "INTEGER",
    "enabled": "INTEGER NOT NULL DEFAULT 1"
})

# 관리자 명령어 실행 기록
create_table(cursor, "admin_logs", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "admin_id": "INTEGER NOT NULL",
    "target_id": "INTEGER",
    "action": "TEXT NOT NULL",
    "details": "TEXT",
    "created_at": "INTEGER NOT NULL"
})

# --경제--
# 국가 국고
create_table(cursor, "treasury", {
    "id": "INTEGER PRIMARY KEY CHECK(id = 1)",
    "balance": "INTEGER NOT NULL DEFAULT 0 CHECK(balance >= 0)",
    "total_income": "INTEGER NOT NULL DEFAULT 0",
    "total_expense": "INTEGER NOT NULL DEFAULT 0",
    "updated_at": "INTEGER"
})

# 화폐 거래 및 입출금 기록
create_table(cursor, "transactions", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "sender_id": "INTEGER",
    "receiver_id": "INTEGER",
    "amount": "INTEGER NOT NULL CHECK(amount > 0)",
    "tax": "INTEGER NOT NULL DEFAULT 0",
    "transaction_type": "TEXT NOT NULL",
    "description": "TEXT",
    "created_at": "INTEGER NOT NULL"
})

# 일일 정부 지원금 지급 기록
create_table(cursor, "allowance_history", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "user_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "amount": "INTEGER NOT NULL DEFAULT 100",
    "payment_date": "TEXT NOT NULL",
    "payment_key": "TEXT NOT NULL UNIQUE",
    "paid_at": "INTEGER NOT NULL"
})

# 세금 징수 기록
create_table(cursor, "tax_history", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "user_id": "INTEGER REFERENCES citizens(user_id)",
    "company_id": "INTEGER REFERENCES companies(id)",
    "tax_type": "TEXT NOT NULL",
    "taxable_amount": "INTEGER NOT NULL",
    "tax_rate": "REAL NOT NULL",
    "amount": "INTEGER NOT NULL",
    "period_start": "INTEGER",
    "period_end": "INTEGER",
    "collected_at": "INTEGER NOT NULL"
})

# 기존 상점 계좌·주식 외래키 보존용 원장 (기업 실행 기능 없음)
create_table(cursor, "companies", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "name": "TEXT NOT NULL UNIQUE",
    "owner_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "department": "INTEGER NOT NULL REFERENCES departments(id)",
    "description": "TEXT",
    "balance": "INTEGER NOT NULL DEFAULT 0 CHECK(balance >= 0)",
    "weekly_profit": "INTEGER NOT NULL DEFAULT 0",
    "total_profit": "INTEGER NOT NULL DEFAULT 0",
    "role_id": "INTEGER",
    "created_at": "INTEGER NOT NULL",
    "is_active": "INTEGER NOT NULL DEFAULT 1"
})

# 주식 정보
create_table(cursor, "stocks", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "company_id": "INTEGER NOT NULL UNIQUE REFERENCES companies(id)",
    "symbol": "TEXT NOT NULL UNIQUE",
    "price": "INTEGER NOT NULL CHECK(price > 0)",
    "previous_price": "INTEGER NOT NULL CHECK(previous_price > 0)",
    "total_shares": "INTEGER NOT NULL CHECK(total_shares > 0)",
    "available_shares": "INTEGER NOT NULL CHECK(available_shares >= 0 AND available_shares <= total_shares)",
    "listed_at": "INTEGER NOT NULL",
    "updated_at": "INTEGER NOT NULL",
    "is_active": "INTEGER NOT NULL DEFAULT 1"
})

# 주식 가격 변동 기록
create_table(cursor, "stock_history", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "stock_id": "INTEGER NOT NULL REFERENCES stocks(id)",
    "price": "INTEGER NOT NULL CHECK(price > 0)",
    "volume": "INTEGER NOT NULL DEFAULT 0",
    "recorded_at": "INTEGER NOT NULL"
})

# 시민별 보유 주식
create_table(cursor, "holdings", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "user_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "stock_id": "INTEGER NOT NULL REFERENCES stocks(id)",
    "quantity": "INTEGER NOT NULL DEFAULT 0 CHECK(quantity >= 0)",
    "total_cost": "INTEGER NOT NULL DEFAULT 0 CHECK(total_cost >= 0)",
    "updated_at": "INTEGER NOT NULL"
})

# 판매 상품
create_table(cursor, "products", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "seller_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "company_id": "INTEGER REFERENCES companies(id)",
    "department": "INTEGER NOT NULL REFERENCES departments(id)",
    "name": "TEXT NOT NULL",
    "description": "TEXT",
    "price": "INTEGER NOT NULL CHECK(price > 0)",
    "quantity": "INTEGER NOT NULL DEFAULT 1 CHECK(quantity >= 0)",
    "created_at": "INTEGER NOT NULL",
    "is_active": "INTEGER NOT NULL DEFAULT 1"
})

# 상품 구매 기록
create_table(cursor, "purchases", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "product_id": "INTEGER NOT NULL REFERENCES products(id)",
    "buyer_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "seller_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "quantity": "INTEGER NOT NULL CHECK(quantity > 0)",
    "unit_price": "INTEGER NOT NULL",
    "total_price": "INTEGER NOT NULL",
    "tax": "INTEGER NOT NULL DEFAULT 0",
    "purchased_at": "INTEGER NOT NULL"
})
#--교통--
# 행정구역 간 이동 경로
create_table(cursor, "routes", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "departure": "INTEGER NOT NULL REFERENCES departments(id)",
    "destination": "INTEGER NOT NULL REFERENCES departments(id)",
    "distance": "REAL NOT NULL CHECK(distance > 0)",
    "is_active": "INTEGER NOT NULL DEFAULT 1"
})

# 이동 수단 정보
create_table(cursor, "transport_types", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "name": "TEXT NOT NULL UNIQUE",
    "base_price": "INTEGER NOT NULL DEFAULT 0",
    "price_per_distance": "REAL NOT NULL DEFAULT 0",
    "speed": "REAL NOT NULL CHECK(speed > 0)",
    "is_active": "INTEGER NOT NULL DEFAULT 1"
})

# 현재 이동 중인 시민
create_table(cursor, "travel", {
    "user_id": "INTEGER PRIMARY KEY REFERENCES citizens(user_id)",
    "departure": "INTEGER NOT NULL REFERENCES departments(id)",
    "destination": "INTEGER NOT NULL REFERENCES departments(id)",
    "transport_id": "INTEGER NOT NULL REFERENCES transport_types(id)",
    "price": "INTEGER NOT NULL CHECK(price >= 0)",
    "started_at": "INTEGER NOT NULL",
    "arrival_at": "INTEGER NOT NULL"
})

# 시민 이동 기록
create_table(cursor, "travel_history", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "user_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "departure": "INTEGER NOT NULL REFERENCES departments(id)",
    "destination": "INTEGER NOT NULL REFERENCES departments(id)",
    "transport_id": "INTEGER NOT NULL REFERENCES transport_types(id)",
    "price": "INTEGER NOT NULL",
    "started_at": "INTEGER NOT NULL",
    "arrival_at": "INTEGER NOT NULL",
    "completed_at": "INTEGER",
    "status": "TEXT NOT NULL DEFAULT 'completed'"
})
#--정치/선거--
# 정당 정보
create_table(cursor, "parties", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "name": "TEXT NOT NULL UNIQUE",
    "short_name": "TEXT NOT NULL UNIQUE",
    "leader_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "description": "TEXT",
    "color": "TEXT NOT NULL",
    "emoji": "TEXT",
    "balance": "INTEGER NOT NULL DEFAULT 0 CHECK(balance >= 0)",
    "role_id": "INTEGER",
    "created_at": "INTEGER NOT NULL",
    "is_active": "INTEGER NOT NULL DEFAULT 1"
})

# 정당 소속 시민
create_table(cursor, "party_members", {
    "user_id": "INTEGER PRIMARY KEY REFERENCES citizens(user_id)",
    "party_id": "INTEGER NOT NULL REFERENCES parties(id)",
    "position": "TEXT NOT NULL DEFAULT '당원'",
    "joined_at": "INTEGER NOT NULL"
})

# 선거 정보
create_table(cursor, "elections", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "name": "TEXT NOT NULL",
    "election_type": "TEXT NOT NULL",
    "department": "INTEGER REFERENCES departments(id)",
    "campaign_start": "INTEGER NOT NULL",
    "early_vote_start": "INTEGER NOT NULL",
    "vote_start": "INTEGER NOT NULL",
    "vote_end": "INTEGER NOT NULL",
    "status": "TEXT NOT NULL DEFAULT 'scheduled'",
    "winner_id": "INTEGER REFERENCES citizens(user_id)",
    "message_id": "INTEGER",
    "created_at": "INTEGER NOT NULL"
})

# 선거 후보자
create_table(cursor, "candidates", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "election_id": "INTEGER NOT NULL REFERENCES elections(id)",
    "user_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "party_id": "INTEGER REFERENCES parties(id)",
    "candidate_number": "INTEGER NOT NULL",
    "department": "INTEGER REFERENCES departments(id)",
    "pledges": "TEXT",
    "registered_at": "INTEGER NOT NULL",
    "is_active": "INTEGER NOT NULL DEFAULT 1"
})

# 투표 기록 (외부 공개 금지)
create_table(cursor, "votes", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "election_id": "INTEGER NOT NULL REFERENCES elections(id)",
    "voter_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "candidate_id": "INTEGER NOT NULL REFERENCES candidates(id)",
    "department": "INTEGER NOT NULL REFERENCES departments(id)",
    "is_early_vote": "INTEGER NOT NULL DEFAULT 0",
    "voted_at": "INTEGER NOT NULL"
})

# 선거 개표 결과
create_table(cursor, "election_results", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "election_id": "INTEGER NOT NULL REFERENCES elections(id)",
    "candidate_id": "INTEGER NOT NULL REFERENCES candidates(id)",
    "department": "INTEGER REFERENCES departments(id)",
    "vote_count": "INTEGER NOT NULL DEFAULT 0",
    "vote_percentage": "REAL NOT NULL DEFAULT 0",
    "is_winner": "INTEGER NOT NULL DEFAULT 0",
    "counted_at": "INTEGER NOT NULL"
})

# 대통령, 국회의원 등 국가 직책
create_table(cursor, "officials", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "user_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "position": "TEXT NOT NULL",
    "department": "INTEGER REFERENCES departments(id)",
    "role_id": "INTEGER",
    "salary": "INTEGER NOT NULL DEFAULT 0",
    "appointed_by": "INTEGER",
    "term_start": "INTEGER NOT NULL",
    "term_end": "INTEGER",
    "last_salary": "INTEGER",
    "is_active": "INTEGER NOT NULL DEFAULT 1"
})

# 국회 법률안
create_table(cursor, "bills", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "author_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "title": "TEXT NOT NULL",
    "content": "TEXT NOT NULL",
    "description": "TEXT",
    "status": "TEXT NOT NULL DEFAULT 'pending'",
    "vote_start": "INTEGER",
    "vote_end": "INTEGER",
    "created_at": "INTEGER NOT NULL",
    "message_id": "INTEGER"
})

# 법률안에 대한 국회의원 투표
create_table(cursor, "bill_votes", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "bill_id": "INTEGER NOT NULL REFERENCES bills(id)",
    "voter_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "vote": "INTEGER NOT NULL CHECK(vote IN (-1, 0, 1))",
    "voted_at": "INTEGER NOT NULL"
})

# 시행 중인 국가 법률
create_table(cursor, "laws", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "bill_id": "INTEGER REFERENCES bills(id)",
    "law_number": "TEXT NOT NULL UNIQUE",
    "title": "TEXT NOT NULL",
    "content": "TEXT NOT NULL",
    "law_type": "TEXT NOT NULL",
    "created_at": "INTEGER NOT NULL",
    "effective_at": "INTEGER NOT NULL",
    "updated_at": "INTEGER",
    "is_active": "INTEGER NOT NULL DEFAULT 1"
})
#--치안/관리--
# 서버 규칙 및 페이지별 임베드 내용
create_table(cursor, "rules", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "page": "INTEGER NOT NULL UNIQUE CHECK(page > 0)",
    "title": "TEXT NOT NULL",
    "content": "TEXT NOT NULL",
    "updated_at": "INTEGER"
})

# 금지 단어 및 자동 제재 설정
create_table(cursor, "banned_words", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "word": "TEXT NOT NULL UNIQUE",
    "match_type": "TEXT NOT NULL DEFAULT 'contains'",
    "punishment_type": "TEXT NOT NULL",
    "fine": "INTEGER NOT NULL DEFAULT 0",
    "timeout_seconds": "INTEGER NOT NULL DEFAULT 0",
    "delete_message": "INTEGER NOT NULL DEFAULT 1",
    "is_active": "INTEGER NOT NULL DEFAULT 1",
    "created_at": "INTEGER NOT NULL"
})

# 시민 처벌 기록
create_table(cursor, "punishments", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "user_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "admin_id": "INTEGER",
    "punishment_type": "TEXT NOT NULL",
    "reason": "TEXT NOT NULL",
    "fine": "INTEGER NOT NULL DEFAULT 0",
    "confiscated_amount": "INTEGER NOT NULL DEFAULT 0",
    "duration": "INTEGER NOT NULL DEFAULT 0",
    "created_at": "INTEGER NOT NULL",
    "expires_at": "INTEGER",
    "is_automatic": "INTEGER NOT NULL DEFAULT 0",
    "is_revoked": "INTEGER NOT NULL DEFAULT 0",
    "revoked_by": "INTEGER",
    "revoked_at": "INTEGER",
    "revoke_reason": "TEXT"
})

# 시민 신고 기록
create_table(cursor, "reports", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "reporter_id": "INTEGER NOT NULL",
    "target_id": "INTEGER NOT NULL",
    "reason": "TEXT NOT NULL",
    "evidence": "TEXT",
    "channel_id": "INTEGER",
    "message_id": "INTEGER",
    "status": "TEXT NOT NULL DEFAULT 'pending'",
    "handled_by": "INTEGER",
    "result": "TEXT",
    "created_at": "INTEGER NOT NULL",
    "handled_at": "INTEGER"
})

# 처벌에 대한 이의제기
create_table(cursor, "appeals", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "punishment_id": "INTEGER NOT NULL REFERENCES punishments(id)",
    "user_id": "INTEGER NOT NULL",
    "reason": "TEXT NOT NULL",
    "evidence": "TEXT",
    "status": "TEXT NOT NULL DEFAULT 'pending'",
    "reviewed_by": "INTEGER",
    "result": "TEXT",
    "created_at": "INTEGER NOT NULL",
    "reviewed_at": "INTEGER"
})

# 관리자 직급별 권한
create_table(cursor, "admin_permissions", {
    "role_id": "INTEGER PRIMARY KEY",
    "name": "TEXT NOT NULL",
    "level": "INTEGER NOT NULL CHECK(level BETWEEN 1 AND 3)",
    "can_warn": "INTEGER NOT NULL DEFAULT 0",
    "can_fine": "INTEGER NOT NULL DEFAULT 0",
    "can_timeout": "INTEGER NOT NULL DEFAULT 0",
    "can_confiscate": "INTEGER NOT NULL DEFAULT 0",
    "can_ban": "INTEGER NOT NULL DEFAULT 0",
    "can_revoke": "INTEGER NOT NULL DEFAULT 0",
    "can_manage_economy": "INTEGER NOT NULL DEFAULT 0",
    "can_manage_election": "INTEGER NOT NULL DEFAULT 0",
    "can_manage_settings": "INTEGER NOT NULL DEFAULT 0",
    "max_fine": "INTEGER NOT NULL DEFAULT 0",
    "max_timeout": "INTEGER NOT NULL DEFAULT 0"
})
#--시위/혁명/운동--
# 시위 정보
create_table(cursor, "protests", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "creator_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "name": "TEXT NOT NULL",
    "description": "TEXT NOT NULL",
    "department": "INTEGER REFERENCES departments(id)",
    "demands": "TEXT",
    "status": "TEXT NOT NULL DEFAULT 'active'",
    "message_id": "INTEGER",
    "created_at": "INTEGER NOT NULL",
    "ended_at": "INTEGER"
})

# 시위 참가자
create_table(cursor, "protest_members", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "protest_id": "INTEGER NOT NULL REFERENCES protests(id)",
    "user_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "joined_at": "INTEGER NOT NULL"
})

# 가상 혁명 이벤트 정보
create_table(cursor, "revolutions", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "creator_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "republic_id": "INTEGER NOT NULL REFERENCES republics(id)",
    "name": "TEXT NOT NULL",
    "description": "TEXT",
    "participant_count": "INTEGER NOT NULL DEFAULT 0",
    "success_rate": "REAL NOT NULL DEFAULT 0 CHECK(success_rate BETWEEN 0 AND 100)",
    "random_result": "REAL",
    "status": "TEXT NOT NULL DEFAULT 'recruiting'",
    "confiscated_total": "INTEGER NOT NULL DEFAULT 0",
    "message_id": "INTEGER",
    "created_at": "INTEGER NOT NULL",
    "deadline": "INTEGER NOT NULL",
    "ended_at": "INTEGER"
})

# 가상 혁명 이벤트 참가자
create_table(cursor, "revolution_members", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "revolution_id": "INTEGER NOT NULL REFERENCES revolutions(id)",
    "user_id": "INTEGER NOT NULL REFERENCES citizens(user_id)",
    "confiscated_amount": "INTEGER NOT NULL DEFAULT 0",
    "joined_at": "INTEGER NOT NULL"
})

# 공화국 차수 및 존속 기간
create_table(cursor, "republics", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "generation": "INTEGER NOT NULL UNIQUE CHECK(generation > 0)",
    "name": "TEXT NOT NULL",
    "king_id": "INTEGER NOT NULL",
    "established_at": "INTEGER NOT NULL",
    "ended_at": "INTEGER",
    "end_reason": "TEXT",
    "is_active": "INTEGER NOT NULL DEFAULT 1"
})

# 국가 역사 및 주요 사건 기록
create_table(cursor, "history", {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "republic_id": "INTEGER REFERENCES republics(id)",
    "event_type": "TEXT NOT NULL",
    "title": "TEXT NOT NULL",
    "description": "TEXT",
    "department": "INTEGER REFERENCES departments(id)",
    "related_id": "INTEGER",
    "created_at": "INTEGER NOT NULL"
})

# 시민별 동일 주식의 보유 기록 중복 방지
cursor.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS unique_holding
    ON holdings(user_id, stock_id)
""")

# 동일한 날짜에 지원금 중복 지급 방지
cursor.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS unique_allowance
    ON allowance_history(user_id, payment_date)
""")

# 동일 출발지와 도착지의 경로 중복 방지
cursor.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS unique_route
    ON routes(departure, destination)
""")

# 동일 선거에 중복 출마 방지
cursor.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS unique_candidate
    ON candidates(election_id, user_id) WHERE is_active=1
""")

# 동일 선거에서 후보자 번호 중복 방지
cursor.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS unique_candidate_number
    ON candidates(election_id, candidate_number)
""")

# 사전투표 및 본투표 중복 참여 방지
cursor.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS unique_vote
    ON votes(election_id, voter_id)
""")

# 국회의원의 법률안 중복 투표 방지
cursor.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS unique_bill_vote
    ON bill_votes(bill_id, voter_id)
""")

# 시위 중복 참가 방지
cursor.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS unique_protest_member
    ON protest_members(protest_id, user_id)
""")

# 가상 혁명 이벤트 중복 참가 방지
cursor.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS unique_revolution_member
    ON revolution_members(revolution_id, user_id)
""")

# 동시에 여러 공화국이 활성화되는 것을 방지
cursor.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS unique_active_republic
    ON republics(is_active)
    WHERE is_active = 1
""")

departments = [
    (1, "Nexus", "국가의 수도이자 정치와 행정의 중심지"),
    (2, "Arden", "농업과 식량 생산의 중심지"),
    (3, "Velois", "금융과 주식시장의 중심지"),
    (4, "Lumière", "문화와 예술의 중심지"),
    (5, "Monterre", "광물 자원과 광업의 중심지"),
    (6, "Serein", "자연환경과 관광의 중심지"),
    (7, "Valen", "제조업과 산업의 중심지"),
    (8, "Norvel", "과학과 첨단 기술의 중심지"),
    (9, "Ester", "무역과 물류의 중심지"),
    (10, "Solea", "상업과 시장의 중심지")
]

for department_id, name, description in departments:
    if not exists_data(cursor, "departments", {
        "id": department_id
    }):
        insert_data(cursor, "departments", {
            "id": department_id,
            "name": name,
            "description": description,
            "is_capital": int(department_id == 1)
        })

# 국고 초기화
if not exists_data(cursor, "treasury", {"id": 1}):
    insert_data(cursor, "treasury", {
        "id": 1,
        "balance": 0
    })

# 모든 변경 사항 저장
if not exists_data(cursor, "rules", {"page": 1}):
    insert_data(cursor, "rules", {
        "page": 1,
        "title": "📜 Nexus 제1공화국 헌법",
        "content": "제1장. 국가의 기본 질서"
    })

if not exists_data(cursor, "rules", {"page": 2}):
    insert_data(cursor, "rules", {
        "page": 2,
        "title": "📜 Nexus 제1공화국 헌법",
        "content": "제2장. 국민의 권리와 의무"
    })

commit(db)

# 기존 데이터는 유지하고 3단계 채팅 관리 보조 스키마만 추가한다.
from util.moderation import migrate_moderation

migrate_moderation(db)

from util.audit_logs import migrate_audit_logs

migrate_audit_logs(db)

from util.economy import migrate_economy

migrate_economy(db)

from util.civic_runtime import expand_departments, migrate_civic

expand_departments(db)
migrate_civic(db)

from util.spam import migrate_spam

migrate_spam(db)

from util.shop_schema import migrate_shops
from util.moderation import transaction
from util.shop_backup import archive_enterprise_data

archive_enterprise_data(db)
with transaction(db) as cursor:
    migrate_shops(cursor)
