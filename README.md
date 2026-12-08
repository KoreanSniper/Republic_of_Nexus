> 선거 5단계 비밀투표 코드를 연결했습니다. 사용자 요청에 따라 5단계 이후의 검사·Studio 확인은 10단계에 일괄 수행하며, 현재 검증 완료로 간주하지 않습니다. [비밀투표 명세](docs/ELECTION_VOTING.md) 참고.

> 2026-12-08: 국고를 폐지하고 공공 수입 소각·지출/환급 신규 발행으로 전환했습니다. 기존 원장은 보존합니다. 선거는 [전체 명세](docs/ELECTIONS.md) 중 1단계 일정·2단계 [정당 운영](docs/PARTIES.md)·3단계 [후보 등록/공약](docs/ELECTION_CANDIDATES.md)·4단계 [자동 일정/권한/공지](docs/ELECTION_RUNTIME.md)까지 구현했습니다. 실제 투표·개표·급여는 아직 준비 중입니다.

# Republic of Nexus

Nexus 공화국의 단일 서버용 Discord 봇과 독립 음성 서비스 봇 ORBIT 프로젝트입니다.

## 실행

Python과 의존성을 준비한 뒤 Windows에서 `start.bat`을 실행하면 통합 GUI 런처가 열립니다. Nexus와 ORBIT을 함께 또는 따로 시작할 수 있습니다. 음성 기능에는 FFmpeg도 필요합니다.

GUI 없이 콘솔에서 두 봇을 함께 실행하려면 `python Start.py`를 사용하세요. 프로젝트 가상환경이 있으면 자동으로 사용하며, 로그에는 봇 이름이 표시됩니다. Ctrl+C로 두 봇을 함께 종료합니다. 두 봇은 별도 프로세스이므로 한쪽 오류가 다른 쪽을 종료시키지 않습니다. 기존 `start.bat`은 GUI 실행용으로 유지합니다.

### 다운로드·업데이트 후 자동 시작

`python Starter.py`는 처음에 GitHub 저장소를 다운로드하고, 이후 매번 `git pull --ff-only origin main`으로 갱신한 뒤 `Start.py`를 실행합니다. Git과 Python이 먼저 설치되어 있어야 합니다. 가상환경과 두 봇의 모듈은 자동으로 준비하며, 의존성 파일이 변경되면 다시 설치합니다. FFmpeg는 별도로 설치하거나 공개 설정에서 경로를 지정해야 합니다.

`Starter.py` 하나만 빈 폴더에 놓으면 그 아래 `Republic_of_Nexus` 폴더에 내려받습니다. 기존 Git 체크아웃 안에 있으면 해당 저장소를 사용합니다. 토큰과 공개 설정은 실제 프로젝트 폴더에서 준비하세요. Starter 자체는 비밀 파일을 열거나 수정하지 않으며, 시작된 봇은 기존 방식으로 토큰을 불러옵니다.

공개 설정(`config.json`, `config/*.json`)은 업데이트 전에 검증된 백업을 만들고, 갱신 후 서버에서 바꾼 값은 유지하면서 원격의 새 키와 변경하지 않은 기본값을 병합합니다. 상품·키워드 목록은 고유 ID별로 병합합니다. 실패·중단 후에도 복구 저널로 설정을 복원하며 `.env`·`data/`는 건드리지 않습니다. 상세 정책과 기존 실행기 교체 방법은 [Starter 설정 보존](docs/STARTER_UPDATE.md)을 참고하세요.

