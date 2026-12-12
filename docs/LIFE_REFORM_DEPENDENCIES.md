# 개편 의존성 조사 — 2026-12-10

이 문서는 소스를 실행하지 않고 AST로 조사한 전환 전 목록이다. 선언된 명령/작업자가 실제 등록되는지는 3단계 이후 별도 검사하며, 정적 분석을 실행 검증으로 간주하지 않는다.

## 제거할 전용 모듈

| 파일 | 현재 참조 모듈 |
| --- | --- |
| `cogs/parties.py` | `cogs.archived_goods`, `cogs.election_candidates`, `cogs.election_voting`, `cogs.official_commands`, `main` |
| `util/parties.py` | `cogs.official_commands`, `cogs.parties`, `util.election_candidates`, `util.election_sandbox` |
| `cogs/government_staffing.py` | `main` |
| `util/government_staffing.py` | `cogs.government_staffing`, `util.national_history` |
| `cogs/election_advertising.py` | `cogs.election_runtime`, `main` |
| `util/election_advertising.py` | `cogs.election_advertising`, `cogs.election_runtime` |
| `cogs/election_law.py` | `main` |
| `util/election_law.py` | `cogs.election_law`, `util.election_law_enforcement`, `util.election_law_views`, `util.election_rerun_views` |
| `util/election_law_views.py` | `cogs.election_law` |
| `util/election_law_enforcement.py` | `cogs.election_law` |
| `util/election_law_recovery.py` | `util.election_law_enforcement`, `util.election_rerun_views` |
| `util/election_salary.py` | `cogs.election_results` |
| `util/treasury.py` | `cogs.official_commands`, `util.chart_worker` |

## 수정 또는 공통 기능 분리 대상

우편 연결인 `cogs/archived_goods.py`에도 정당 요청 View 참조가 있다. 기존 우편·보유 상품 기록을 유지하면서 해당 전용 경로만 제거해야 한다.

