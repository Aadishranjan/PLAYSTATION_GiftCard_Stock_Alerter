"""HGWorld PlayStation wallet top-up stock monitor."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from decimal import Decimal, InvalidOperation
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

MODULES_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = MODULES_DIR.parent
load_dotenv(PROJECT_ROOT / ".env")
POLL_SECONDS = max(60, int(os.getenv("POLL_SECONDS", "60")))
ALERT_REPEAT_SECONDS = 5 * 60
LOCAL_TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata"))
STATE_FILE = PROJECT_ROOT / "data" / "hgworld_stock_state.json"
log = logging.getLogger("hgworld-stock")

PRODUCTS = (
    "https://hgworld.in/shop/rs-1000-playstation-network-wallet-top-up-psn-card-india-only-same-day-delivery-on-whatsapp-copy/",
    "https://hgworld.in/shop/rs-2000-playstation-network-wallet-top-up-psn-card-india-only-instant-delivery-on-whatsapp/",
    "https://hgworld.in/shop/rs-3000-playstation-network-wallet-top-up-psn-card-india-only-same-day-delivery-on-whatsapp/",
    "https://hgworld.in/shop/rs-4000-playstation-network-wallet-top-up-psn-card-india-only-same-day-delivery-on-whatsapp/",
    "https://hgworld.in/shop/rs-5000-playstation-network-wallet-top-up-psn-card-india-only-same-day-delivery-on-whatsapp/",
    "https://hgworld.in/shop/rs-8000-psn-playstation-network-wallet-india-only/",
    "https://hgworld.in/shop/rs-7000-playstation-top-up-psn-card-india-only/",
)

Stock = Literal["in_stock", "out_of_stock", "unknown"]
AlertSender = Callable[[str], Awaitable[None]]


@dataclass
class ProductCheck:
    url: str
    title: str
    price: str
    stock: Stock
    detail: str


def _read_state() -> dict[str, object]:
    try:
        value = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(state: dict[str, object]) -> None:
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
    temporary.replace(STATE_FILE)


def _read_record(value: object) -> tuple[str | None, datetime | None]:
    if isinstance(value, str):
        return value, None
    if isinstance(value, dict):
        timestamp = value.get("last_alert_at")
        try:
            parsed = datetime.fromisoformat(timestamp) if isinstance(timestamp, str) else None
        except ValueError:
            parsed = None
        return value.get("status"), parsed
    return None, None


def _fetch_product(url: str) -> ProductCheck:
    slug = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    api_url = "https://hgworld.in/wp-json/wc/store/v1/products?" + urlencode({"slug": slug})
    request = Request(api_url, headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=20) as response:
            products = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        return ProductCheck(url, "PlayStation wallet top-up", "Unknown", "unknown", f"Store API HTTP {exc.code}")
    except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
        return ProductCheck(url, "PlayStation wallet top-up", "Unknown", "unknown", f"Store API error: {type(exc).__name__}")

    if not isinstance(products, list) or not products or not isinstance(products[0], dict):
        return ProductCheck(url, "PlayStation wallet top-up", "Unknown", "unknown", "Store API returned no product for this slug")

    product = products[0]
    title = str(product.get("name") or "PlayStation wallet top-up")
    prices = product.get("prices") if isinstance(product.get("prices"), dict) else {}
    raw_price = prices.get("price")
    currency = str(prices.get("currency_symbol") or prices.get("currency_code") or "")
    try:
        minor_unit = int(prices.get("currency_minor_unit", 2))
        amount = Decimal(str(raw_price)).scaleb(-minor_unit)
        price = f"{currency}{amount:,.{minor_unit}f}"
    except (InvalidOperation, TypeError, ValueError):
        price = "Unknown"

    is_in_stock = product.get("is_in_stock")
    if is_in_stock is True:
        stock, detail = "in_stock", "HGWorld Store API says available"
    elif is_in_stock is False:
        stock, detail = "out_of_stock", "HGWorld Store API says unavailable"
    else:
        stock, detail = "unknown", "Store API did not provide stock status"
    return ProductCheck(url, title, price, stock, detail)


async def _check(url: str) -> ProductCheck:
    return await asyncio.to_thread(_fetch_product, url)


def _alert(product: ProductCheck) -> str:
    checked = datetime.now(LOCAL_TIMEZONE).strftime("%d %b %Y, %I:%M:%S %p IST")
    return (
        "<b>PlayStation gift card is in stock!</b>\n\n"
        "<b>Store:</b> <i>HGWorld</i>\n"
        f"<b>Product:</b> <i>{product.title}</i>\n"
        f"<b>Price:</b> <i>{product.price}</i>\n"
        f"<b>Link:</b> <i>{product.url}</i>\n"
        f"<b>Checked:</b> <i>{checked}</i>"
    )


async def monitor_hgworld(send_alert: AlertSender) -> None:
    state = _read_state()
    while True:
        for url in PRODUCTS:
            result = await _check(url)
            log.info("HGWorld | %s | %s | price=%s | %s", result.stock.upper(), result.title, result.price, result.detail)
            previous, last_alert_at = _read_record(state.get(url))
            now = datetime.now(LOCAL_TIMEZONE)
            due = last_alert_at is None or (now - last_alert_at).total_seconds() >= ALERT_REPEAT_SECONDS
            if result.stock == "in_stock" and (previous != "in_stock" or due):
                try:
                    await send_alert(_alert(result))
                except Exception:
                    log.exception("Telegram alert failed; will retry next cycle")
                else:
                    state[url] = {"status": "in_stock", "last_alert_at": now.isoformat(timespec="seconds")}
                    _save_state(state)
            elif result.stock == "out_of_stock":
                state[url] = "out_of_stock"
                _save_state(state)
            await asyncio.sleep(2)
        await asyncio.sleep(POLL_SECONDS)
