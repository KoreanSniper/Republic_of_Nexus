# 간소화 상점 완료 대조표 — 2026-12-06

기준: SHOPS_SPEC.md의 6단계 22항목 및 1~20절. 검증은 임시 SQLite/가짜 Discord와 로컬 Message Studio만 사용했다. 실제 서버 동기화·실제 사용자 거래·운영 DB 마이그레이션은 실행하지 않았다. 아래 완료는 코드와 개발 환경 검증의 완료다.

## 단계별 근거

| 항목 | 현재 코드 및 실행한 검사 |
| --- | --- |
| 1. 기업 명령·Cog 제거 | main.py·cogs/official_commands.py에 기업 로딩/그룹 없음. test_basics의 test_official_loading 통과. 기업 Python/설정 파일 없음. 과거 명세만 docs/COMPANIES*.md 보관. |
| 2. 기업 자료 백업 | util/shop_backup.py, db_setup.py. test_shop_portal의 backup_integrity_idempotence_and_tamper_detection: 파일 백업·무결성·동일 백업 재사용·손상 거부. |
| 3. 경제 의존성 정리 | shop_legacy.py·shops.py. test_shops의 existing_corporate_shop_assets_remain_usable·consumption_survives_enterprise_removal. 기존 잔액은 보관하고 상점만 개인 운영으로 연결. |
| 4. DB·설정 | shop_schema*.py·config/shops.json. 기존 products/purchases/goods_catalog 재사용, 외래키·이름 보존 이전 검사. |
| 5. 신설·폐점 | shop_portal.py·shops.py. 신설비·중복 키·이동/잔액/한도·이름 확인 폐점·재고 반환 검사. |
| 6. 자동완성 | ShopPortal.autocomplete. 현재 지역 우선·자기 소유 관리 필터·25개 상한 검사. |
| 7. 점주 관리 화면 | ManageShopView. 비공개·소유권·같은 메시지 갱신 검사. 실제 화면 JSON/Chrome 확인. |
| 8. 상품 카탈로그 | shop_catalog.py·shop_admin.py. 관리자가 정한 단가/소비/입고 가능 상태, DB 변경 재시작 보존 검사. |
| 9. 상품 등록·수정·삭제 | shop_products.py·shop_product_views.py. 이름/설명/가격/이모지·종류 한도·삭제 반환·과거 구매 스냅샷 유지 검사. |
| 10. 입고·재고 | 유료 입고→국고, 개인 보유 상품 입고, 회수/폐기. 단가 변경·잔액 부족·재고 한도·중복 요청 검사. 자유 입고 경로 없음. |
| 11. 검색·방문 | shop_portal.py·shop_sales_views.py. 상점/상품 이름·지역·상태·정렬·필터 유지·같은 메시지·직접 상품 목록 검사. |
| 12. 구매·결제 | quote/PurchaseSalesView/buy_shop. 수량·최종 금액·세금·전후 잔액·취소·조건 변경 시 재승인 검사. |
| 13. 세금·국고 | test_shops의 purchase_money_goods_tax_and_replay와 test_shop_sales의 visit_displays_goods_and_quote_balances. 판매대금 3% 판매자 부담, 추가 구매 수수료 없음. |
| 14. 중복 결제 | 고정 요청 키·BEGIN IMMEDIATE. 같은 확인 재실행·독립 SQLite 연결의 마지막 재고 동시 구매·DB 기록 실패 전체 롤백 검사. |
| 15. 개인·지역 보관 | citizen_inventory 기존 복합 키 재사용. InventoryService의 지역 Select·개인 화면 검사. 이동 후에도 원래 지역 상품 유지. |
| 16. 상품 소비 | goods_use.py. consumable 속성·현재 지역·수량·Nex 보상 없음 검사. 미소비 페널티 없음. |
| 17. 상품 전달 | 네이티브 User Select·같은 지역 실제 시민 검사. 자기/다른 지역/잔량 부족/수신 한도 거부·중복 요청·실패 시 발신 롤백 검사. |
| 18. 이전·양도 | shop_operations.py·shop_operation_views.py·shop_mail.py. 즉시 이전비·재고/ID 보존·양도 동의/만료/취소·수락 전 소유권 유지·화폐 불변 검사. |
| 19. 통계·그래프 | shop_statistics.py·shop_stats_views.py·shop_chart.py. KST 7/30/전체, 총/순매출·세금·입고비·기타비·손익·상품별 수량 검사. 실제 별도 프로세스 PNG·시간 제한/취소 정리 검사. |
| 20. 관리자 화면 | /경제 상점관리→AdminService. 현재 실제 권한 재조회, 정지/재개·상품 제한/해제·이름 확인 강제 폐점·사유·카탈로그 관리·거래/통계 조회 검사. |
| 21. 로그·예외 | shop_logging.py·cogs/shops.py·shop_ui.py. 거래 로그 스냅샷·전송 실패 후 거래 유지/재시도·선택적 신설/폐점 알림·매매 국가 뉴스 제외·재시작/만료 안내 검사. |
| 22. 통합 검증 | test_shop_workflow.py: 실제 확정 콜백으로 신설→입고→구매→전달·소비→이전→양도→폐점. Nex 합계/중복 구매/기록·반환 재고 확인. Chrome 11화면·390px PNG·함수 한국어 docstring 검사. |

## 명세의 공통 조건 대조

