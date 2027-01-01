import os
import json
import time
import random
from zoneinfo import ZoneInfo
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

import gspread
import requests
from google.oauth2.service_account import Credentials


# ============================================================
# HETRAS Sellmate -> Google Sheets
# External API 전용 버전
# ============================================================
# 사용하는 인증:
#   SELLMATE_CLIENT_ID
#   SELLMATE_CLIENT_SECRET
# ============================================================

SELLMATE_CLIENT_ID = os.environ.get("SELLMATE_CLIENT_ID", "").strip()
SELLMATE_CLIENT_SECRET = os.environ.get("SELLMATE_CLIENT_SECRET", "").strip()
SELLMATE_DOMAIN = os.environ.get("SELLMATE_DOMAIN", "hetras").strip()
SPREADSHEET_ID = os.environ.get("SPREADSHEET_ID", "").strip()
GOOGLE_CREDENTIALS_RAW = os.environ.get("GOOGLE_CREDENTIALS", "").strip()

EXTERNAL_BASE_URL = os.environ.get(
    "SELLMATE_EXTERNAL_BASE_URL",
    "https://sellmatepos.com",
).rstrip("/")

PER_PAGE = int(os.environ.get("SELLMATE_PER_PAGE", "100"))
API_RETRY_COUNT = int(os.environ.get("API_RETRY_COUNT", "3"))
SALES_AVERAGE_DAYS = 7
SALES_RANGE_DAYS = int(os.environ.get("SALES_RANGE_DAYS", "14"))
SALES_HISTORY_START = os.environ.get("SALES_HISTORY_START_DATE", "2026-07-01")
FORCE_SYNC = os.environ.get("FORCE_SYNC", "false").lower() == "true"
SALES_ONLY = os.environ.get("SALES_ONLY", "false").lower() == "true"
# Pin the completed Korean calendar date for the entire process.
RUN_CUTOFF = datetime.now(ZoneInfo("Asia/Seoul")).date() - timedelta(days=1)
SHEET_REQUEST_INTERVAL = 1.1
SHEET_429_ATTEMPTS = 8
_last_sheet_request = None
_sheet_cache = None
_checkpoint_ws = None
_checkpoint_rows = None

# API 원본 응답을 먼저 파일로 보존한 뒤, 저장된 원본을 다시 읽어 가공한다.
RAW_API_DIR = os.environ.get("RAW_API_DIR", "raw_sellmate")
REUSE_RAW_ON_RETRY = os.environ.get("REUSE_RAW_ON_RETRY", "true").lower() == "true"

SALES_SHEET = "매출데이터"
STOCK_SHEET = "재고데이터"
VELOCITY_SHEET = "판매속도"
SYNC_LOG_SHEET = "동기화로그"
CHECKPOINT_SHEET = "동기화체크포인트"
CODE_MAP_SHEET = "코드매핑"

# 실행 중 사용할 구형바코드(88 등) -> 현재 P코드 매핑
BARCODE_ALIAS_MAP: Dict[str, str] = {}

SALES_HEADER = [
    "날짜",
    "매장",
    "바코드",
    "상품명",
    "옵션명",
    "판매수량",
    "영수증번호",
    "주문번호",
    "상품순번",
    "판매구분",
    "주문일시",
]

STOCK_HEADER = [
    "날짜",
    "매장",
    "바코드",
    "상품명",
    "옵션명",
    "현재고",
]

VELOCITY_HEADER = [
    "기준일",
    "조회기간",
    "매장",
    "바코드",
    "상품명",
    "옵션명",
    "7일 순판매수량",
    "일평균 판매수량",
    "계산일수",
]

CHECKPOINT_HEADER = [
    "작업키",
    "시작일",
    "종료일",
    "다음페이지",
    "상태",
    "수정시간",
]

SYNC_LOG_HEADER = ["날짜", "재고", "매출", "완료시간"]


# ============================================================
# 공통
# ============================================================

def fail(message: str) -> None:
    raise RuntimeError(message)


def parse_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None

    # ISO 8601 timezone 포함 문자열 대응
    try:
        iso_text = text.replace("Z", "+00:00")
        return datetime.fromisoformat(iso_text).date()
    except (ValueError, TypeError):
        pass

    for fmt in (
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            return datetime.strptime(text[:19], fmt).date()
        except ValueError:
            pass
    return None


def get_today() -> date:
    return RUN_CUTOFF


def norm(value: Any) -> str:
    return str(value or "").strip().rstrip("점").rstrip("店")


def as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def first_nonempty(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def find_list_payload(payload: Any) -> List[Dict[str, Any]]:
    """
    Sellmate External API의 다양한 응답 구조에서
    실제 데이터 배열을 최대한 안전하게 추출한다.
    """
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]

    if not isinstance(payload, dict):
        return []

    # 우선순위가 높은 배열 키
    preferred_keys = (
        "data",
        "items",
        "results",
        "orders",
        "order",
        "stocks",
        "stock",
        "details",
        "orderDetails",
        "orderItems",
        "order_items",
        "orderProducts",
        "order_products",
        "products",
        "list",
        "rows",
    )

    for key in preferred_keys:
        value = payload.get(key)

        if isinstance(value, list):
            result = [x for x in value if isinstance(x, dict)]
            if result:
                return result

        if isinstance(value, dict):
            nested = find_list_payload(value)
            if nested:
                return nested

    # 재귀적으로 모든 dict를 탐색
    for value in payload.values():
        if isinstance(value, dict):
            nested = find_list_payload(value)
            if nested:
                return nested

        elif isinstance(value, list):
            dict_items = [x for x in value if isinstance(x, dict)]
            if dict_items:
                return dict_items

    return []


def _safe_filename(value: Any) -> str:
    text = str(value)
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in text)


def _raw_order_path(start_date: date, end_date: date, page: int) -> str:
    folder = os.path.join(
        RAW_API_DIR,
        "order",
        f"{start_date.isoformat()}_{end_date.isoformat()}",
    )
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, f"page_{page:06d}.json")


