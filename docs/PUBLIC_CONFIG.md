# 공개 설정과 토큰 분리

2026-12-05 사용자 승인으로 기존 공개 설정 55개를 루트 `config.json`으로 이전하고 `.env`에서 해당 줄을 제거했다. 토큰 값은 출력하지 않았다. `.env`와 환경변수에는 `NEXUS_BOT_TOKEN`, `ORBIT_BOT_TOKEN` 등 비밀 값만 둔다. 채널·역할·서버 ID와 BOT_VERSION은 `config.json`에서 수정한다. 이전 문서의 채널·역할 `.env` 예시는 현재 기준이 아니다.

ID는 따옴표로 감싼 문자열로 저장한다. 기존 `DEPARTMENT_ROLE_1_ID`, `LOCAL_NEWS_CHANNEL_1_ID`, `TERMINAL_CHANNEL_1_ID`, `ORBIT_TEMP_VOICE_CHANNEL_1_ID` 등의 이름을 유지한다. 빈 문자열인 채널은 해당 기능에서 비활성화하거나 필수 설정 오류로 안내한다. JSON에는 주석과 마지막 항목 뒤 쉼표를 사용할 수 없다.

Nexus와 ORBIT은 모두 공개 ID를 이 파일에서 읽는다. ORBIT의 음원·DB·실행 파일 등 경로도 루트 `config.json`으로 이전했다. 라디오는 실제 재생 음악을 공용 DB 목록에 자동 등록하고 테마·편성표 경로 설정은 제거했다. [파일·폴더 경로 안내](ASSET_PATHS.md)를 참고한다. 기존 DB를 초기화하지 않는다.

민원 접수에 입력할 항목:

```json
{
  "TICKET_CHANNEL_ID": "접수_패널_텍스트채널_ID",
  "TICKET_CATEGORY_ID": "접수채널_생성_카테고리_ID",
  "TICKET_ADMIN_ROLE_IDS": ["관리자역할_ID_1", "관리자역할_ID_2"],
  "NATION_NAME": "Nexus",
  "REPUBLIC_NUMBER": 1,
  "NATION_STATS_CHANNEL_ID": "국가설명_음성채널_ID",
  "NATION_DESCRIPTION_TEMPLATE": "{nation_name} 제{republic_number}공화국",
  "NATION_STATS_NAME_TEMPLATE": "{nation_name}제{republic_number}공화국 통계"
}
```

위 예시는 수정할 항목의 발췌다. 기존 `config.json` 전체를 예시로 덮어쓰지 않는다. `TICKET_TYPES`에는 사용자가 확정한 민원 9종·신고 10종이 이미 들어 있다. `NATION_NAME`에는 기본 국명만 입력하고 제N공화국은 자동으로 붙인다. 표시 템플릿에는 `{nation_name}`, `{republic_number}`를 사용할 수 있다.

일반 ID·역할·종류 변경은 해당 봇 재시작 후 적용한다. 국가 표시 설정은 매분 다시 읽는다. 혁명으로 증가한 차수는 DB가 기준이며, 오래된 JSON 차수를 수동으로 넣어도 DB의 활성 공화국 차수로 복구한다. 공개 설정 저장은 같은 디렉터리의 임시 파일을 원자적으로 교체하고 다른 공개 키는 보존한다. 토큰·비밀번호 성격의 키를 JSON에 추가하면 로더가 거부한다.
