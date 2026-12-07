# Republic of Nexus

Nexus 공화국의 단일 서버용 Discord 봇과 독립 음성 서비스 봇 ORBIT 프로젝트입니다.

## 실행

Python과 의존성을 준비한 뒤 Windows에서 `start.bat`을 실행하면 통합 GUI 런처가 열립니다. Nexus와 ORBIT을 함께 또는 따로 시작할 수 있습니다. 음성 기능에는 FFmpeg도 필요합니다.

GUI 없이 콘솔에서 두 봇을 함께 실행하려면 `python Start.py`를 사용하세요. 프로젝트 가상환경이 있으면 자동으로 사용하며, 로그에는 봇 이름이 표시됩니다. Ctrl+C로 두 봇을 함께 종료합니다. 두 봇은 별도 프로세스이므로 한쪽 오류가 다른 쪽을 종료시키지 않습니다. 기존 `start.bat`은 GUI 실행용으로 유지합니다.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-orbit.txt
```

토큰은 로컬 `.env` 또는 환경변수의 `NEXUS_BOT_TOKEN`, `ORBIT_BOT_TOKEN`으로 설정합니다. `.env`는 저장소에 포함하지 않습니다.

## 설정

- `config.json`: 서버·채널·역할 ID 및 공개 실행 설정
- `config/discovery.json`: 시작 시 채널·역할 탐색 및 없는 채널 생성 규칙
- `config/state_shops.json`: 국영 상점의 고정 역할 상품 9개와 지역별 한정 상품 4개 설정

공개 설정은 이 저장소에 포함되어 있으므로 다른 서버에서 실행할 때에는 해당 서버에 맞게 수정해야 합니다. 자동 설정은 빈 ID만 채우며, 대상 카테고리가 명확한 경우 없는 채널을 생성하고 부모 권한에 동기화합니다. 기존 ID의 불일치는 런처 로그와 로컬 점검 보고서로 안내합니다.

## 기능과 문서

- 시민·지역 정보, Nex 계좌·국고, 채팅 관리·제재 및 감옥, 이동, 뉴스·행정 서비스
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