def save_raw_response(path: str, raw_body: bytes) -> None:
    """HTTP 응답 body 바이트를 JSON 재직렬화/변경 없이 그대로 저장한다."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as fp:
        fp.write(raw_body)
    os.replace(tmp, path)


def load_raw_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as fp:
        return json.load(fp)


def raw_file_status(path: str) -> str:
    if not os.path.exists(path):
        return "없음"
    try:
        return f"있음 ({os.path.getsize(path):,} bytes)"
    except OSError:
        return "있음"


def get_last_page(payload: Any, item_count: int) -> int:
    """API 응답의 pagination/meta에서 마지막 페이지를 안전하게 계산한다."""
    if isinstance(payload, list):
        return 999999 if item_count >= PER_PAGE else 1

    containers: List[Dict[str, Any]] = []
    if isinstance(payload, dict):
        containers.append(payload)
        for key in ("meta", "pagination", "paginate", "pageInfo", "page_info", "paging"):
            value = payload.get(key)
            if isinstance(value, dict):
                containers.append(value)

    for container in containers:
        for key in (
            "lastPage", "last_page", "totalPages", "total_pages",
            "pageCount", "page_count", "pages",
        ):
            value = container.get(key)
            if value not in (None, ""):
                try:
                    return max(1, int(value))
                except (ValueError, TypeError):
                    pass

        total = container.get("total")
        per_page = container.get("perPage") or container.get("per_page") or PER_PAGE
        if total not in (None, ""):
            try:
                total_int = int(total)
                per_page_int = max(1, int(per_page))
                return max(1, (total_int + per_page_int - 1) // per_page_int)
            except (ValueError, TypeError):
                pass

    return 999999 if item_count >= PER_PAGE else 1


# ============================================================
# Google Sheets
# ============================================================

def quota_safe_request(request, *args, **kwargs):
    """Throttle all Sheets calls, retry only explicit rejected 429 requests.

    A timeout or connection failure on an append is ambiguous, so do not
    retry it in place. The next process reloads durable keys before replay.
    """
    global _last_sheet_request
    for attempt in range(SHEET_429_ATTEMPTS):
        if _last_sheet_request is not None:
            wait = SHEET_REQUEST_INTERVAL - (time.monotonic() - _last_sheet_request)
            if wait > 0:
                time.sleep(wait)
        _last_sheet_request = time.monotonic()
        try:
            return request(*args, **kwargs)
        except gspread.exceptions.APIError as exc:
            response = getattr(exc, "response", None)
            if getattr(response, "status_code", None) != 429 or attempt == SHEET_429_ATTEMPTS - 1:
                raise
            delay = min(64, 2 ** attempt) + random.random()
            try:
                delay = max(delay, min(120, float(response.headers.get("Retry-After", 0))))
            except (AttributeError, ValueError, TypeError):
                pass
            print(f"⏳ Google Sheets 429: {delay:.1f}초 후 재시도 ({attempt + 1}/{SHEET_429_ATTEMPTS - 1})")
            time.sleep(delay)


def get_google_client() -> gspread.Client:
    if not SPREADSHEET_ID:
        fail("SPREADSHEET_ID가 없습니다.")
    if not GOOGLE_CREDENTIALS_RAW:
        fail("GOOGLE_CREDENTIALS가 없습니다.")
    try:
        info = json.loads(GOOGLE_CREDENTIALS_RAW)
    except json.JSONDecodeError as exc:
        fail(f"GOOGLE_CREDENTIALS JSON 파싱 실패: {exc}")

    creds = Credentials.from_service_account_info(
        info,
        scopes=[
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ],
    )
    client = gspread.authorize(creds)
    original = client.http_client.request
    client.http_client.request = lambda *args, **kwargs: quota_safe_request(original, *args, **kwargs)
    return client


def open_sheet() -> gspread.Spreadsheet:
    global _sheet_cache
    if _sheet_cache is None:
        _sheet_cache = get_google_client().open_by_key(SPREADSHEET_ID)
    return _sheet_cache


def ensure_worksheet(sh: gspread.Spreadsheet, title: str, rows: int, cols: int) -> gspread.Worksheet:
    try:
        return sh.worksheet(title)
    except gspread.WorksheetNotFound:
        return sh.add_worksheet(title=title, rows=rows, cols=cols)


def ensure_header(ws: gspread.Worksheet, header: List[str]) -> None:
    old = ws.row_values(1)
    if not old:
        ws.update([header], "A1")
        return
    if old == header:
        return
    # 기존 헤더에 필요한 컬럼이 있으면 순서를 보존하면서 누락 컬럼 추가.
    merged = list(old)
    for col in header:
        if col not in merged:
            merged.append(col)
    if merged != old:
        ws.update([merged], "A1")


# ============================================================
# External API 인증
# ============================================================

def validate_config() -> None:
    missing = []
    if not SELLMATE_CLIENT_ID:
        missing.append("SELLMATE_CLIENT_ID")
    if not SELLMATE_CLIENT_SECRET:
        missing.append("SELLMATE_CLIENT_SECRET")
    if not SELLMATE_DOMAIN:
        missing.append("SELLMATE_DOMAIN")
    if not missing:
        return
    fail("필수 환경변수 누락: " + ", ".join(missing))


def issue_external_token() -> requests.Session:
    print("🔐 Sellmate External API 토큰 발급 중...")

    session = requests.Session()
    session.headers.update({
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "HETRAS-Sellmate-Sync/1.0",
    })

    # ★ 중요: domain 없는 시스템 클라이언트 인증
    url = f"{EXTERNAL_BASE_URL}/external/issueToken"

    body = {
        "client_id": int(SELLMATE_CLIENT_ID),
        "client_secret": SELLMATE_CLIENT_SECRET,
    }

    print(f"  🌐 Token URL: {url}")
    print(f"  🔑 Client ID 설정됨: {bool(SELLMATE_CLIENT_ID)}")
    print(f"  🔐 Client Secret 설정됨: {bool(SELLMATE_CLIENT_SECRET)}")
    print(f"  🏢 Domain: {SELLMATE_DOMAIN}")

    last_error = None

    for attempt in range(1, API_RETRY_COUNT + 1):
        try:
            res = session.post(
                url,
                json=body,
                timeout=30,
            )

            print(f"  🔑 External Token 응답: {res.status_code}")

            if res.status_code == 200:
                payload = res.json()

                token = first_nonempty(
                    payload.get("access_token")
                    if isinstance(payload, dict)
                    else "",
                    as_dict(payload.get("data")).get("access_token")
                    if isinstance(payload, dict)
                    else "",
                )

                if not token:
                    fail(
                        "External API 토큰 발급 응답은 200이지만 "
                        "access_token이 없습니다."
                    )

                session.headers.update({
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                })

                print("✅ External API 토큰 발급 성공")
                return session

            last_error = f"{res.status_code} {res.text[:500]}"

            # 인증정보 오류는 재시도해도 의미 없음
            if res.status_code in (400, 401, 403):
                break

        except (requests.RequestException, ValueError) as exc:
            last_error = str(exc)

        if attempt < API_RETRY_COUNT:
            time.sleep(attempt * 2)

    fail(f"External API 토큰 발급 실패: {last_error}")


# ============================================================
# Store
# ============================================================

def get_store_list(session: requests.Session) -> Dict[str, Any]:
    print("🏪 External API 매장 목록 조회 중...")
    url = f"{EXTERNAL_BASE_URL}/external/{SELLMATE_DOMAIN}/store"
    try:
        res = session.get(url, params={"perPage": 200, "page": 1}, timeout=30)
    except requests.RequestException as exc:
        print(f"⚠️ 매장 API 요청 실패: {exc}")
        return {}

    print(f"  매장 API 응답: {res.status_code}")
    if res.status_code != 200:
        print(f"  응답: {res.text[:500]}")
        return {}

    try:
        payload = res.json()
    except ValueError:
        print("⚠️ 매장 API JSON 파싱 실패")
        return {}

    stores = {}
    for item in find_list_payload(payload):
        name = norm(first_nonempty(item.get("name"), item.get("store_name"), item.get("storeName")))
        idx = item.get("idx") or item.get("store_idx") or item.get("storeIdx")
        if name and idx is not None:
            stores[name] = idx

    if stores:
        print(f"📍 매장 {len(stores)}개: {list(stores.keys())}")
        for name, idx in stores.items():
            print(f"  • {name}: store_idx={idx}")
    else:
        print("ℹ️ External 매장 목록을 해석하지 못했습니다. 주문 응답의 매장명을 사용합니다.")
    return stores


# ============================================================
# Barcode normalization
# ============================================================

def is_p_code(value: Any) -> bool:
    s = str(value or "").strip()
    return bool(s) and s.upper().startswith("P")


def load_barcode_alias_map() -> Dict[str, str]:
    """
    Google Sheet의 코드매핑 / WMS재고에서
    구형바코드(880...) -> 현재 P코드를 로드한다.
    """
    global BARCODE_ALIAS_MAP
    result: Dict[str, str] = {}
    sh = open_sheet()

    # 1순위: 코드매핑 시트
    try:
        ws = sh.worksheet(CODE_MAP_SHEET)
        vals = ws.get_all_values()
        if vals:
            hdr = [str(x).strip() for x in vals[0]]
            if "구형바코드" in hdr and "P코드" in hdr:
                oi = hdr.index("구형바코드")
                pi = hdr.index("P코드")
                for row in vals[1:]:
                    if len(row) <= max(oi, pi):
                        continue
                    old = str(row[oi] or "").strip()
                    p = str(row[pi] or "").strip()
                    if old and p and is_p_code(p):
                        result[old] = p
    except gspread.WorksheetNotFound:
        pass

    # 2순위: WMS재고 [구형 바코드] -> [바코드]
    try:
        ws = sh.worksheet("WMS재고")
        vals = ws.get_all_values()
        if vals:
            hdr = [str(x).strip() for x in vals[0]]
            if "구형 바코드" in hdr and "바코드" in hdr:
                oi = hdr.index("구형 바코드")
                pi = hdr.index("바코드")
                for row in vals[1:]:
                    if len(row) <= max(oi, pi):
                        continue
                    old = str(row[oi] or "").strip()
                    p = str(row[pi] or "").strip()
                    if old and p and is_p_code(p) and old not in result:
                        result[old] = p
    except gspread.WorksheetNotFound:
        pass

    BARCODE_ALIAS_MAP = result
    print(f"🧭 구형바코드 → P코드 매핑 {len(result):,}건 로드")
    return result


def normalize_barcode(value: Any) -> str:
    """
    이미 P코드면 그대로 사용.
    구형바코드면 코드매핑/WMS재고의 P코드로 변환.
    """
    s = str(value or "").strip()
    if not s:
        return ""
    if is_p_code(s):
        return s
    return BARCODE_ALIAS_MAP.get(s, s)


def normalize_recent_sales_barcodes(
    ws: gspread.Worksheet,
    days: int = 14,
    values: Optional[List[List[str]]] = None,
) -> int:
    """
    기존 매출데이터 최근 N일의 C열 바코드만 안전하게 P코드로 보정한다.
    전체 행 삭제/재작성은 하지 않는다.
    """
    if not BARCODE_ALIAS_MAP:
        print("ℹ️ 코드매핑이 없어 최근 매출 바코드 보정을 건너뜁니다.")
        return 0

    if values is None:
        values = ws.get_all_values()
    if len(values) <= 1:
        return 0

    header = [str(x).strip() for x in values[0]]
    if "날짜" not in header or "바코드" not in header:
        print("⚠️ 매출데이터에 날짜/바코드 헤더가 없어 최근 보정을 건너뜁니다.")
        return 0

    di = header.index("날짜")
    bi = header.index("바코드")
    today = get_today()
    start = today - timedelta(days=max(1, days) - 1)

    cells = []
    changed = 0

    for sheet_row, row in enumerate(values[1:], start=2):
        if len(row) <= max(di, bi):
            continue

        d = parse_date(row[di])
        if not d or d < start or d > today:
            continue

        old = str(row[bi] or "").strip()
        new = normalize_barcode(old)
        if not old or new == old:
            continue

        cells.append(gspread.Cell(sheet_row, bi + 1, new))
        changed += 1

    if not cells:
        print(f"✅ 최근 {days}일 매출 바코드 보정 대상 없음")
        return 0

    # 한 번에 너무 많은 셀을 보내지 않도록 분할
    for i in range(0, len(cells), 5000):
        chunk = cells[i:i+5000]
        ws.update_cells(chunk, value_input_option="RAW")
        for cell in chunk:
            values[cell.row - 1][cell.col - 1] = cell.value

    print(f"🔄 최근 {days}일 매출 88/구형코드 → P코드 {changed:,}행 보정 완료")
    return changed


# ============================================================
# Stock
# ============================================================

def convert_stock_items(payload: Any, idx_to_store: Dict[str, str]) -> List[List[Any]]:
    rows = []
    today = get_today().strftime("%Y-%m-%d")

    for item in find_list_payload(payload):
        variant = as_dict(item.get("variant"))
        product_class = as_dict(item.get("productClass")) or as_dict(variant.get("productClass"))
        barcode_obj = as_dict(variant.get("barcode")) or as_dict(item.get("barcode"))
        warehouse = as_dict(item.get("warehouse"))
        warehouse_store = as_dict(warehouse.get("store"))

        barcode = first_nonempty(
            barcode_obj.get("code"),
            barcode_obj.get("code1"),
            item.get("barcode"),
            item.get("code1"),
        )
        if not barcode:
            continue

        name = first_nonempty(
            item.get("product_name"),
            item.get("name"),
            variant.get("product_name"),
            product_class.get("name"),
        )
        option = first_nonempty(
            item.get("variant_option_name"),
            item.get("option_name"),
            variant.get("option_name"),
        )

        stocks = item.get("stocks") if isinstance(item.get("stocks"), list) else [item]
        for stock in stocks:
            stock = as_dict(stock)
            stock_warehouse = as_dict(stock.get("warehouse")) or warehouse
            stock_store = as_dict(stock_warehouse.get("store")) or warehouse_store
            store_idx = stock.get("store_idx") or stock_warehouse.get("store_idx") or stock_store.get("idx")
            store_name = idx_to_store.get(str(store_idx), "")
            if not store_name:
                store_name = norm(first_nonempty(
                    stock.get("store_name"),
                    stock.get("storeName"),
                    stock_store.get("name"),
                    item.get("store_name"),
                ))
            if not store_name:
                continue

            raw_qty = stock.get("stock")
            if raw_qty in (None, ""):
                raw_qty = stock.get("qty", item.get("stock", item.get("qty", 0)))
            try:
                qty = int(float(raw_qty or 0))
            except (ValueError, TypeError):
                qty = 0

            rows.append([today, store_name, barcode, name, option, qty])
    return rows


def sync_stock(session: requests.Session, store_map: Dict[str, Any]) -> bool:
    print("📦 재고 데이터 조회 중...")
    idx_to_store = {str(v): k for k, v in store_map.items()}
    all_rows: List[List[Any]] = []
    page = 1

    while True:
        url = f"{EXTERNAL_BASE_URL}/external/{SELLMATE_DOMAIN}/stock"
        try:
            res = session.get(url, params={"page": page, "perPage": PER_PAGE}, timeout=60)
        except requests.RequestException as exc:
            print(f"  ⚠️ 재고 API 요청 실패: {exc}")
            return False

        print(f"  재고 API 응답: {res.status_code} (page {page})")
        if res.status_code in (404, 405):
            print("  ℹ️ External 재고 엔드포인트가 현재 계정에서 지원되지 않습니다. 재고는 건너뜁니다.")
            return False
        if res.status_code != 200:
            print(f"  응답: {res.text[:500]}")
            return False

        try:
            payload = res.json()
        except ValueError:
            print("  ⚠️ 재고 API JSON 파싱 실패")
            return False

        items = find_list_payload(payload)
        if not items:
            break
        all_rows.extend(convert_stock_items(payload, idx_to_store))

        last_page = get_last_page(payload, len(items))
        if last_page <= 1 or page >= last_page or len(items) < PER_PAGE:
            break
        page += 1

    if not all_rows:
        print("  ⚠️ 저장할 재고 데이터가 없습니다.")
        return False

    sh = open_sheet()
    ws = ensure_worksheet(sh, STOCK_SHEET, 10000, len(STOCK_HEADER))
    ensure_header(ws, STOCK_HEADER)
    existing = ws.get_all_values()
    today = get_today().strftime("%Y-%m-%d")
    if existing:
        header = existing[0]
        date_idx = header.index("날짜") if "날짜" in header else 0
        keep = [row for row in existing[1:] if len(row) > date_idx and row[date_idx] != today]
    else:
        keep = []

    ws.clear()
    ws.update([STOCK_HEADER], "A1")
    combined = keep + all_rows
    for offset in range(0, len(combined), 5000):
        chunk = combined[offset:offset + 5000]
        start = offset + 2
        end = start + len(chunk) - 1
        ws.update(chunk, f"A{start}:F{end}")

    print(f"✅ 재고 {len(all_rows):,}건 저장 완료")
    return True


# ============================================================
# Sales normalization
# ============================================================
def get_nested_value(data: Any, paths: Iterable[Tuple[str, ...]]) -> Any:
    """
    여러 후보 경로를 순서대로 탐색한다.

    예:
        get_nested_value(
            order,
            [
                ("store", "name"),
                ("store", "store_name"),
                ("storeName",),
            ]
        )
    """
    for path in paths:
        current = data

        try:
            for key in path:
                if not isinstance(current, dict):
                    current = None
                    break
                current = current.get(key)

            if current not in (None, ""):
                return current

        except Exception:
            continue

    return None


def scalar_value(value: Any) -> str:
    """
    문자열/숫자는 그대로 문자열로 만들고,
    dict가 들어오면 대표적인 코드/이름 필드를 추출한다.
    """
    if value is None:
        return ""

    if isinstance(value, dict):
        return first_nonempty(
            value.get("code"),
            value.get("value"),
            value.get("id"),
            value.get("idx"),
            value.get("name"),
            value.get("text"),
        )

    return str(value).strip()


def find_first_value(data: Dict[str, Any], keys: Iterable[str]) -> str:
    """
    현재 dict의 1-depth에서 후보 필드를 찾는다.
    """
    for key in keys:
        if key in data:
            value = scalar_value(data.get(key))
            if value:
                return value

    return ""


def walk_dicts(value: Any) -> Iterable[Dict[str, Any]]:
    """
    JSON 전체를 재귀적으로 순회하면서 모든 dict를 반환한다.
    """
    if isinstance(value, dict):
        yield value

        for child in value.values():
            yield from walk_dicts(child)

    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def looks_like_product_item(item: Dict[str, Any]) -> bool:
    """주어진 dict 자체가 상품 line인지 판별한다.

    부모 주문에 상품이 중첩되어 있다는 이유만으로 부모를 상품으로 오인하지 않는다.
    """
    if not isinstance(item, dict):
        return False

    qty_keys = (
        "qty", "quantity", "sales_qty", "salesQty", "salesQuantity",
        "saleQty", "sale_qty", "orderQty", "order_qty", "sellQty",
        "sell_qty", "count", "ea", "unitQuantity", "unit_quantity",
    )
    direct_barcode_keys = (
        "barcode", "barcode1", "barcode2", "barcode3", "barcodeNo",
        "barcode_number", "productBarcode", "product_barcode",
        "globalBarcode", "global_barcode", "sku", "itemCode", "item_code",
        "variantCode", "variant_code", "code1", "code2", "code3",
    )
    name_keys = (
        "product_name", "productName", "itemName", "item_name",
        "goodsName", "goods_name", "productClassName", "product_class_name",
    )

    has_qty = any(scalar_value(item.get(k)) for k in qty_keys)
    has_direct_barcode = any(scalar_value(item.get(k)) for k in direct_barcode_keys)
    has_name = any(scalar_value(item.get(k)) for k in name_keys)

    variant_info = as_dict(item.get("variantInfo"))
    variant = as_dict(item.get("variant"))
    product = as_dict(item.get("product"))
    product_class = as_dict(variant_info.get("productClass"))

    has_nested_barcode = bool(
        scalar_value(as_dict(variant_info.get("barcode")).get("code"))
        or scalar_value(as_dict(variant.get("barcode")).get("code"))
        or scalar_value(variant_info.get("barcode"))
        or scalar_value(variant.get("barcode"))
    )
    has_nested_name = bool(scalar_value(product_class.get("name"))) or bool(
        scalar_value(product.get("name"))
    )

    # 상품 line은 수량 + (바코드 또는 상품명/variantInfo) 조합을 우선 인정한다.
    if has_qty and (has_direct_barcode or has_nested_barcode or has_name or has_nested_name):
        return True

    # 수량이 특이한 응답이어도 명백한 variantInfo 상품 객체면 인정한다.
    if variant_info and (has_direct_barcode or has_nested_barcode or has_nested_name):
        return True

    return False


def extract_product_items(order: Dict[str, Any]) -> List[Dict[str, Any]]:
    """주문 JSON에서 실제 상품 line dict만 추출한다."""
    candidates: List[Dict[str, Any]] = []
    seen_ids = set()

    preferred_keys = (
        "items", "order_items", "orderItems", "order_details", "orderDetails",
        "details", "products", "orderProducts", "order_products",
        "productItems", "product_items", "goods", "goodsItems", "lines",
        "lineItems", "salesItems", "sales_items", "saleItems", "sale_items",
    )

    def add_candidate(item: Any) -> None:
        if not isinstance(item, dict) or not looks_like_product_item(item):
            return
        identity = id(item)
        if identity not in seen_ids:
            seen_ids.add(identity)
            candidates.append(item)

    def scan(value: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(value, list):
            for x in value:
                if isinstance(x, dict):
                    add_candidate(x)
                    # 상품 line 내부에 variantInfo 등이 더 있을 수 있으나
                    # 부모 주문을 후보로 만들지 않기 위해 dict 자체만 검사한다.
        elif isinstance(value, dict):
            for key, child in value.items():
                if key in preferred_keys or key in ("data", "result", "payload"):
                    scan(child, depth + 1)
                elif isinstance(child, dict) and key in (
                    "order", "detail", "orderDetail", "sale", "sales",
                ):
                    scan(child, depth + 1)

    # 명시적인 상품 배열을 먼저 탐색
    for key in preferred_keys:
        if key in order:
            scan(order.get(key), 0)

    # 전체 JSON에서 '상품 배열'을 재귀적으로 찾는다.
    if not candidates:
        def recursive_lists(value: Any, depth: int = 0) -> None:
            if depth > 10:
                return
            if isinstance(value, dict):
                for key, child in value.items():
                    if isinstance(child, list):
                        # 배열 원소 자체가 상품 line인지 확인
                        for x in child:
                            add_candidate(x)
                        # 중첩 배열도 계속 탐색
                        recursive_lists(child, depth + 1)
                    elif isinstance(child, dict):
                        recursive_lists(child, depth + 1)
        recursive_lists(order)

    return candidates


def extract_order_items(order: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
    """주문 1건에서 실제 상품 line들을 추출한다."""
    items = extract_product_items(order)
    for item in items:
        yield item

    if not items and looks_like_product_item(order):
        yield order

def find_recursive_scalar(data: Any, keys: Iterable[str]) -> str:
    """중첩 JSON 전체에서 후보 키의 첫 유효값을 찾는다."""
    keyset = set(keys)
    for obj in walk_dicts(data):
        for key in keyset:
            if key in obj:
                value = scalar_value(obj.get(key))
                if value:
                    return value
    return ""


def find_recursive_date(data: Any) -> str:
    candidates = (
        "datetime", "order_datetime", "orderDateTime", "ordered_at",
        "orderedAt", "created_at", "createdAt", "date", "order_date",
        "orderDate", "salesDate", "saleDate", "regDate", "regDatetime",
        "registeredAt", "transactionDate", "transactionDatetime",
    )
    for obj in walk_dicts(data):
        for key in candidates:
            if key in obj:
                value = scalar_value(obj.get(key))
                if parse_date(value):
                    return value
    return ""



# ============================================================
# Order detail fallback
# ============================================================
_ORDER_DETAIL_CACHE: Dict[str, Any] = {}


def _extract_receipt_number(order: Dict[str, Any]) -> str:
    """
    영수증번호만 추출한다.

    중요:
    scalar_value()는 dict에 idx가 있으면 idx를 반환하지만,
    영수증번호 추출에서는 idx를 절대로 영수증번호로 취급하면 안 된다.
    이전 코드가 receipt 객체의 idx(예: 350900)를 receipt_number로 오인해
    /order/350900을 호출했고 Sellmate가 404를 반환했다.
    """
    direct_keys = (
        "receipt_number", "receiptNumber", "receipt_no", "receiptNo",
        "receipt_num", "receiptNum", "receipt_number_text",
        "order_number", "orderNumber", "order_no", "orderNo",
    )

    # 1) 명시적인 영수증/주문번호 필드 우선
    for obj in walk_dicts(order):
        for key in direct_keys:
            if key in obj:
                value = obj.get(key)
                if isinstance(value, (str, int, float)) and str(value).strip():
                    return str(value).strip()
                if isinstance(value, dict):
                    # receipt/order 객체 내부에서 번호로 쓰이는 필드만 허용
                    for subkey in (
                        "number", "no", "receipt_number", "receiptNumber",
                        "order_number", "orderNumber", "value", "code",
                    ):
                        sub = value.get(subkey)
                        if isinstance(sub, (str, int, float)) and str(sub).strip():
                            return str(sub).strip()

    # 2) receipt 객체 자체가 별도 객체로 내려오는 경우
    #    여기서는 idx/id를 사용하지 않는다.
    for obj in walk_dicts(order):
        for container_key in ("receipt", "receiptInfo", "receipt_info", "receiptData"):
            container = obj.get(container_key)
            if isinstance(container, dict):
                for key in (
                    "number", "no", "receipt_number", "receiptNumber",
                    "order_number", "orderNumber", "value", "code",
                ):
                    value = container.get(key)
                    if isinstance(value, (str, int, float)) and str(value).strip():
                        return str(value).strip()

    return ""


def _extract_detail_id_candidates(order: Dict[str, Any]) -> List[str]:
    """상세 API path에는 문서상 실제 영수증번호(receipt.number)만 사용한다."""
    receipt = _extract_receipt_number(order)
    return [receipt] if receipt else []

def _debug_receipt_candidates(order: Dict[str, Any]) -> str:
    """실제 응답에서 영수증 관련 필드명을 확인하기 위한 안전한 진단 문자열."""
    names = []
    for obj in walk_dicts(order):
        for key, value in obj.items():
            key_l = str(key).lower()
            if any(token in key_l for token in ("receipt", "order_number", "ordernumber")):
                if isinstance(value, dict):
                    subkeys = ",".join(str(k) for k in value.keys())
                    names.append(f"{key}={{ {subkeys} }}")
                else:
                    names.append(f"{key}={str(value)[:80]}")
    return " | ".join(names[:20]) if names else "없음"


def _unwrap_order_detail(payload: Any) -> Dict[str, Any]:
    """상세 API의 data/order/detail 중 실제 주문 객체를 찾아 반환."""
    if isinstance(payload, dict):
        # detail 응답은 data가 객체인 경우가 일반적이다.
        for key in ("data", "order", "detail", "result"):
            value = payload.get(key)
            if isinstance(value, dict):
                # 상품 배열을 가진 객체를 우선
                if any(k in value for k in (
                    "items", "orderItems", "order_items", "orderDetails",
                    "order_details", "details", "products", "lines", "lineItems",
                )):
                    return value
        return payload
    return {}


def get_order_detail(
    session: requests.Session,
    receipt_number: str,
) -> Dict[str, Any]:
    """영수증 번호로 판매 상세를 조회한다. 동일 영수증은 실행 중 캐시한다."""
    receipt_number = str(receipt_number or "").strip()
    if not receipt_number:
        return {}
    if receipt_number in _ORDER_DETAIL_CACHE:
        cached = _ORDER_DETAIL_CACHE[receipt_number]
        return cached if isinstance(cached, dict) else {}

    url = f"{EXTERNAL_BASE_URL}/external/{SELLMATE_DOMAIN}/order/{receipt_number}"
    last_error = ""
    for attempt in range(1, API_RETRY_COUNT + 1):
        try:
            res = session.get(url, timeout=60)
            if res.status_code == 200:
                detail = _unwrap_order_detail(res.json())
                _ORDER_DETAIL_CACHE[receipt_number] = detail
                return detail
            last_error = f"{res.status_code} {res.text[:300]}"
            if res.status_code in (400, 401, 403, 404):
                break
        except (requests.RequestException, ValueError) as exc:
            last_error = str(exc)
        if attempt < API_RETRY_COUNT:
            time.sleep(attempt * 1.5)

    print(f"  ⚠️ 상세 조회 실패 receipt={receipt_number}: {last_error}")
    _ORDER_DETAIL_CACHE[receipt_number] = {}
    return {}


def _merge_order_with_detail(order: Dict[str, Any], detail: Dict[str, Any]) -> Dict[str, Any]:
    """목록 헤더와 상세 데이터를 합친다. 상세 데이터가 상품정보를 포함하면 그대로 보존."""
    if not detail:
        return order
    merged = dict(order)
    for key, value in detail.items():
        if key not in merged or not merged.get(key):
            merged[key] = value
    # 상세에 store/transaction 등이 있으면 목록 값을 우선하되 상세도 별도 키로 보존
    merged.setdefault("_detail", detail)
    return merged


def _pick_sellmate_barcode(barcode_obj: Dict[str, Any]) -> str:
    """
    Sellmate barcode 객체에서 현재 상품코드를 선택한다.

    중요:
    이전 버전은 숫자형 EAN(880...)을 우선 선택해서
    Sellmate에서 P코드로 변경했어도 매출데이터에는 88코드가 저장됐다.

    새 우선순위:
      1) P코드(PHEKR...)
      2) 코드매핑/WMS재고에서 P코드로 변환 가능한 구형코드
      3) 정말 P코드가 없을 때만 기존 숫자 바코드 fallback
    """
    values = []
    for key in ("code", "code1", "code2", "code3", "barcode"):
        value = scalar_value(barcode_obj.get(key)).strip()
        if value and value not in values:
            values.append(value)

    # 1순위: Sellmate 응답 자체의 P코드
    for value in values:
        if is_p_code(value):
            return value

    # 2순위: 구형바코드 -> P코드 매핑
    for value in values:
        mapped = BARCODE_ALIAS_MAP.get(value)
        if mapped:
            return mapped

    # 3순위: 숫자형 바코드 fallback
    for value in values:
        compact = value.replace(" ", "").replace("-", "")
        if compact.isdigit() and 8 <= len(compact) <= 14:
            return compact

    return values[0] if values else ""


def _sellmate_line_payload(line: Dict[str, Any]) -> Dict[str, Any]:
    """ordered_unit / returned_unit을 동일한 상품 line 구조로 정규화한다."""
    nested_ordered = as_dict(line.get("ordered_unit"))
    base = nested_ordered if nested_ordered else line
    sales_unit = as_dict(base.get("sales_unit"))
    product_class = as_dict(sales_unit.get("product_class")) or as_dict(sales_unit.get("productClass"))
    barcode_obj = as_dict(sales_unit.get("barcode"))

    qty_raw = line.get("qty")
    if qty_raw in (None, ""):
        qty_raw = base.get("qty")
    try:
        qty = int(float(qty_raw or 0))
    except (TypeError, ValueError):
        qty = 0

    option_names = sales_unit.get("option_names")
    option_from_map = ""
    if isinstance(option_names, dict):
        option_from_map = first_nonempty(*option_names.values())

    return {
        "qty": qty,
        "barcode": _pick_sellmate_barcode(barcode_obj),
        "name": first_nonempty(
            product_class.get("name"),
            sales_unit.get("product_name"),
            base.get("product_name"),
        ),
        "option": first_nonempty(
            sales_unit.get("origin_option_name"),
            sales_unit.get("option_name"),
            option_from_map,
        ),
        # 반품 row는 returned_unit 자체 idx를 쓰고, 판매 row는 ordered_unit idx를 쓴다.
        "item_idx": first_nonempty(line.get("idx"), base.get("idx")),
    }


def order_to_sales(order: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Sellmate External /order 실제 스키마를 매출데이터 행으로 변환한다.

    핵심 실제 경로:
      transaction.datetime
      store.name
      receipt.number
      ordered_unit[].sales_unit.product_class.name
      ordered_unit[].sales_unit.origin_option_name
      ordered_unit[].sales_unit.barcode.code1/code2
      returned_unit[].ordered_unit.sales_unit... (반품)
    """
    transaction = as_dict(order.get("transaction"))
    order_datetime = first_nonempty(
        transaction.get("datetime"),
        order.get("datetime"),
        order.get("order_datetime"),
        transaction.get("created_at"),
        order.get("created_at"),
    )
    order_date = parse_date(order_datetime)
    if not order_date:
        order_datetime = find_recursive_date(order)
        order_date = parse_date(order_datetime)
    if not order_date:
        return []

    store = as_dict(order.get("store"))
    terminal_store = as_dict(as_dict(order.get("terminal")).get("store"))
    store_name = norm(first_nonempty(
        store.get("name"),
        terminal_store.get("name"),
        order.get("store_name"),
        order.get("storeName"),
    ))

    # 중요: receipt 객체의 idx는 영수증번호가 아니다. number만 사용한다.
    receipt_obj = as_dict(order.get("receipt"))
    receipt = first_nonempty(
        receipt_obj.get("number"),
        order.get("receipt_number"),
        order.get("receiptNumber"),
    )

    # 내부 주문 식별자는 별도 '주문번호'로 유지한다. 상세 API path에는 절대 사용하지 않는다.
    order_number = first_nonempty(
        order.get("order_number"),
        order.get("orderNumber"),
        order.get("origin_order_number"),
        order.get("originOrderNumber"),
        order.get("idx"),
    )

    order_type = norm(order.get("type")).lower()
    order_status = norm(order.get("status")).lower()
    # 실제 raw에는 반품 주문이 type=return으로 명확히 내려온다.
    # 원판매도 반품 처리 후 status=cancel이 될 수 있으므로 status=cancel만으로 반품 처리하지 않는다.
    is_return_order = order_type in ("return", "refund", "반품", "환불")
    if not order_type:
        is_return_order = any(x in order_status for x in ("return", "refund", "반품", "환불"))

    ordered_lines = order.get("ordered_unit") if isinstance(order.get("ordered_unit"), list) else []
    returned_lines = order.get("returned_unit") if isinstance(order.get("returned_unit"), list) else []

    # Sellmate 실제 구조를 최우선 사용한다.
    if is_return_order:
        raw_lines = returned_lines or ordered_lines
    else:
        raw_lines = ordered_lines

    # 혹시 다른 응답 변형이 들어올 때만 기존 범용 탐색기를 보조로 사용한다.
    if not raw_lines:
        raw_lines = list(extract_order_items(order))

    sales: List[Dict[str, Any]] = []
    for pos, raw_line in enumerate(raw_lines, start=1):
        if not isinstance(raw_line, dict):
            continue

        # 실제 Sellmate ordered_unit/returned_unit 구조
        if "sales_unit" in raw_line or "ordered_unit" in raw_line:
            line = _sellmate_line_payload(raw_line)
        else:
            # 범용 fallback
            qty_text = find_recursive_scalar(raw_line, ("qty", "quantity", "sales_qty", "salesQty"))
            try:
                qty = int(float(qty_text or 0))
            except (TypeError, ValueError):
                qty = 0
            barcode = normalize_barcode(
                find_recursive_scalar(
                    raw_line,
                    ("itemCode", "item_code", "variantCode", "variant_code",
                     "sku", "productCode", "product_code",
                     "code1", "code2", "barcode", "barcode1", "barcode2")
                )
            )
            line = {
                "qty": qty,
                "barcode": barcode,
                "name": find_recursive_scalar(raw_line, ("product_name", "productName", "product_class_name", "name")),
                "option": find_recursive_scalar(raw_line, ("origin_option_name", "option_name", "optionName")),
                "item_idx": first_nonempty(raw_line.get("idx"), pos),
            }

        qty = int(line.get("qty") or 0)
        if qty == 0:
            continue

        # 반품 수량은 raw에서 -1로 내려오는 사례가 있으므로 시트에는 절대값 + 판매구분=반품 저장.
        line_is_return = is_return_order or qty < 0
        qty = abs(qty)
        barcode = normalize_barcode(line.get("barcode"))
        if not barcode:
            continue

        sales.append({
            "date": order_date.strftime("%Y-%m-%d"),
            "store": store_name,
            "barcode": barcode,
            "name": str(line.get("name") or "").strip(),
            "option": str(line.get("option") or "").strip(),
            "qty": qty,
            "receipt": str(receipt).strip(),
            "order_number": str(order_number).strip(),
            "item_idx": str(line.get("item_idx") or pos).strip(),
            "sale_type": "반품" if line_is_return else "판매",
            "datetime": str(order_datetime).strip(),
        })

    return sales