다른 코드 수정과의 충돌·스테이징된 변경·브랜치 분기 때문에 갱신할 수 없으면 **봇을 실행하지 않고 중단**합니다. 자동 stash·reset은 하지 않습니다. 업데이트 없이 시작하려면 `Start.py`를 사용하세요. 이미 실행 중인 봇을 먼저 종료한 뒤 Starter를 실행하세요.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-orbit.txt
```

토큰은 로컬 `.env` 또는 환경변수의 `NEXUS_BOT_TOKEN`, `ORBIT_BOT_TOKEN`으로 설정합니다. `.env`는 저장소에 포함하지 않습니다.

## 설정

겨울 역할 40개를 일괄 등록하려면 `python create_winter_roles.py`를 실행합니다. Nexus 봇 토큰과 `NEXUS_GUILD_ID`를 사용하여 `(이모지)ㅣ(역할명)` 형식 및 지정 색상으로 등록하고, 지역·이름·색상·역할 ID를 각 건마다 출력한 뒤 전체 JSON 목록도 출력합니다. 완료 후 접속을 종료하며 본체·경제 기능은 시작하지 않습니다. 역할 관리 권한과 봇 역할보다 낮은 위치가 필요합니다. 동일 이름의 기존 역할은 ID를 유지하고 색상만 맞추며, 같은 이름이 여러 개면 중단합니다. 상점 설정·가격·사용자 역할 부여는 자동 변경하지 않습니다.

- `config.json`: 서버·채널·역할 ID 및 공개 실행 설정
- `config/discovery.json`: 시작 시 채널·역할 탐색 및 없는 채널 생성 규칙
- `config/state_shops.json`: 국영 상점의 고정 역할 상품 9개와 지역별 한정 상품 4개 설정

공개 설정은 이 저장소에 포함되어 있으므로 다른 서버에서 실행할 때에는 해당 서버에 맞게 수정해야 합니다. 자동 설정은 빈 ID만 채우며, 대상 카테고리가 명확한 경우 없는 채널을 생성하고 부모 권한에 동기화합니다. 기존 ID의 불일치는 런처 로그와 로컬 점검 보고서로 안내합니다.

## 기능과 문서

- 시민·지역 정보, Nex 계좌·국고, 채팅 관리·제재 및 감옥, 이동, 뉴스·행정 서비스
- [출석·복구·중단 보상](docs/ATTENDANCE.md): `/출석체크`·`/출첵`·`/출석복구`, KST 날짜·소수 보상 적립·하루 전체 중단 보정
- [가상 탈옥·재검거](docs/PRISON_ESCAPE.md): 감옥의 빨간 버튼·1시간 쿨타임·형기 정지·시간별 재검거·국가 뉴스
- 국영 지역 상점의 역할 상품 구매·결제·역할 지급·실패 복구
- ORBIT 음악·TTS·라디오·임시 음성방 등 음성 서비스

자세한 구현 및 검증 범위는 [개발 TODO](docs/TODO.md), [공식 명령어](docs/COMMAND_SPEC.md), [자동 설정 안내](docs/CONFIG_DISCOVERY.md), [국영 상점](docs/STATE_SHOPS.md), [구매·지급 처리](docs/STATE_SHOP_PURCHASES.md), [검증 기록](docs/VALIDATION.md)을 확인하세요.

이전 시민 상점은 [ZIP 보관본](archives/legacy-shops-20261206-205522.zip)으로 남겨두었습니다. 현재 실행부에서는 국영 상점으로 전환되어 있습니다.

## 데이터와 검사

실행 DB·로그·가상환경·개인 Discord 검증 캡처는 포함하지 않습니다. 기존 운영 데이터를 가져오려면 별도로 보관한 DB가 필요합니다.

테스트는 실제 서버 변경 없이 임시 DB와 가짜 Discord 객체를 사용합니다. 예시:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_config_discovery.py
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_state_shop_purchase.py
```

선거 6단계 개표·결선·임기 코드와 역할 설정은 [ELECTION_RESULTS.md](docs/ELECTION_RESULTS.md)를 참고하세요. 5단계 이후 검사는 사용자 요청대로 10단계에 함께 수행합니다.

선거 7단계 공직자 급여와 오프라인 정산은 [ELECTION_SALARY.md](docs/ELECTION_SALARY.md)를 참고하세요. 검사는 10단계에 수행합니다.

선거 8단계 홍보·광고와 AD 폴더 입력은 [ELECTION_ADVERTISING.md](docs/ELECTION_ADVERTISING.md)를 참고하세요. 검사는 10단계에 수행합니다.

선거 9단계 같은 음성채널 토론과 ORBIT 독립 TTS 연동은 [ELECTION_DEBATE.md](docs/ELECTION_DEBATE.md)를 참고하세요. 검사는 10단계에 수행합니다.
