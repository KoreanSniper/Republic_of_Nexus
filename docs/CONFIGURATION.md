# 설정 파일 관리

2026-12-12부터 루트 `config.json`은 공개 설정 파일 목록인 `includes`를 보관한다. `.env`에는 기존처럼 토큰만 보관한다. 이번 이전은 공개 JSON만 대상으로 했으며 원문은 `backup/config-split/`에 보관했다. 운영 DB나 토큰 파일은 열거나 변경하지 않았다.

| 파일 | 변경할 내용 |
| --- | --- |
| `config/nex.json` | 지원금·출석·일하기 보상·출석 복구비·자동제재 벌금·교통 요금·역할 기본 가격·선거/혁명/광고 비용·원격 퀘스트 열람비·주식 가격 기준/수수료/금액 한도·공휴일 할인율 |
| `config/channels.json` | 채널·카테고리 ID, 지역별 채널 ID |
| `config/roles.json` | 시민·수감자·이동·탈옥수·지역·관리자 역할 ID |
| `config/nation.json` | 국가 이름·공화국 차수·서버 설명/통계 이름 서식 |
| `config/server.json` | 서버 ID·버전·자동 설정 활성 여부 |
| `config/tickets.json` | 민원·신고 선택 목록 |
| `config/paths.json` | 파일·폴더·실행 파일·DB·기능별 설정 경로 |
| `config/server_layout.json` | 실제 서버의 채널·카테고리·역할·권한을 읽어 저장한 스냅샷 |

기존 `stocks.json`, `transport_rates.json`, `state_shops.json`, `elections.json`, `content.json`, `holidays.json`은 기능의 구조·상품 이름/역할·일정·조건 등을 계속 관리한다. 금액 자리의 `{"$nex":"설정.경로"}`는 `nex.json`의 값을 읽는 참조다. 가격 변경은 참조를 지우는 대신 중앙 파일에서 한다. 새 상품에도 같은 참조를 연결할 수 있으며, 중앙 파일에는 숫자 또는 주식용 십진 문자열만 넣는다. 주식 가격은 기존처럼 `"100"`, `"10.5"` 등 문자열을 사용한다. 일반 Nex 금액은 소수 없는 JSON 정수다.

## 자주 바꾸는 금액

| `nex.json` 경로 | 의미 |
| --- | --- |
| `accounts.daily_amount` | 평일 일일 지원금 |
| `accounts.initial_balance` | 신규 계좌 초기 금액 |
| `holidays.daily_allowance` | 공휴일 일일 지원금 |
| `attendance.base_reward`, `attendance.holiday_base_reward` | 출석 기본 보상 |
| `attendance.streak_bonus_tenths` | 연속 출석 1일당 추가 보상, 1이면 0.1 Nex |
| `attendance.repair_cost_per_day` | 출석 복구 1일 가격 |
| `work.reward` | 새 일하기 작업의 완료 보상 |
| `random_boxes.grades` | 일반·고급·희귀·스페셜 랜덤박스의 등급별 `min`/`max` 보상 |
| `content.remote_view_price` | 주간 퀘스트 원격 열람권 |
| `transport_rates.transportation.택시.base_price` | 택시 기본 요금 |
| `transport_rates.transportation.택시.price_per_100km` | 택시 100km당 요금 |
| `state_shops.fixed_products.fixed-01.price` | 해당 고정 역할 상품의 기본 가격 |
| `state_shops.monthly_products` | 기간·지역·상품 ID별 한정 역할 기본 가격 |
| `elections.registration_fee` | 새 선거의 후보 등록비 |
| `elections.advertising.voice_price_per_hour` | 음성 광고 시간당 가격 |
| `stocks.fee_bps` | 주식 매수·매도 수수료, 50이면 0.5% |

이름·보유 상태·기존 가격 이력·시민 잔액은 설정 변경으로 초기화하지 않는다. 이벤트에서 관리자가 직접 입력하는 개별 보상이나 `/제재 벌금` 명령의 입력 금액은 해당 요청의 값이므로 중앙 기본 가격과 구분한다.

## 자동제재 벌금

`automatic_fines.spam`의 `1`~`5`는 최근 24시간 위반 횟수에 따른 벌금이다. `5`는 5회 이상에 적용한다. 현재 값은 모두 **0**이며 기존 경고·삭제·타임아웃 기준은 유지한다. 예를 들어 `"2": 50`으로 바꾸면 두 번째 도배 적발에 50 Nex의 벌금이 추가된다. 삭제 전용 예외 채널에는 벌금을 부과하지 않는다.

금지어는 `automatic_fines.banned_words.default`가 공통 벌금이다. `by_rule`에 `"규칙ID": 금액`을 넣으면 해당 규칙의 추가 금액을 설정할 수 있다. 여러 금지어가 동시에 적발되면 기본값과 해당 규칙 값의 **최대 한 건**만 부과한다. 검토 전용 규칙에는 자동 벌금을 부과하지 않는다. 구 DB의 금지어 `fine` 값 대신 이 파일을 기준으로 하며, 기본값 0에서는 자동 벌금을 부과하지 않는다.

자동 벌금은 기존 벌금과 동일하게 가능한 금액을 먼저 납부 처리하고 부족분은 미납 기록으로 남긴다. 처벌 기록·운영 로그·미납 납부 버튼·기존 감형 취소 경로에 연결된다. 경고/타임아웃 기록과 벌금 기록은 서로 연결된 별도 제재이며 벌금을 취소하려면 벌금 번호를 선택한다. 같은 감지 건을 재처리해도 벌금을 중복 부과하지 않는다. DM 실패는 로그에 남으며 벌금 자체를 재부과하지 않는다.