def sale_key(sale: Dict[str, Any]) -> Tuple[str, ...]:
    return (
        sale.get("date", ""),
        sale.get("store", ""),
        sale.get("barcode", ""),
        sale.get("order_number", ""),
        sale.get("item_idx", ""),
        sale.get("sale_type", "판매"),
    )


def load_existing_sale_keys(ws: gspread.Worksheet, values: Optional[List[List[str]]] = None) -> set:
    print("🔎 기존 매출 데이터 확인 중...")
    if values is None:
        values = ws.get_all_values()
    if not values:
        print("  기존 매출 데이터: 0건")
        return set()

    header = values[0]
    aliases = {
        "date": "날짜",
        "store": "매장",
        "barcode": "바코드",
        "order": "주문번호",
        "item": "상품순번",
        "type": "판매구분",
    }
    if not all(v in header for v in aliases.values()):
        print("  ⚠️ 기존 매출 헤더가 구형 구조이므로 중복 KEY를 완전하게 만들 수 없습니다.")
        fail("기존 매출 헤더 불일치: 안전한 중복 검증 없이 추가 저장하지 않습니다.")

    idx = {k: header.index(v) for k, v in aliases.items()}
    keys = set()
    for row in values[1:]:
        try:
            keys.add((
                str(row[idx["date"]]).strip(),
                str(row[idx["store"]]).strip(),
                str(row[idx["barcode"]]).strip(),
                str(row[idx["order"]]).strip(),
                str(row[idx["item"]]).strip(),
                str(row[idx["type"]]).strip() or "판매",
            ))
        except IndexError:
            continue
    print(f"  기존 매출 데이터: {len(keys):,}건")
    return keys


