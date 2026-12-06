# 국영지역상점 — 2026-12-06

## 현재 구현 범위

열 지역에서 각각 하나의 상점 채널과 공용 Embed를 운영한다. Embed 아래 Select에서 **고정상품 / 지역한정상품**을 고르면 해당 사용자에게만 상품 목록을 표시한다. 고정 역할 상품은 공통 목록 9칸이며, 한정 역할 상품은 지역마다 4칸씩 총 40칸이다. 미확정 이름은 임시 이름이고 역할 ID·가격은 비어 있다. 역할·가격이 없으면 `역할·가격 설정 대기`로 안내한다.

**상품 선택·구매 확인·Nex 결제·역할 지급**까지 연결했다. 대금은 개인 계좌에서 국고로 이전하며 중복 결제·재시작 지급 복구·지급 불가 전액 환불을 처리한다. 자세한 기준과 검증은 [STATE_SHOP_PURCHASES.md](STATE_SHOP_PURCHASES.md)를 따른다. 확정되지 않은 가격을 적용하거나 역할을 자동 생성하지 않으며, 교체 작업에서 기존 보유 역할을 제거하지 않는다.

## 채널 설정

루트 `config.json`에 다음 키가 추가되어 있다. 비밀 파일을 수정할 필요가 없다. 채널 ID를 입력하고 봇을 재시작하면 패널을 생성하거나 기존 패널에 다시 연결한다. 빈 ID의 지역은 게시하지 않는다. 같은 채널을 여러 지역에 설정하면 기동 단계에서 거부한다.

| 설정 키 | 지역 |
| --- | --- |
| STATE_SHOP_CHANNEL_1_ID | 01 Nexus |
| STATE_SHOP_CHANNEL_2_ID | 02 Arden |
| STATE_SHOP_CHANNEL_3_ID | 03 Velois |
| STATE_SHOP_CHANNEL_4_ID | 04 Lumière |
| STATE_SHOP_CHANNEL_5_ID | 05 Monterre |
| STATE_SHOP_CHANNEL_6_ID | 06 Serein |
| STATE_SHOP_CHANNEL_7_ID | 07 Valen |
| STATE_SHOP_CHANNEL_8_ID | 08 Norvel |
| STATE_SHOP_CHANNEL_9_ID | 09 Ester |
| STATE_SHOP_CHANNEL_10_ID | 10 Solea |

채널은 지정된 단일 서버의 텍스트 채널이어야 한다. 봇에는 채널 보기·메시지 전송·Embed 링크·메시지 기록 보기 권한이 필요하다. 패널 메시지 ID는 기존 settings에 저장하고, ID가 없으면 같은 지역의 영구 Select가 붙은 기존 봇 메시지를 찾아 중복 생성을 피한다. 재시작 시 10개 지역의 Persistent View를 재등록한다.

## 상품 설정

`STATE_SHOP_CONFIG_PATH` 기본값은 `config/state_shops.json`이다.

- `fixed_products`: 모든 지역에서 재사용하는 고정 상품 9개.
- `monthly_products["YYYY-MM"]["1"~"10"]`: 해당 3개월 판매 기간 시작 월의 열 지역에 각각 상품 4개.
- 각 상품의 `id`는 고유 식별자, `name`은 상품명, `description`은 설명, `role_id`는 역할 ID, `price`는 정수 Nex다.
- 역할 미정은 `role_id: ""`, 가격 미정은 `price: null`로 둔다. 확정된 항목부터 입력할 수 있다.
- 한 달의 한정 역할은 다른 지역이나 공통 상품의 역할과 중복되지 않도록 검사한다. 상품 수 9/4, ID 중복, 이름/설명 길이, 잘못된 가격/역할 ID도 검사한다.

예시 형태(실제 값은 확정 후 입력):

```json
{
  "id": "fixed-01",
  "name": "확정된 상품명",
  "role_id": "역할_ID",
  "price": null,
  "description": "상품 설명"
}
```

`역할_ID` 같은 문자열은 실제 설정에 그대로 넣으면 검증에서 거부된다. 숫자 ID를 입력하거나 빈 문자열로 둔다. 현재 파일에는 9개·40개 입력 칸이 모두 마련되어 있다.

## 3개월마다 교체

최신 요청으로 한정 상품 교체 주기를 3개월로 변경했다. config/state_shops.json의 limited_rotation_months=3, limited_rotation_anchor=2026-12를 기준으로 현재 목록은 2026년 12월~2027년 2월에 유지되고, 다음 교체는 2027년 3월 1일 00시 KST다. 이후 6월·9월·12월에 교체한다.

