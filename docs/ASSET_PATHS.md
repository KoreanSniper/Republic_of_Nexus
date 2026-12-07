# 파일·폴더 경로 설정

경로도 루트 `config.json`에서 수정한다. 기존 `config/orbit.json`의 경로 8개를 현재 값 그대로 이전했다. ORBIT은 이제 해당 예전 파일을 읽지 않는다. 기존 경로 파일을 삭제하거나 DB·미디어를 이동하지는 않았다. 이전에 루트에 직접 지정한 값이 있으면 덮어쓰지 않는다.

| 설정 키 | 용도 | 기본값 |
| --- | --- | --- |
| `ORBIT_ANTHEM_PATH` | 국가 MP3 파일 | `asset/orbit/anthem.mp3` |
| `ORBIT_RADIO_FOLDER` | 실제 재생한 음악의 공용 라디오 자동 보관 폴더 | `asset/orbit/radio` |
| `ORBIT_MEDIA_FOLDER` | 음악·TTS·효과음·라디오 뉴스 캐시 | `data/orbit/media` |
| `ORBIT_DATABASE_PATH` | ORBIT 전용 DB 파일 | `data/orbit/orbit.db` |
| `ORBIT_NEXUS_DATABASE_PATH` | 뉴스 수집용 Nexus DB (읽기 전용) | `data/nexus.db` |
| `ORBIT_FFMPEG_PATH` | FFmpeg 실행 파일 또는 PATH상의 이름 | `ffmpeg` |
| `ORBIT_FFPROBE_PATH` | FFprobe 실행 파일 또는 PATH상의 이름 | `ffprobe` |
| `CARD_FONT_REGULAR_PATH` | 환영·퇴장 카드 일반 한글 글꼴 | 빈 값이면 기존 자동 탐색 |
| `CARD_FONT_BOLD_PATH` | 환영·퇴장 카드 굵은 한글 글꼴 | 빈 값이면 기존 자동 탐색 |

실제 `config.json`의 해당 항목만 수정한다. 예시는 다음과 같으며 기존 설정 전체를 덮어쓰지 않는다.

```json
{
  "ORBIT_ANTHEM_PATH": "asset/anthem.mp3",
  "ORBIT_RADIO_FOLDER": "asset/orbit/radio",
  "ORBIT_FFMPEG_PATH": "C:/ffmpeg/bin/ffmpeg.exe",
  "ORBIT_FFPROBE_PATH": "C:/ffmpeg/bin/ffprobe.exe",
  "CARD_FONT_REGULAR_PATH": "C:/Windows/Fonts/malgun.ttf",
  "CARD_FONT_BOLD_PATH": "C:/Windows/Fonts/malgunbd.ttf"
}
```

상대 경로는 실행한 콘솔 위치가 아닌 Nexus 프로젝트 폴더를 기준으로 해석한다. 절대 경로도 지원한다. Windows 경로는 `/`를 사용하거나 `\\`로 이스케이프한다. FFmpeg·FFprobe는 `ffmpeg`, `ffprobe.exe` 같은 이름만 넣으면 PATH에서 찾으며 폴더 경로를 입력하면 프로젝트 기준으로 해석한다. 전체 경로를 넣을 때 JSON 문자열 안에 별도 큰따옴표를 한 겹 더 넣지 않는다.

라디오는 테마 기능을 제거했다. 개인 음악 레인에서 첫 PCM 프레임이 재생되면 음원을 `ORBIT_RADIO_FOLDER` 바로 아래 해시 이름으로 보관하고 DB 공용 목록에 등록한다. `ORBIT_RADIO_SCHEDULE_PATH`는 루트 설정에서 제거했으며 기존 편성 JSON은 더 이상 읽지 않는다. 기존 테마 폴더·편성 파일은 자동 삭제하거나 수입하지 않는다.

국가 MP3는 지정한 경로에 직접 준비한다. 라디오 음원은 실제 재생한 음악에서 자동 보관하며 임의의 외부 음원을 추가로 내려받지 않는다. DB나 미디어·공용 라디오 폴더를 바꾸는 경우 기존 파일도 함께 옮겨야 기존 참조를 유지할 수 있다. 이번 변경으로 운영 DB나 음원 파일을 이동하지 않았다.

변경 후 ORBIT 경로는 ORBIT 재시작, 카드 글꼴은 Nexus 재시작으로 적용한다. 글꼴 경로를 비워 두면 Windows 맑은 고딕·기존 대체 폴더 탐색을 유지한다. 지정한 글꼴이 잘못되면 기본 글꼴로 조용히 대체하지 않고 해당 설정 키를 오류에 표시한다. 토큰은 계속 환경변수·`.env`에 둔다.
## 영어 파일명 통일 (2026-12-07)

프로젝트 자원 파일은 아래 영어 경로를 사용한다. 파일 바이트는 변경하지 않았으며 SHA256으로 확인했다. config.json의 ORBIT_ANTHEM_PATH와 규칙·입퇴장 카드의 국장 참조, 테스트·문서 경로를 함께 갱신했다.

| 용도 | 파일 경로 |
| --- | --- |
| 국가 음원 | `asset/anthem.mp3` |
| 국기 | `asset/flag.png` |
| 국장 | `asset/coat_of_arms.png` |
| 왕실 문장 | `asset/royal_emblem.png` |
| 전체 지도 | `asset/map.png` |
| 지형도 | `asset/terrain_map.png` |
| 행정구역도 | `asset/administrative_map.png` |

지역별 지도 `asset/region_maps/01.png`~`10.png`는 기존 경로를 유지한다. 과거 ZIP 보관본과 운영 DB·비밀 파일은 수정하지 않았다.
