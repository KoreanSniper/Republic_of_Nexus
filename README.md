> 2026-12-10 생활·직업 게임 개편 코드를 작성했습니다. 정당·정부·복수 선거·선거법 심사·공직 급여·국고 관리는 실행 구조에서 분리하고 개인 대통령 선거·가상 혁명·다섯 직업 게임으로 연결했습니다. **광고는 후속 요청에 따라 유지합니다.** 이번 변경은 사용자 요청으로 테스트·실행·Studio 확인을 하지 않았습니다. 사용법·개발용 설정·미확인 범위는 [생활 게임 안내](docs/LIFE_GAMES.md)를 먼저 확인하세요.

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

- 시민·지역 정보, Nex 계좌·송금·지원금, 채팅 관리·제재 및 감옥, 이동, 뉴스·민원·신고
- 독립 `/직업 선택·변경·정보·시작·재개·성장`: 사무직·노가다·농업직·기술직·관리직. `/직업 시작`은 활성 직업의 게임을 바로 표시하며 시민 대시보드와 분리되어 있습니다.
- 개인 대통령 선거·가상 혁명·국가 역사·ORBIT 연동 토론
- 일반 공익광고·시민 메시지 기반 후보 광고·선불 유료 음성 광고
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

독립 주식 테스트는 운영 Nexus 종료 후 `python StockTest.py --load-env`로 실행합니다. 운영 데이터와 분리된 전용 채널 버튼을 사용하며 운영 명령을 동기화하지 않습니다. 설정·격리·직접 확인 순서는 [독립 주식시장 안내](docs/STOCKS.md)를 참고하세요.

관리자 전용 [서버 정보 자동 보고서](docs/SERVER_INFORMATION.md)는 `SERVER_INFORMATION_CHANNEL_ID` 채널의 기존 메시지를 갱신합니다. 긴 역할/채널 트리는 Discord 제한에 맞춰 자동 분할합니다.

시민 [이미지 프로필](docs/PROFILES.md)은 `/프로필 보기·설정·초기화`와 사용자 우클릭 앱 메뉴로 이용하는 독립 PNG 카드입니다. 공개 항목과 보유 칭호·수집품·디자인을 편집하며, 금융 정보는 기본 비공개입니다. 동봉 글꼴과 `fonttools` 의존성을 추가했습니다. 이번 구현의 실행·테스트·이미지 검증은 사용자 요청에 따라 하지 않았습니다.

인벤토리·업적·지역 퀘스트는 [콘텐츠 안내](docs/CONTENT_SYSTEMS.md), 우클릭 Embed/Button/Select Menu 제작은 [메시지 제작 안내](docs/MESSAGE_BUILDER.md)를 참고하세요. 지역 퀘스트는 [포럼 안내](docs/QUEST_FORUMS.md)의 포럼 10개를 생성해 config.json에 ID를 저장했습니다. 목표·보상과 제작 제한은 각각 config/content.json, config/message_builder.json에 분리했습니다. 메인 봇 실행·테스트·Studio 검증은 요청에 따라 하지 않았습니다.
# 공통 운영과 시민 XP

`/봇정보`, `/시스템상태`를 사용할 수 있습니다. 서버 소유자는 시스템 상태에서 수동 백업·복원 예약·유지보수를 관리합니다. 복원 예약 후에는 두 봇을 종료하고 `python SystemManage.py restore-pending --confirm`을 실행하세요. 정기 백업 주기·보관 개수는 `config/system.json`에서 바꿉니다. 상세 사용법은 [SYSTEM_OPERATIONS.md](docs/SYSTEM_OPERATIONS.md)에 있습니다.

출석·일하기 완료·퀘스트 완료로 시민 XP를 얻으며 프로필 이미지와 시민 대시보드에서 레벨과 XP 바를 볼 수 있습니다. 지급량·레벨 기준은 `config/xp.json`, 설명은 [XP.md](docs/XP.md)를 참고하세요.

## 설정 파일 분리

가격·보상·자동제재 벌금은 `config/nex.json`, 채널은 `config/channels.json`, 역할은 `config/roles.json`, 국가 설정은 `config/nation.json`에서 수정합니다. 루트 `config.json`은 파일 목록을 연결합니다. 기존 설정값과 원문 백업은 보존했습니다. 자세한 변경 위치·예시·적용 시점은 [설정 관리](docs/CONFIGURATION.md)를 참고하세요. 수정 후 두 봇을 재시작하면 모든 기능에 확실히 반영됩니다.

