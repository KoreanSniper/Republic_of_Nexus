# Nexus 작업 지침

- 안내는 한국어로 한다.
- secret, env 등 비밀스러운 이름의 파일은 사용자에게 질문한 뒤 접근한다.
- 토큰 등 비밀 값만 환경변수·.env에 둔다. 루트 config.json은 includes 목록이며 공개 설정은 config/channels.json·roles.json·nation.json·server.json·tickets.json·paths.json으로 나뉜다. Nex 가격·보상·자동제재 벌금은 config/nex.json을 사용한다. util.public_config 및 util.config_values를 통해 읽고 기존 분할 파일에 저장한다.
- 필요한 설계를 질문했다면 답변할 시간을 약 10분 제공한다. 필수 답변 없이 임의로 정책을 결정하지 않는다.
- 변경 후 기본 구문 검사·모듈 및 공식 명령어 로딩·변경 관련 핵심 동작 검증을 수행한다. 과거의 검증 생략 요청은 최신 검증 요청으로 대체되었다.
- 검증은 임시 DB·가짜 Discord 객체를 사용한다. 실제 DB의 재산을 변경하거나 실제 Discord 제재·송금·메시지를 실행하지 않는다.
- 모든 함수·메서드에 한국어 docstring을 작성한다.
- 공식 명령어는 docs/COMMAND_SPEC.md를 따른다. 임의로 명령어·미확정 대시보드를 추가하지 않는다.
- 임베드 변경은 C:/Coding/TOOL/discord-message-studio/AGENTS.md와 README.md를 읽고 도구를 사용한다. 현재 시작 파일은 start.cmd이고 기본 주소는 http://127.0.0.1:4317/ 이다.
- computer_use로 테스트 사이트에 메시지 구성 코드만 입력하여 미리보기·레이아웃을 확인한다. 토큰이나 실제 개인정보를 입력하지 않는다. 시뮬레이션과 실제 Discord 콜백 검증을 구분한다.
- 검증 결과와 미확인 항목을 docs/TODO.md에 사실대로 기록한다.
