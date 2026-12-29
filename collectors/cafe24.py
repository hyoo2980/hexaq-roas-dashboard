import base64
import time
from datetime import date, timedelta

import requests

import config
from config import (
    CAFE24_CLIENT_ID,
    CAFE24_CLIENT_SECRET,
    CAFE24_MALL_ID,
    CAFE24_TARGET_KEYWORD,
)

API_BASE = f"https://{CAFE24_MALL_ID}.cafe24api.com/api/v2"

_token_cache = {"access_token": None}


def _basic_auth_header():
    raw = f"{CAFE24_CLIENT_ID}:{CAFE24_CLIENT_SECRET}".encode("utf-8")
    return base64.b64encode(raw).decode("utf-8")


def _refresh_access_token():
    """Uses the current refresh token to get a new access token, and persists
    the rotated refresh token back to .env (Cafe24 issues a new one each time).
    Reads the refresh token fresh from .env on disk rather than the cached
    config module attribute -- the daily pipeline (cron) and this long-running
    watcher process both refresh independently, and whichever ran most recently
    has already rotated the token on disk, invalidating any stale in-memory copy."""
    current_refresh_token = config.get_env_value("CAFE24_REFRESH_TOKEN", config.CAFE24_REFRESH_TOKEN)
    resp = requests.post(
        f"{API_BASE}/oauth/token",
        headers={
            "Authorization": f"Basic {_basic_auth_header()}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "grant_type": "refresh_token",
            "refresh_token": current_refresh_token,
        },
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()

    config.CAFE24_REFRESH_TOKEN = data["refresh_token"]
    config.update_env_value("CAFE24_REFRESH_TOKEN", data["refresh_token"])
    # access token + 만료시각도 저장 → 클라우드 워처가 재사용 가능 (2시간마다만 rotate)
    config.update_env_value("CAFE24_ACCESS_TOKEN", data["access_token"])
    config.update_env_value("CAFE24_ACCESS_TOKEN_EXPIRES_AT", data["expires_at"])

    _token_cache["access_token"] = data["access_token"]
    return data["access_token"]


def _get_access_token():
    if _token_cache["access_token"]:
        return _token_cache["access_token"]
    return _refresh_access_token()


def _get(path: str, params: dict):
    token = _get_access_token()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    resp = requests.get(f"{API_BASE}{path}", headers=headers, params=params, timeout=30)
    if resp.status_code == 401:
        token = _refresh_access_token()
        headers["Authorization"] = f"Bearer {token}"
        resp = requests.get(f"{API_BASE}{path}", headers=headers, params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def fetch_orders(date: str):
    """date: YYYY-MM-DD (KST). Returns list of order entries paid on that day,
    each including an "items" list (embed=items)."""
    orders = []
    offset = 0
    limit = 100
    while True:
        data = _get(
            "/admin/orders",
            {
                "start_date": date,
                "end_date": date,
                "date_type": "order_date",
                "embed": "items,buyer",
                "limit": limit,
                "offset": offset,
            },
        )
        page_orders = data.get("orders", [])
        if not page_orders:
            break
        orders.extend(page_orders)
        if len(page_orders) < limit:
            break
        offset += limit
    return orders


def _is_target_item(item: dict) -> bool:
    """If CAFE24_TARGET_KEYWORD is unset, every item counts. Otherwise only line
    items whose product_name contains the keyword are counted."""
    if not CAFE24_TARGET_KEYWORD:
        return True
    return CAFE24_TARGET_KEYWORD in item.get("product_name", "")


def alert_amount(o: dict) -> float:
    """주문 알림에 표시할 실제 결제금액. 네이버페이 포인트/머니로 결제한 몫은
    payment_amount에 빠지고 naver_point에 따로 담겨 오므로 더해야 한다."""
    amount = float(o.get("actual_order_amount", {}).get("payment_amount") or 0)
    if o.get("canceled") != "T":
        amount += float(o.get("naver_point") or 0)
    return amount


def pending_amount(o: dict) -> float:
    """입금 전(무통장 등) 주문의 입금 예정 금액. 결제가 끝난 주문은 0."""
    if o.get("paid") != "F" or o.get("canceled") == "T":
        return 0.0
    return float(o.get("actual_order_amount", {}).get("total_amount_due") or 0)


_HISTORY_WINDOWS = 4    # 89일씩 4번 = 최근 약 1년 (API가 한 번에 3개월까지만 허용)


def repeat_order_number(o: dict) -> int:
    """이 주문이 같은 휴대폰 번호의 몇 번째 주문인지 (최근 1년). 2 이상이면 재구매.
    취소·미입금 주문은 세지 않는다. 확인할 수 없으면 0 -- 알림은 그대로 나가야 한다."""
    phone = (o.get("buyer") or {}).get("cellphone")
    if not phone:
        return 0
    previous = 0
    end = date.fromisoformat(o["order_id"][:4] + "-" + o["order_id"][4:6] + "-" + o["order_id"][6:8])
    try:
        for _ in range(_HISTORY_WINDOWS):
            start = end - timedelta(days=89)
            params = {"start_date": start.isoformat(), "end_date": end.isoformat(),
                      "date_type": "order_date", "buyer_cellphone": phone, "limit": 100}
            try:
                data = _get("/admin/orders", params)
            except requests.HTTPError as e:
                if e.response.status_code != 429:
                    raise
                time.sleep(2)  # 호출 한도 -- 한 번만 재시도
                data = _get("/admin/orders", params)
            previous += sum(
                1 for p in data.get("orders", [])
                if p["order_id"] < o["order_id"] and p.get("canceled") != "T" and p.get("paid") != "F"
            )
            end = start - timedelta(days=1)
    except Exception as e:
        # 예외 메시지에는 전화번호가 담긴 URL이 있으므로 종류만 남긴다
        print(f"[WARN] 재구매 조회 실패 ({type(e).__name__}) -- 표시 없이 알림")
        return 0
    return previous + 1


def _payment_total(amount_info: dict) -> float:
    order_price = float(amount_info.get("order_price_amount", 0))
    shipping_fee = float(amount_info.get("shipping_fee", 0))
    coupon = float(amount_info.get("coupon_discount_price", 0)) + float(
        amount_info.get("coupon_shipping_fee_amount", 0)
    )
    other_discount = (
        float(amount_info.get("membership_discount_amount", 0))
        + float(amount_info.get("set_product_discount_amount", 0))
        + float(amount_info.get("shipping_fee_discount_amount", 0))
        + float(amount_info.get("app_discount_amount", 0))
    )
    return order_price + shipping_fee - coupon - other_discount


def summarize_daily_sales(date: str):
    """Returns (order_count, item_quantity, sales_amount) for the given date.
    If CAFE24_TARGET_KEYWORD is set, counts ONLY orders that are 100% target-product
    line items (mixed orders are excluded entirely rather than prorated).
    sales_amount is the pre-refund payment total, computed from initial_order_amount."""
    orders = fetch_orders(date)
    order_count = 0
    item_quantity = 0
    sales_amount = 0.0
    for o in orders:
        items = o.get("items", [])
        target_items = [i for i in items if _is_target_item(i)]
        if not target_items or len(target_items) != len(items):
            continue
        order_count += 1
        item_quantity += sum(int(i.get("quantity", 1)) for i in target_items)
        sales_amount += _payment_total(o.get("initial_order_amount", {}))
    return order_count, item_quantity, sales_amount


def fetch_refunds(refund_date_since: str, refund_date_until: str):
    """Returns raw refund entries whose refund_date falls in the given range.
    Each entry carries its original order_date for bucketing."""
    refunds = []
    offset = 0
    limit = 100
    while True:
        data = _get(
            "/admin/refunds",
            {
                "start_date": refund_date_since,
                "end_date": refund_date_until,
                "date_type": "refund_date",
                "limit": limit,
                "offset": offset,
            },
        )
        page = data.get("refunds", [])
        if not page:
            break
        refunds.extend(page)
        if len(page) < limit:
            break
        offset += limit
    return refunds


def refund_totals_by_order_date(refund_date_since: str, refund_date_until: str) -> dict:
    """Scans refunds processed in the given range and buckets refund amounts by
    each refund's original order_date (YYYY-MM-DD)."""
    refunds = fetch_refunds(refund_date_since, refund_date_until)
    totals = {}
    for r in refunds:
        order_date = r["order_date"][:10]
        totals[order_date] = totals.get(order_date, 0.0) + float(r.get("actual_refund_amount", 0))
    return totals
