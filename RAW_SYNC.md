# 판매량 RAW 자동 수집: 일별 상품 집계

RAW에는 `판매일 / 매장 / 바코드 / 순판매수량` 네 열만 저장합니다.
같은 날짜·매장·바코드의 모든 판매와 반품을 부호 그대로 합산합니다.
영수증 번호, 가격, 결제 내역, 상품명과 옵션명은 판매량 계산에 필요하지
않으므로 작업용 RAW에서 제외합니다. Summary의 상품 목록은 유지합니다.

상세 원본 전체는 전환 전에 별도 Google 스프레드시트로 백업했습니다.
일회성 `migrate_raw_daily.py`는 실제 시트의 네 원본 열을 읽어 합산하고,
동시 수정 여부를 확인한 뒤 RAW와 직접 연결된 수식을 한 번에 전환합니다.
새 형식이면 다시 전환하지 않습니다.

- 한국시간 매일 06시경 전일까지 완료된 거래를 가져옵니다.
- 최근 7일은 매번 다시 조회하여 취소·반품·수량 변경을 반영합니다.
- 같은 일별 상품 키는 같은 행을 갱신합니다. 사라진 상품은 0으로 보정합니다.
- 최근 7일보다 오래된 일별 이력도 그대로 누적 보관합니다.
- API가 이전 판매일 전체를 빈 결과로 돌려주면 기존 자료를 지우지 않고 중단합니다.
- 모든 API 페이지를 확인하기 전에는 수량을 수정하지 않습니다.
- 검증 완료일은 RAW 첫 칸의 메모에 남깁니다. 중단되면 같은 범위를 다시 조회합니다.
- 행은 필요할 때만 확장합니다. Google Sheets 전체 1,000만 셀 제한은 적용됩니다.
- RAW에 수동으로 행을 추가하지 마세요. 같은 키가 중복되면 자동화를 중단합니다.

기존 재고·매출 자동화의 `sync.py`와 `.github/workflows/sellmate-sync.yml`은
변경하지 않습니다. API 연결이 지연되면 제한된 횟수로 재시도합니다.

필요한 기존 Secrets: `SELLMATE_CLIENT_ID`, `SELLMATE_CLIENT_SECRET`,
`SELLMATE_DOMAIN`, `GOOGLE_CREDENTIALS`, `SPREADSHEET_ID`.
별도 대상 시트는 `RAW_SPREADSHEET_ID`로 지정합니다.
서비스 계정 주소, 비밀키, 개별 거래 내역은 로그에 출력하지 않습니다.

검증: `python -m unittest -v test_raw_sync.py`

실행: `python -u raw_sync.py` / 조회만: `python -u raw_sync.py --dry-run`

## Page overlaps and destination verification

A repeated order is never silently counted or suppressed. Exact consecutive repeats
are accepted once only when a different page size independently reproduces the
complete set of orders and agrees with any declared order count. Conflicting order
contents, repeated lines within one order, repeated pages, and unverified omissions
fail closed. When deterministic page overlaps hide different orders, a three-layout
reconciliation is allowed only if every recovered order agrees in at least two
layouts and the reconstructed unique count matches the stable, declared total. No order, receipt, or customer identifier is written to verification logs.

The runtime reports coverage by date and store, refuses dates with no in-scope data,
reads back every planned value (including quantities set to zero), and confirms
Summary C1 and the RAW checkpoint date before reporting success. The existing
Korea-time 06:00 schedule and 7-day correction window remain unchanged.

The one-time legacy compaction and October 29 CSV reconciliation are not run by
normal pushes, dispatches, or scheduled imports on an already compact RAW.
For a separately approved legacy migration, first verify the backup and run
`check_raw_projection.py` before `migrate_raw_daily.py`. For regular import updates,
validate the actual date range with `raw_sync.py --dry-run` before deployment.