| 파일 | 처리 방향 |
| --- | --- |
| `main.py` | 유지 기능을 보존하고 폐지 기관 참조 제거 |
| `cogs/official_commands.py` | 유지 기능을 보존하고 폐지 기관 참조 제거 |
| `util/db_setup.py` | 유지 기능을 보존하고 폐지 기관 참조 제거 |
| `cogs/citizens.py` | 유지 기능을 보존하고 폐지 기관 참조 제거 |
| `cogs/civic_services.py` | 유지 기능을 보존하고 폐지 기관 참조 제거 |
| `util/civic_runtime.py` | 시민/교통/예약 제재 유지; 법률 스레드 스키마는 보관 전용으로 분리 |
| `cogs/economy.py` | 유지 기능을 보존하고 폐지 기관 참조 제거 |
| `util/economy.py` | 경제 원장·mint/sink 유지; 정당 계좌 쓰기 경로 제거; 거주지 공통 기능 분리 |
| `util/config_discovery.py` | 유지 기능을 보존하고 폐지 기관 참조 제거 |
| `cogs/nation.py` | 유지 기능을 보존하고 폐지 기관 참조 제거 |
| `util/nation.py` | 유지 기능을 보존하고 폐지 기관 참조 제거 |
| `util/national_history.py` | 과거 역사 보존; 공직 채용 수집 제거; 새 대통령/혁명 확정 사건 연결 |
| `cogs/election_candidates.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `util/election_candidates.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `util/election_schedule.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `cogs/election_runtime.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `util/election_runtime.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `util/election_permissions.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `cogs/election_voting.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `util/election_voting.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `util/election_vote_views.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `cogs/election_results.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `util/election_results.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `util/election_rerun_views.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `cogs/election_public_records.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `util/election_public_records.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `cogs/election_debate.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `util/election_debate.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `orbit/debate.py` | 유지 기능을 보존하고 폐지 기관 참조 제거 |
| `ElectionTest.py` | 유지 기능을 보존하고 폐지 기관 참조 제거 |
| `util/election_sandbox.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `cogs/election_test.py` | 새 단일 대통령 프로토콜로 개편; 구 운영 데이터 직접 재해석 금지 |
| `util/history_sandbox.py` | 유지 기능을 보존하고 폐지 기관 참조 제거 |

추가 공통 연결: `util/election_residence.py`는 `util/economy.py`와 `util/transport.py`가 사용하므로 삭제 대상이 아니다. 공통 거주지 이력으로 이동한 뒤 이름과 참조를 함께 정리한다.

## 현재 시작 경로와 전용 UI/작업자

`main.py`의 load_services에서 정당, 선거 후보/일정/투표/결과/광고/토론/선거법/공개기록, 공직 채용을 직접 로드한다. `orbit/bot.py`는 `orbit/debate.py`를 별도로 연결한다. 선거 토론의 공통 음성/TTS 경로는 재사용한다.

| 전용 Cog | View/Modal 선언 | 반복 작업/리스너 선언 |
| --- | --- | --- |
| `cogs/election_advertising.py` | `CampaignProfileModal`, `VoiceAdModal`, `VoiceAdConfirmation`, `CampaignAdView` | `on_message`, `worker`, `boundary_worker` |
| `cogs/election_candidates.py` | `CandidateConsent`, `CandidateModal`, `RunningMateSelect`, `WithdrawConfirmation`, `ElectionInbox` | `on_member_update`, `on_member_remove`, `worker` |
| `cogs/election_debate.py` | `DebatePlanModal`, `DebateSpeechModal`, `DebateView` | `worker` |
| `cogs/election_law.py` |  | `worker` |
| `cogs/election_public_records.py` |  | `worker` |
| `cogs/election_results.py` | `ByElectionModal`, `RunoffScheduleModal`, `ResultManagement`, `ResignConfirmation` | `on_member_remove`, `on_member_update`, `worker` |
| `cogs/election_runtime.py` | `ElectionScheduleModal`, `VotingExtensionModal`, `ElectionReviewView` | `worker` |
| `cogs/election_test.py` | `CandidateModal`, `RequestView`, `VoteConfirmation`, `BallotView`, `ElectionPracticeView` | `on_ready` |
| `cogs/election_voting.py` |  | `worker`, `boundary_worker` |
| `cogs/government_staffing.py` | `StaffingModal`, `RecruitmentView`, `ApplicationView`, `ApplicationList`, `StaffingHome` | `worker` |
| `cogs/parties.py` | `PartyRequestView`, `FounderSelect`, `FoundingModal`, `TransferSelect`, `IntroductionModal`, `PartyDashboard`, `PartyMailbox` | `worker` |

각 메서드의 정확한 줄 번호와 데코레이터·공통 util 내 UI 선언은 백업의 dependencies.json에 저장한다. 동적 참조와 데이터 기반 custom_id 전체를 정적 AST만으로 완전하게 증명하지는 않는다.

## 명령어 정리 대상

- `/정당` 전체, `/정부` 전체, `/국회`, `/법률`의 입법 기능, `/왕실`, `/시위`, 중앙 경제 관리 명령을 폐지 대상으로 기록한다. 미구현 그룹은 새로 만들지 않는다.
- `/선거`는 단일 대통령 선거로 개편한다. 세 선거 유형 인자, 러닝메이트/정당/지역구, 투표 변경, 결선, 급여·선거법 심사 UI는 새 명세와 충돌한다.
- 관리자 `/제재`, `/청소`, 민원/신고, 시민·계좌·송금·지원금·출석·주식·국영 상점·지역·교통·뉴스·역사, ORBIT 음성 기능은 보존한다.
- 새로운 직업 슬래시 명령은 명세에 없으므로 임의 등록하지 않는다.

## 공개 설정의 역할·채널 검토 목록

다음은 현재 config.json에 존재하는 정치 관련 키다. 실제 Discord 자원을 삭제하는 목록이 아니다. 대통령 역할·투표소·토론회·선거 로그는 재사용하고, 정당·광고·폐지 직책의 설정과 discovery 규칙은 3단계에서 함께 제거한다.

| 설정 키 | 현재 공개 ID |
| --- | --- |
| `ELECTION_BALLOT_CHANNEL_ID` | `1579810832399728671` |
| `ELECTION_CAMPAIGN_CHANNEL_ID` | `` |
| `ELECTION_ADVERTISING_CATEGORY_ID` | `1579810696508739735` |
| `ELECTION_DEBATE_VOICE_CHANNEL_ID` | `1579825063010639904` |
| `ELECTION_PARTY_CANDIDATES_CHANNEL_ID` | `1579810391318470700` |
| `ELECTION_LOG_CHANNEL_ID` | `1579825436131725392` |
| `ELECTION_PRESIDENT_ROLE_ID` | `` |
| `ELECTION_VICE_PRESIDENT_ROLE_ID` | `` |
| `ELECTION_SPEAKER_ROLE_ID` | `` |
| `ELECTION_DEPUTY_SPEAKER_ROLE_ID` | `` |
| `ELECTION_GOVERNOR_ROLE_1_ID` | `` |
| `ELECTION_GOVERNOR_ROLE_2_ID` | `` |
| `ELECTION_GOVERNOR_ROLE_3_ID` | `` |
| `ELECTION_GOVERNOR_ROLE_4_ID` | `` |
| `ELECTION_GOVERNOR_ROLE_5_ID` | `` |
| `ELECTION_GOVERNOR_ROLE_6_ID` | `` |
| `ELECTION_GOVERNOR_ROLE_7_ID` | `` |
| `ELECTION_GOVERNOR_ROLE_8_ID` | `` |
| `ELECTION_GOVERNOR_ROLE_9_ID` | `` |
| `ELECTION_GOVERNOR_ROLE_10_ID` | `` |
| `CIVIL_SERVANT_ROLE_ID` | `` |
| `LEGISLATOR_ROLE_ID` | `` |
| `LOCAL_CIVIL_SERVANT_ROLE_ID` | `` |

기능별 설정: `config/government.json` 폐지, `config/elections.json`은 단일 대통령 일정·등록금·토론 설정만 남기도록 개편, `config/laws.json`의 입법 스레드 자동 연결 제거. `config/discovery.json`의 폐지 역할/채널 탐색·생성 규칙도 제거해야 한다. root config.json만 정리하면 ORBIT의 공통 자동 탐색이 이를 다시 만들 수 있다.

## DB 구조와 충돌

현재 DB의 열 단위 목록·행 지문·정치 원장 목록은 로컬 백업 report.json에 보관한다. 시민 데이터 원문은 문서에 싣지 않는다.

- `parties`, `party_members`, `bills`, `bill_votes`, `protests`, `protest_members`, `officials`, 구 `elections/candidates/votes/election_results`, `government_inventory`, `government_purchases`는 실행 분리 후 보관 대상으로 둔다.
- `laws`, `law_threads`는 헌법 규칙 패널과 구별한다. `rules`와 기존 규칙 페이지 버튼은 유지한다.
- 구 `treasury`는 이미 소각/신규 발행 전환 이력이 있으므로 공통 원장까지 삭제하지 않는다. 남은 관리 UI/직접 쓰기 경로를 제거하고 과거 거래는 유지한다.
- 신·구 선거의 투표 변경 허용, 정당·러닝메이트, 결선, 직책 급여 정책이 충돌한다. 새 `nexus_president_*` 테이블에서만 새 정책을 실행하고 구 원장은 읽기 보관한다.
- 과거 `util/nation.py`는 구 혁명 성공 기록을 공화국 표시와 연결한다. 새 혁명 확정 원장과 국가 역사/서버 표시 동기화를 연결하되 구 기록을 재실행하지 않는다.

## 유지할 주요 공통 모듈

`util/economy.py`, `util/public_finance.py`, `util/moderation.py`, `util/db_utils.py`, `util/civic_runtime.py`의 시민 서비스 부분, `util/residence_registration.py`, `util/transport.py`, `util/stock_market.py`, `util/state_shop_*`, `util/national_calendar.py`, `util/national_history.py`의 역사 원장·대기열, `orbit/engine.py`와 음성 믹서/개인 설정/통계는 재사용한다.

이번 조사와 준비는 운영 Cog 제거, 신규 직업 게임 구현, 새 선거/혁명 기능 완성을 의미하지 않는다.