- 공식 명령은 `/상점 신설`, `/상점 방문`, `/상점 검색`, `/상점 관리`, `/상점 내역`, `/상품 보관함`, `/경제 상점관리`만 상점용으로 등록한다. 기존 `/상점 설정·대시보드·양도·폐점`은 등록하지 않는다. 이름/자동완성·Select를 사용하고 시민에게 ID 직접 입력을 요구하지 않는다.
- 모든 개인 대시보드/확인 화면은 ephemeral이다. 관리자는 자기 권한으로만 열람하며 점주 권한은 매 콜백 재검사한다. 실제 최종 거래/양도/상품 전달 때 시민 역할도 재조회한다. 개인 화면은 설정된 120초 후 만료되고 재시작 전 버튼에는 재실행 안내를 제공한다. 양도 우편 버튼은 영구 View로 재등록하되 DB 만료를 검사한다.
- SQLite 내장 모듈과 기존 경제 트랜잭션·요청 원장을 사용한다. 상점 전용 현금 계좌·기업 신규 계좌·자동 생산·화물·고용·상장·배당·대출·소비 보상을 만들지 않는다. 상점의 화폐는 시민↔시민/국고로만 이동한다.
- 상품과 Nex는 정수다. 기존 계좌 단위를 보존하며 거래세도 기존 반올림 정책을 따른다. 현 기본 정책에서는 정수 올림을 사용하므로 20 Nex 판매의 3% 세금은 1 Nex다.
- `shop_products`, `product_catalog`, `shop_transactions`, `shop_activity_logs`는 기존 저장 테이블 위 호환 View다. 카탈로그 ID는 기존 TEXT 식별자를 보존한다. `shops.id/department/status+business_state`, `citizen_inventory.product_id/department`를 재사용하며 명세 예시를 맞추려고 데이터를 복제하거나 ID를 재발급하지 않는다.
- 가격·수량·신설/이전비·화면 시간/페이지 수·판매세는 config/shops.json에서 관리한다. 토큰은 환경 설정, 공개 ID/경로는 사용자 승인 방침대로 루트 config.json이다. .env는 열지 않았다. 자기 구매와 무료 입고는 초기 정책에서 차단하며 이를 허용하는 별도 경제 정책은 도입하지 않는다.
- 운영 로그의 구매/판매자·상점·상품·지역·총액·순매출·세금·KST는 실제 거래 기록에서 구성한다. 관리자 변경은 실행자·사유를 기록한다. 보통의 매매는 뉴스로 전송하지 않는다. 선택적 개설/폐점 공지는 기본 꺼짐이며 이후 활성화해도 과거 비활성 이력을 소급 발행하지 않는다.

## 실제 실행 결과

각 테스트 모듈을 별도 프로세스로 실행했다. 상점 47개(test_shops 8, portal 6, products 7, sales 7, inventory 6, operations 12, workflow 1), 기초 109개, 그래프 4개: 총 160개 통과. 이는 전체 프로젝트의 모든 테스트를 한 번에 실행한 결과를 뜻하지 않는다. discord.py의 폐기 예정 API 경고는 있었으나 검사 실패는 없었다. 그래프 테스트의 처음 실행은 tests 폴더에서 util 모듈 검색 경로 오류로 실패했고 프로젝트 루트의 unittest discover로 재실행하여 4개 통과했다. 새 통합 테스트 작성 중 반환 dict를 ID로 넘긴 테스트 코드 오류를 수정한 후 통과했다.

상점 관련 28개 Python 파일의 AST 구문 및 함수/메서드 한국어 docstring 누락 0개 확인. `tests/render_shop_previews.py`는 실제 서비스 코드와 임시 원장에서 11개 JSON·실제 그래프 PNG를 재생성한다. `docs/previews/shop-final-*`는 최신 산출물이다. 과거 shop-v2-*는 당시 단계 미리보기다.

Chrome Message Studio에서 관리·검색·방문·상품·구매확인·보관함·설정·통계·관리자·카탈로그·거래로그 11종을 열어 표시를 확인했다. 구매/관리자/통계는 390px PNG로 직접 확인했고 통계의 긴 필드명을 줄여 모바일 줄바꿈을 개선했다. 실제 그래프 이미지도 열어 한글·범례·축·선 표시를 확인했다. Studio는 표현 미리보기이며 실제 Discord 콜백 실행과 동일하다고 주장하지 않는다.

실제 서버 재시작·슬래시 동기화·Discord 권한/DM/API 통신·운영 DB 적용은 별도 현장 확인 항목으로 남긴다.
## 서버 이전 시 백업 경로 복구 (2026-12-07)

`shop.enterprise_backup.v1`에는 백업의 절대 경로가 저장된다. Windows 원장을 Linux로 옮기거나 백업 폴더 없이 DB만 옮기면 그 경로가 없어 시작이 실패할 수 있었다. 이제 원장 인근 `backups`/프로젝트 `backups`·`backup`에서 같은 파일명과 SHA256의 파일을 찾아 재연결한다. 없으면 현재 DB 전체를 새 파일로 백업하고 무결성을 확인한 뒤 마커를 갱신한다. 기존 백업 기록은 `previous_backup`에 남기며 이는 과거 시점 복원이 아니라 현재 스냅샷의 재생성이다. 실제 파일의 해시가 달라졌으면 손상 거부를 유지하고, 새 백업 저장 실패 시에도 기존 원장·마커를 보존한다.

추가 임시 SQLite 검사 5개·기존 상점 포털 6개·기초 109개 통과. 실제 Linux 컨테이너·Discord 접속 및 운영 DB는 검증하지 않았다.