기존 키 이름 monthly_products는 유지하며 키를 판매 기간 시작 월로 해석한다. 다음 기간은 monthly_products["2027-03"]에 열 지역별 4개 상품을 준비한다. 해당 기간 목록이 없으면 등록 대기이며 이전 상품을 계속 판매하지 않는다. 패널은 30초 주기로 확인하고 실제 조회·결제는 요청 시 현재 판매 기간을 계산한다. 봇 재실행 시 현재 기간으로 복구하며, 기존 보유 역할과 이미 결제된 주문은 유지한다.

## 기존 상점 보관

[기존 시스템 ZIP](../archives/legacy-shops-20261206-205522.zip): 전환 직전 Python 소스·공통 연결 코드·설정·테스트·명세와 공개 config.json 총 106개 파일 및 SHA-256 manifest를 보관했다. ZIP CRC·각 파일 해시를 대조했다. 토큰·환경 파일·운영 DB는 ZIP에 넣지 않았다. 이 파일은 소스 보관본이며 운영 DB 백업이라고 주장하지 않는다.

main.py는 기존 Shops Cog 대신 StateShops·ArchivedGoods를 등록한다. 기존 시민 상점 명령 5개와 `/경제 상점관리` 등록은 제거했다. 기존 상점·상품·거래·개인 재산 데이터는 삭제하거나 환불/몰수하지 않는다. 기존 양도 작업자와 양도/공개 상점 영구 View는 재등록하지 않는다. 옛 공용 상점/양도 버튼에는 보관 안내만 제공한다. 기존 개인 보유 상품의 보관함·소비/전달과 우편 기록은 별도 호환 Cog로 유지한다. 기존 상점 소스 일부는 보관 상품 호환·회귀 검사 때문에 남아 있으나 시민 상점 운영 Cog는 자동 실행하지 않는다.

## 검사 결과와 미확인 사항

- 임시 DB/가짜 Discord 신규 검사 8개·기초 회귀 109개 통과. 공통9/한정40, 지역 독립, 역할 중복 거부, KST 월/연도 경계, 다음 월 등록 대기, 월 기록 중복 방지, 비공개 Select, 재시작 패널 ID 재사용, 같은 월 반복 갱신 억제, 공식 명령 로딩을 검사했다.
- 새 파일 5개의 AST 구문·함수/메서드 한국어 docstring 확인.
- `tests/render_state_shop_previews.py`로 실제 빌더에서 JSON 3종을 생성했다. Message Studio로 390px PNG 3종을 만들고 공용 메뉴·고정9·지역한정4의 표시를 직접 확인했다. 산출물은 `docs/previews/state-shop-*`다.
- Windows computer-use는 현재 Whale 창을 다시 선택해도 `window id 458878 no longer belongs to Naver_Whale; current owner is Naver_Whale`로 두 번 실패했다. 실제 GUI 조작 검증은 완료로 세지 않았다.
- 운영 DB·비밀 파일은 열지 않았으며 실제 Discord 채널 생성·게시·구매·역할 변경은 실행하지 않았다. 채널 ID와 상품 값은 사용자 입력 대기다.


## 구매 기능 추가 이후 최신 확인

현재 구매/결제/역할 지급은 구현되었으며, 이전 문서의 목록 조회만 가능하다는 설명은 적용하지 않는다. 구매 전용17·국영 상점8·기초109 검사 총134개 통과. 최신 표시는 in-app computer-use에서 Message Studio 구매 화면과 버튼을 조작해 확인했다. 이전 Whale 창 오류는 당시 Windows 조작 이력이다. 실제 서버 결제·역할 변경은 미실행이다.


## 채널 ID 자동 설정

최신 요청으로 봇 첫 시작 시 해당 지역 카테고리의 상점 키워드를 찾아 빈 STATE_SHOP_CHANNEL_n_ID를 채운다. 채널이 없으면 부모가 유일하고 관리 권한이 있을 때 생성하고 카테고리 권한을 복사·동기화한다. 기존 ID는 변경하지 않으며 불일치를 런처 로그와 보고서로 알린다. 실제 이름이 다른 경우 config/discovery.json의 해당 규칙을 수정한다. 자세한 조건은 CONFIG_DISCOVERY.md를 따른다.