def append_sales_page(ws: gspread.Worksheet, sales: List[Dict[str, Any]], seen: set) -> int:
    new_rows = []
    page_keys = set()
    for sale in sales:
        key = sale_key(sale)
        if key in seen or key in page_keys:
            continue
        page_keys.add(key)
        new_rows.append([
            sale.get("date", ""),
            sale.get("store", ""),
            sale.get("barcode", ""),
            sale.get("name", ""),
            sale.get("option", ""),
            sale.get("qty", 0),
            sale.get("receipt", ""),
            sale.get("order_number", ""),
            sale.get("item_idx", ""),
            sale.get("sale_type", "판매"),
            sale.get("datetime", ""),
        ])

    if not new_rows:
        return 0

    ws.append_rows(new_rows, value_input_option="RAW")
    seen.update(page_keys)
    return len(new_rows)


# ============================================================
# Checkpoint
# ============================================================

def get_checkpoint_ws() -> gspread.Worksheet:
    global _checkpoint_ws, _checkpoint_rows
    if _checkpoint_ws is None:
        sh = open_sheet()
        ws = ensure_worksheet(sh, CHECKPOINT_SHEET, 1000, len(CHECKPOINT_HEADER))
        ensure_header(ws, CHECKPOINT_HEADER)
        rows = ws.get_all_values()
        _checkpoint_rows = {
            tuple(row[:3]): i for i, row in enumerate(rows[1:], start=2)
            if len(row) >= 3
        }
        _checkpoint_ws = ws
    return _checkpoint_ws