## 적용 시점과 호환성

### 현재 서버 설정 수집

```powershell
.\.venv\Scripts\python.exe ExportServerSettings.py --load-env
```

현재 설정을 `config/server_layout.json`에 저장한다. 실행 시 기존 환경변수의 토큰을 우선 사용하고, `--load-env`를 명시한 경우에만 기존 `.env`의 NEXUS_BOT_TOKEN을 읽는다. 토큰은 출력하거나 결과 파일에 넣지 않는다.

역할별 기본 권한과 채널/카테고리의 역할·개인별 권한 덮어쓰기(허용/거부 비트 및 이름), 카테고리 연결·권한 동기화 여부, 위치·주제·음성 설정·포럼 설정 등의 API 응답을 보존한다. 라이브러리에 없는 채널 종류와 새 권한 비트도 원본 값으로 남긴다. 메시지·회원 목록·스레드 목록·개별 사용자의 최종 유효 권한은 수집하지 않는다.

이 파일은 자동 탐색용 `channels.json`과 별도인 **저장본**이며 루트 includes에는 연결하지 않는다. 파일을 편집해도 Discord 서버에 반영하지 않는다. Gateway 연결·명령 동기화·역할/채널 변경·운영 DB 접근 없이 GET 요청만 사용하므로 운영 봇을 종료할 필요가 없다. 다시 수집하면 직전 저장본은 `backup/server-layout/`에 보관하고 수집 완료 후 현재 파일을 원자적으로 교체한다.

2026-12-12 사용자 허용 토큰으로 실제 수집을 완료했다. 역할 90개·카테고리 16개·카테고리를 제외한 채널 120개를 저장했다. 별도로 가짜 응답의 권한/알 수 없는 채널 보존 및 이전 파일 백업 2개를 짧게 확인했다.

### 지역 공지 채널 작성 권한

```powershell
.\.venv\Scripts\python.exe SetRegionalChannelPermissions.py --load-env --apply
```

설정된 10개 지역의 지역뉴스·같은 카테고리의 지역소개·퀘스트게시판 총 30개 채널에서 `@everyone`의 `send_messages`만 거부한다. 포럼에서는 새 게시물 작성 권한이다. 다른 권한 비트·다른 역할/개인의 덮어쓰기·기존 스레드 답글 권한은 유지한다. 개별 채널 권한을 변경하므로 카테고리와 동기화가 해제될 수 있다. 역할에 별도로 허용된 작성 권한이나 관리자 권한은 제거하지 않는다.

`--apply`를 생략하면 현재 대상만 조회한다. 변경 전 권한 및 채널별 완료 결과는 `backup/channel-permissions/`에 저장한다. 적용 후 API로 실제 권한을 확인하고 `config/server_layout.json`을 갱신한다. 2026-12-12 사용자 요청으로 30개 채널 적용과 조회 확인을 완료했다.

### 설정 반영

모든 설정을 확실히 반영하려면 두 봇을 재시작한다. 상점·원격 열람·새 일하기·자동 벌금 등은 다음 조회/요청에서 금액을 읽으며 교통 요금은 다음 주기적 설정 반영 때 적용한다. 주식 엔진 등 시작 시 보관하는 설정은 재시작이 필요하다.

이미 시작한 일하기는 시작 당시 보상을 유지하고, 이전 작업에는 기존 100 Nex를 보존한다. 이미 생성된 이동·결제 견적·출석 복구 확인·지원금 대기 원장·날짜별 공휴일 혜택·진행 선거는 각 기능의 기존 스냅샷 정책을 유지한다. 변경된 금액을 과거 거래에 소급하여 다시 징수하거나 지급하지 않는다.

자동 채널 탐색과 공화국 변경은 해당 키가 속한 분할 파일에 저장한다. 구 단일 `config.json`도 계속 읽으며 Starter의 이전 방식 병합으로 루트에 남은 공개 키는 로컬 변경으로 우선 보존한다. 포함 파일끼리의 키 중복, 순환 참조, 프로젝트 외부/비밀 이름의 포함 경로는 오류로 차단한다. Starter는 기존처럼 `config/*.json` 전체를 로컬 설정 보호 대상으로 처리한다.

임시 설정·메모리 DB에서 ID 보존/원래 파일 저장, 잘못된 참조 차단, 작업 보상 보존, 자동 벌금의 일부 납부/미납/중복 방지를 확인했다. 새 핵심 확인 5개 및 기존 일하기 7개가 통과했다. 승인받은 앱 내 브라우저 Studio에서 자동 벌금 안내와 납부 버튼의 모바일 배치를 짧게 확인했다. 실제 서버 제재·DM·송금은 실행하지 않았다.

## 관리자 통합 로그 (2026-12-16)

`config/logs.json`에서 메시지 본문 보관 기간(`message_content_retention_days`, 기본 30일), 최대 길이(`message_content_max_chars`, 기본 1000자), 개발 로그 회전 크기·개수를 설정한다. 로그 메타데이터는 영구 보존한다. 기존 MESSAGE_LOG_CHANNEL_ID·COMMAND_LOG_CHANNEL_ID·PUNISHMENT_CHANNEL_ID는 보관 설정만 남고 자동 전송에 사용하지 않는다. 로그 조회는 관리자 전용 `/로그`를 사용한다. 상세 정책은 [LOGS.md](LOGS.md)를 따른다.
