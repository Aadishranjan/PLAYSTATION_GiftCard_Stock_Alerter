"""Amazon India PlayStation gift-card stock checker using direct HTTP scraping."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Literal
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests
from dotenv import load_dotenv


MODULES_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = MODULES_DIR.parent
load_dotenv(PROJECT_ROOT / ".env")

PRODUCTS = (
    ("https://amzn.in/d/0i7ts8mz", 2000),
    ("https://amzn.in/d/0hmHMwGe", 4000),
)
AMAZON_HOME = "https://www.amazon.in/"
AMAZON_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "accept-language": "en-IN,en;q=0.9",
    # The linked scraper pairs Safari TLS impersonation with a current Safari UA.
    "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Safari/605.1.15",
}
STATE_FILE = PROJECT_ROOT / "data" / "amazon_stock_state.json"
POLL_SECONDS = max(60, int(os.getenv("POLL_SECONDS", "60")))
LOCAL_TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata"))
log = logging.getLogger("amazon-stock")
_session_lock = threading.Lock()
_session: curl_requests.Session | None = None
_session_warmed = False

Stock = Literal["in_stock", "out_of_stock", "unknown"]
AlertSender = Callable[[str], Awaitable[None]]


@dataclass
class ProductCheck:
    url: str
    title: str
    price: str
    stock: Stock
    detail: str = ""


def _read_state() -> dict[str, str]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError):
        log.warning("Could not read saved stock state; starting with an empty state")
        return {}


def _save_state(state: dict[str, str]) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = STATE_FILE.with_name(f"{STATE_FILE.stem}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
        temporary.replace(STATE_FILE)
    except OSError as exc:
        # State persistence is best effort; filesystem contention must not kill polling.
        log.warning("Could not save Amazon stock state; continuing in memory: %s", exc)


def _amazon_page(url: str) -> tuple[str, BeautifulSoup]:
    """Use the linked scraper's warmed, persistent curl_cffi session pattern."""
    global _session, _session_warmed
    with _session_lock:
        if _session is None:
            _session = curl_requests.Session(impersonate="safari17_0", timeout=35)
            _session.cookies.set("i18n-prefs", "INR", domain=".amazon.in")
            _session.cookies.set("lc-acbin", "en_IN", domain=".amazon.in")
        session = _session

        if not _session_warmed:
            warm = session.get(AMAZON_HOME, headers=AMAZON_HEADERS)
            _follow_shopping_form(session, warm)
            _session_warmed = True

        response = session.get(url, headers={**AMAZON_HEADERS, "referer": AMAZON_HOME})
        # Amazon may return a lightweight "continue shopping" page before the
        # actual listing. The linked scraper submits this no-captcha form and retries.
        for _ in range(2):
            if not _follow_shopping_form(session, response):
                break
            response = session.get(url, headers={**AMAZON_HEADERS, "referer": AMAZON_HOME})

        final_url = str(response.url)
        host = (urlparse(final_url).hostname or "").lower()
        if host not in {"amazon.in", "www.amazon.in"}:
            raise ValueError("Amazon short link did not resolve to Amazon India")
        if response.status_code >= 400:
            raise ValueError(f"Amazon returned HTTP {response.status_code}")
        return final_url, BeautifulSoup(response.text or "", "html.parser")


def _reset_session() -> None:
    global _session, _session_warmed
    with _session_lock:
        if _session is not None:
            _session.close()
        _session = None
        _session_warmed = False


def _follow_shopping_form(session: curl_requests.Session, response: object) -> bool:
    page = BeautifulSoup(getattr(response, "text", "") or "", "html.parser")
    form = page.find("form", action=re.compile(r"/errors_page/validateCaptcha", re.I))
    if form is None:
        return False
    action = form.get("action")
    if not isinstance(action, str):
        return False
    fields = {
        str(item.get("name")): str(item.get("value", ""))
        for item in form.select("input[type='hidden'][name]")
    }
    session.get(
        urljoin(str(getattr(response, "url", AMAZON_HOME)), action),
        params=fields,
        headers={**AMAZON_HEADERS, "referer": str(getattr(response, "url", AMAZON_HOME))},
    )
    return True


def _availability(soup: BeautifulSoup) -> tuple[Stock, str]:
    # Match the linked scraper's #availability-first stock extraction; unrelated
    # page copy such as recommendations or shortcut labels must not count.
    node = soup.select_one("#availability")
    status = " ".join(node.stripped_strings) if node else ""
    text = status.lower()
    if not text:
        return "unknown", "Amazon page did not expose #availability"
    if any(marker in text for marker in ("currently unavailable", "unavailable", "out of stock", "not available")):
        return "out_of_stock", status
    if any(marker in text for marker in ("in stock", "only", "usually ships", "available")):
        return "in_stock", status
    return "unknown", status


def _page_price(soup: BeautifulSoup) -> str:
    selectors = (
        "#apex_desktop .priceToPay .a-offscreen",
        "#corePriceDisplay_desktop_feature_div .a-price:not([data-a-strike='true']) .a-offscreen",
        "#corePrice_feature_div .a-price:not([data-a-strike='true']) .a-offscreen",
        "#corePrice_desktop .a-price:not([data-a-strike='true']) .a-offscreen",
    )
    for selector in selectors:
        node = soup.select_one(selector)
        value = " ".join(node.stripped_strings) if node else ""
        if value and any(char.isdigit() for char in value):
            return value
    return "Unknown"


def check_product(url: str, amount: int) -> ProductCheck:
    fallback_title = f"PlayStation Store Gift Card ₹{amount:,}"
    try:
        final_url, soup = _amazon_page(url)
        title_node = soup.select_one("#productTitle")
        title = " ".join(title_node.stripped_strings) if title_node else fallback_title
        stock, detail = _availability(soup)
        return ProductCheck(final_url, title, _page_price(soup), stock, detail)
    except Exception as exc:
        _reset_session()
        return ProductCheck(url, fallback_title, "Unknown", "unknown", f"Amazon scrape failed: {type(exc).__name__}: {exc}")


def _format_alert(product: ProductCheck) -> str:
    now = datetime.now(LOCAL_TIMEZONE).strftime("%d %b %Y, %I:%M:%S %p IST")
    return (
        "<b>PlayStation gift card is in stock!</b>\n\n"
        "<b>Store:</b> <i>Amazon India</i>\n"
        f"<b>Product:</b> <i>{product.title}</i>\n"
        f"<b>Price:</b> <i>{product.price}</i>\n"
        f"<b>Link:</b> <i>{product.url}</i>\n"
        f"<b>Checked:</b> <i>{now}</i>"
    )


async def monitor_stock(send_alert: AlertSender) -> None:
    """Poll Amazon directly and alert on a confirmed restock."""
    state = _read_state()
    while True:
        for url, amount in PRODUCTS:
            result = await asyncio.to_thread(check_product, url, amount)
            log.info(
                "Amazon India | %s | %s | price=%s | %s",
                result.stock.upper(), result.title, result.price, result.detail,
            )
            previous = state.get(url)

            if result.stock == "in_stock" and previous != "in_stock":
                try:
                    await send_alert(_format_alert(result))
                    log.info("Sent in-stock alert for %s", url)
                except Exception:
                    log.exception("Telegram alert failed; will retry next check")
                    await asyncio.sleep(2)
                    continue

            if result.stock in ("in_stock", "out_of_stock"):
                state[url] = result.stock
                _save_state(state)

            await asyncio.sleep(2)

        await asyncio.sleep(POLL_SECONDS)