def checkpoint_get(task_key: str, start_date: date, end_date: date) -> int:
    # API pagination can shift after late orders or cancels. On a new process
    # replay this completed-date range from page 1, deduping durable sale keys.
    # During an in-process 429 retry we stay on the exact same page.
    get_checkpoint_ws()
    return 1


def checkpoint_save(task_key: str, start_date: date, end_date: date, next_page: int, status: str) -> None:
    ws = get_checkpoint_ws()
    key = (task_key, start_date.isoformat(), end_date.isoformat())
    new_row = [*key, next_page, status, datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M:%S")]
    target = _checkpoint_rows.get(key)
    if target is not None:
        ws.update([new_row], f"A{target}:F{target}")
    else:
        result = ws.append_row(new_row, value_input_option="RAW")
        # Use the server's actual row, not an assumed last row.
        updated = result.get("updates", {}).get("updatedRange", "")
        import re
        match = re.search(r"!\$?A\$?(\d+):", updated)
        if not match:
            fail("체크포인트 추가 위치 확인 실패: 다음 실행에서 다시 읽습니다.")
        _checkpoint_rows[key] = int(match.group(1))


# ============================================================
# Orders API
# ============================================================

def get_sales_page(
    session: requests.Session,
    page: int,
    start_date: date,
    end_date: date,
) -> Tuple[List[Dict[str, Any]], int]:
    url = f"{EXTERNAL_BASE_URL}/external/{SELLMATE_DOMAIN}/order"
    params = {
        "page": page,
        "perPage": PER_PAGE,
        "startDate": start_date.isoformat(),
        "endDate": end_date.isoformat(),
    }

    last_error = ""
    for attempt in range(1, API_RETRY_COUNT + 1):
        try:
            res = session.get(url, params=params, timeout=90)
            print(
                f"  📡 매출 API page={page} "
                f"기간={start_date}~{end_date} 응답: {res.status_code}"
            )
            if res.status_code == 200:
                # [1단계] Sellmate가 돌려준 HTTP body 원문을 먼저 저장한다.
                raw_path = _raw_order_path(start_date, end_date, page)
                save_raw_response(raw_path, res.content)
                print(f"  💾 원본 응답 저장: {raw_path} ({len(res.content):,} bytes)")

                # [2단계] 저장된 원본 파일을 다시 읽어서 JSON 파싱/가공한다.
                payload = load_raw_json(raw_path)
                orders = find_list_payload(payload)
                last_page = get_last_page(payload, len(orders))
                if len(orders) == PER_PAGE:
                    # 문서의 meta가 없더라도 다음 페이지를 계속 탐색할 수 있도록 함.
                    last_page = max(last_page, page + 1)
                return orders, last_page

            last_error = f"{res.status_code} {res.text[:500]}"
            if res.status_code in (401, 403):
                raise RuntimeError(last_error)
        except (requests.RequestException, ValueError, RuntimeError) as exc:
            last_error = str(exc)
        if attempt < API_RETRY_COUNT:
            time.sleep(attempt * 3)
    fail(f"매출 API 조회 실패 (page={page}): {last_error}")


def sync_sales(session: requests.Session, sales_ws: gspread.Worksheet, existing_keys: set) -> bool:
    today = get_today()
    if existing_keys:
        first_start = today - timedelta(days=SALES_RANGE_DAYS - 1)
        print(f"🔄 증분 보정 조회: {first_start} ~ {today}")
    else:
        try:
            first_start = datetime.strptime(SALES_HISTORY_START, "%Y-%m-%d").date()
        except ValueError:
            fail(f"SALES_HISTORY_START_DATE 형식 오류: {SALES_HISTORY_START}")
        print(f"🆕 최초 전체 이력 수집: {first_start} ~ {today}")

    seen = set(existing_keys)
    known_dates = {key[0] for key in existing_keys}
    current = first_start
    total_new = 0

    while current <= today:
        end = current
        task_key = f"sales_v3:{SELLMATE_DOMAIN}"
        page = checkpoint_get(task_key, current, end)
        checkpoint_save(task_key, current, end, page, "진행중")

        print("================================")
        print(f"📅 기간 조회: {current} ~ {end}")
        print(f"  ▶ 재개 페이지: {page}")

        range_orders = 0
        range_new = 0
        while True:
            orders, last_page = get_sales_page(session, page, current, end)
            if not orders:
                if page == 1 and current.isoformat() in known_dates:
                    fail(f"기존 거래일 {current}의 API 응답이 비었습니다. 판매속도 갱신을 중단합니다.")
                checkpoint_save(task_key, current, end, 1, "완료")
                break

            range_orders += len(orders)
            sales = []

            detail_lookups = 0
            detail_converted = 0

            for order_index, order in enumerate(orders):
                converted = order_to_sales(order)

                # 중요: /order 목록 API가 주문 헤더만 반환하는 경우
                # /order/{receipt_number} 상세 API는 실제 영수증번호가 확인된 경우에만 조회한다.
                if not converted:
                    detail_candidates = _extract_detail_id_candidates(order)
                    for detail_id in detail_candidates:
                        detail_lookups += 1
                        detail = get_order_detail(session, detail_id)
                        if detail:
                            merged = _merge_order_with_detail(order, detail)
                            converted = order_to_sales(merged)
                            if converted:
                                detail_converted += len(converted)
                                break

                if any(sale.get("date") != current.isoformat() for sale in converted):
                    fail(f"조회일 {current} 외 거래가 응답에 포함되어 중단합니다.")
                sales.extend(converted)

                # 최초 실패 샘플은 한 번만 출력한다.
                if page == 1 and order_index < 3 and not converted:
                    print("  ⚠️ 주문 변환 실패 샘플:")
                    print(json.dumps(order, ensure_ascii=False, default=str)[:3500])

            if detail_lookups:
                print(
                    f"  🔍 상세 API 조회 {detail_lookups:,}건 / "
                    f"상세에서 변환 성공 {detail_converted:,}행"
                )

            new_count = append_sales_page(sales_ws, sales, seen)
            range_new += new_count
            total_new += new_count
            print(
                f"  📄 page {page} / 주문 {len(orders):,}건 / "
                f"변환 {len(sales):,}건 / 신규 {new_count:,}건"
            )

            next_page = page + 1
            if len(orders) < PER_PAGE:
                checkpoint_save(task_key, current, end, 1, "완료")
                break
            if last_page > 0 and page >= last_page:
                checkpoint_save(task_key, current, end, 1, "완료")
                break

            checkpoint_save(task_key, current, end, next_page, "진행중")
            page = next_page

        print(f"  ✅ 기간 완료: 주문 {range_orders:,}건 / 신규 {range_new:,}건")
        current = end + timedelta(days=1)

    print("================================")
    print(f"📥 이번 실행 신규 매출 저장: {total_new:,}건")
    return True


# ============================================================
# 7-day velocity
# ============================================================

def calculate_7day_velocity() -> None:
    sh = open_sheet()
    try:
        sales_ws = sh.worksheet(SALES_SHEET)
    except gspread.WorksheetNotFound:
        fail("매출데이터 시트가 없어 판매속도를 갱신할 수 없습니다.")

    ws = ensure_worksheet(sh, VELOCITY_SHEET, 10000, len(VELOCITY_HEADER))
    ensure_header(ws, VELOCITY_HEADER)

    values = sales_ws.get_all_values()
    if len(values) <= 1:
        fail("매출 데이터가 없어 판매속도를 갱신할 수 없습니다.")

    header = values[0]
    required = ["날짜", "매장", "바코드", "상품명", "옵션명", "판매수량", "판매구분"]
    if not all(x in header for x in required):
        fail("판매속도 계산에 필요한 헤더가 없습니다.")

    idx = {x: header.index(x) for x in required}
    today = get_today()
    start = today - timedelta(days=SALES_AVERAGE_DAYS - 1)
    summary: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for row in values[1:]:
        if len(row) <= max(idx.values()):
            continue
        d = parse_date(row[idx["날짜"]])
        if not d or d < start or d > today:
            continue
        store = row[idx["매장"]].strip()
        barcode = normalize_barcode(row[idx["바코드"]])
        if not store or not barcode:
            continue
        try:
            qty = int(float(row[idx["판매수량"]] or 0))
        except (ValueError, TypeError):
            qty = 0
        if row[idx["판매구분"]].strip() == "반품":
            qty = -qty

        key = (store, barcode)
        if key not in summary:
            summary[key] = {
                "store": store,
                "barcode": barcode,
                "name": row[idx["상품명"]],
                "option": row[idx["옵션명"]],
                "qty": 0,
            }
        summary[key]["qty"] += qty

    output = [VELOCITY_HEADER]
    for item in sorted(summary.values(), key=lambda x: (x["store"], x["barcode"])):
        qty = int(item["qty"])
        output.append([
            today.isoformat(),
            f"{start.isoformat()} ~ {today.isoformat()}",
            item["store"],
            item["barcode"],
            item["name"],
            item["option"],
            qty,
            round(qty / SALES_AVERAGE_DAYS, 2),
            SALES_AVERAGE_DAYS,
        ])

    if len(output) <= 1:
        fail("판매속도 집계가 비어 있습니다. 기존 결과를 보존합니다.")
    old_rows = ws.get("A:I")
    # One atomic values update, including blanks for any old trailing rows.
    # No clear-before-write gap for the site.
    row_count = max(len(old_rows), len(output))
    payload = output + [[""] * len(VELOCITY_HEADER) for _ in range(row_count - len(output))]
    ws.update(payload, f"A1:I{row_count}", value_input_option="RAW")
    actual = ws.get(f"A1:I{row_count}", value_render_option="UNFORMATTED_VALUE")
    while actual and not any(str(cell).strip() for cell in actual[-1]):
        actual.pop()
    if list(actual) != output:
        fail("판매속도 실제 시트 검증 불일치: 완료 처리하지 않습니다.")
    print(f"📈 판매속도 {len(output) - 1:,}개 상품 계산 및 시트 검증 완료: {today}")


# ============================================================
# Daily log
# ============================================================

def check_daily_done() -> bool:
    if FORCE_SYNC:
        print("⚡ 강제 실행 모드")
        return False
    sh = open_sheet()
    ws = ensure_worksheet(sh, SYNC_LOG_SHEET, 100, len(SYNC_LOG_HEADER))
    ensure_header(ws, SYNC_LOG_HEADER)
    values = ws.get_all_values()
    today = get_today().isoformat()
    for row in values[1:]:
        if row and row[0] == today and len(row) >= 3 and row[2] == "완료":
            print("⏭️ 오늘 이미 동기화가 완료되어 종료합니다.")
            return True
    return False


def write_daily_log(stock_ok: bool, sales_ok: bool) -> None:
    sh = open_sheet()
    ws = ensure_worksheet(sh, SYNC_LOG_SHEET, 100, len(SYNC_LOG_HEADER))
    ensure_header(ws, SYNC_LOG_HEADER)
    ws.append_row([
        get_today().isoformat(),
        "완료" if stock_ok else "건너뜀",
        "완료" if sales_ok else "실패",
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    ], value_input_option="RAW")


# ============================================================
# MAIN
# ============================================================

def main() -> None:
    print("========================================")
    print("🚀 헤트라스 셀메이트 EXTERNAL API 동기화 시작")
    print("========================================")
    validate_config()

    if check_daily_done():
        return

    # 구형 88코드 -> 현재 P코드 매핑을 먼저 로드
    load_barcode_alias_map()

    session = issue_external_token()
    store_map = get_store_list(session)

    stock_ok = False if SALES_ONLY else sync_stock(session, store_map)
    if not stock_ok:
        print("⚠️ 재고 동기화는 건너뜁니다. 매출 동기화는 계속 진행합니다.")

    sh = open_sheet()
    sales_ws = ensure_worksheet(sh, SALES_SHEET, 200000, len(SALES_HEADER))
    ensure_header(sales_ws, SALES_HEADER)

    # 기존 최근 14일 데이터도 먼저 P코드로 보정
    raw_values = sales_ws.get_all_values()
    normalize_recent_sales_barcodes(sales_ws, SALES_RANGE_DAYS, raw_values)
    existing_keys = load_existing_sale_keys(sales_ws, raw_values)
    del raw_values

    sales_ok = False
    try:
        sales_ok = sync_sales(session, sales_ws, existing_keys)
    except Exception as exc:
        print(f"⚠️ 매출 동기화 실패: {exc}")
        print("ℹ️ 체크포인트가 저장되어 다음 실행에서 중단된 페이지부터 재개합니다.")

    if sales_ok:
        calculate_7day_velocity()
        write_daily_log(stock_ok, True)
        print("========================================")
        print("✅ 매출 동기화 및 7일 판매속도 계산 완료")
        print("========================================")
    else:
        print("========================================")
        print("⚠️ 매출이 완료되지 않아 오늘 완료 로그를 기록하지 않습니다.")
        print("========================================")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
