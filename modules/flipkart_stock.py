"""Flipkart PlayStation gift-card stock monitor."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright


MODULES_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = MODULES_DIR.parent
load_dotenv(PROJECT_ROOT / ".env")
POLL_SECONDS = max(60, int(os.getenv("POLL_SECONDS", "60")))
ALERT_REPEAT_SECONDS = 5 * 60
LOCAL_TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata"))
STATE_FILE = PROJECT_ROOT / "data" / "flipkart_stock_state.json"
COOKIE_FILE = PROJECT_ROOT / "cookies" / "www.flipkart.com_cookies.txt"
log = logging.getLogger("flipkart-stock")

PRODUCTS = (
    "https://www.flipkart.com/sony-interactive-entertainment-europe-rs-3000-playstation-store-gift-card-digital-voucher-delivery-email/p/itma3cec289dd512",
    "https://www.flipkart.com/sony-interactive-entertainment-rs-5000-playstation-store-gift-card/p/itm5b2422845fb13",
    "https://www.flipkart.com/playstation-rs-1000-inr-gift-card/p/itm3d59225ae5e13",
    "https://www.flipkart.com/playstation-rs-2000-inr-gift-card/p/itmd41e56cc4ca04",
    "https://www.flipkart.com/sony-interactive-entertainment-europe-playstation-store-gift-card-4000-inr/p/itm5cb36d77285f5",
    "https://www.flipkart.com/playstation-rs-9000-store-gift-card/p/itm9a5cc90ee3729",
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


def _read_state() -> dict[str, str]:
    try:
        value = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(state: dict[str, str]) -> None:
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
    temporary.replace(STATE_FILE)


def _load_flipkart_cookies() -> list[dict[str, object]]:
    """Load the Netscape-format cookie export without logging cookie values."""
    try:
        lines = COOKIE_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        log.warning("Flipkart cookie file is missing; purchase verification will be unavailable")
        return []

    cookies: list[dict[str, object]] = []
    now = int(time.time())
    for line in lines:
        http_only = line.startswith("#HttpOnly_")
        if http_only:
            line = line[len("#HttpOnly_"):]
        elif not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            continue
        domain, _include_subdomains, path, secure, expires, name, value = fields
        normalized_domain = domain.lstrip(".").lower()
        if normalized_domain != "flipkart.com" and not normalized_domain.endswith(".flipkart.com"):
            continue
        try:
            expiry = int(expires)
        except ValueError:
            continue
        if expiry > 0 and expiry <= now:
            continue
        cookie: dict[str, object] = {
            "domain": domain,
            "path": path or "/",
            "name": name,
            "value": value,
            "secure": secure.upper() == "TRUE",
            "httpOnly": http_only,
        }
        if expiry > 0:
            cookie["expires"] = expiry
        cookies.append(cookie)
    if not cookies:
        log.warning("No unexpired Flipkart cookies found; purchase verification will be unavailable")
    return cookies


def _read_stock_record(value: object) -> tuple[str | None, datetime | None]:
    """Read both legacy string states and timestamped in-stock records."""
    if isinstance(value, str):
        return value, None
    if isinstance(value, dict):
        stock = value.get("status")
        timestamp = value.get("last_alert_at")
        if isinstance(timestamp, str):
            try:
                return stock, datetime.fromisoformat(timestamp)
            except ValueError:
                pass
        return stock, None
    return None, None


def _structured_product(soup: BeautifulSoup) -> tuple[str, str, str]:
    """Return structured product title, price, and availability when present."""
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            payload = json.loads(script.string or script.get_text())
        except (TypeError, json.JSONDecodeError):
            continue
        candidates = payload if isinstance(payload, list) else [payload]
        for item in candidates:
            if not isinstance(item, dict):
                continue
            graph = item.get("@graph", [])
            candidates.extend(entry for entry in graph if isinstance(entry, dict))
            if item.get("@type") == "Product" or "offers" in item:
                offers = item.get("offers", {})
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                if not isinstance(offers, dict):
                    offers = {}
                return (
                    str(item.get("name", "")),
                    str(offers.get("price", "")),
                    str(offers.get("availability", "")),
                )
    return "", "", ""


def _classify(soup: BeautifulSoup, structured_availability: str = "") -> tuple[Stock, str]:
    text = " ".join(soup.stripped_strings).lower()
    availability = structured_availability.lower()
    blocked = ("captcha", "verify you are", "robot or human", "access denied")
    if any(term in text for term in blocked):
        return "unknown", "Flipkart returned an access check"

    unavailable = (
        "currently unavailable", "out of stock", "sold out", "not available",
        "coming soon",
    )
    if any(term in text for term in unavailable) or any(term in availability for term in ("outofstock", "soldout", "discontinued")):
        return "out_of_stock", "Flipkart page says unavailable"

    if any(term in availability for term in ("instock", "limitedavailability", "presale")):
        return "in_stock", "Flipkart structured data says available"

    # Flipkart's visible product actions are the clearest positive signal.
    buttons = soup.select("button, input[type='button'], input[type='submit']")
    for button in buttons:
        label = " ".join(
            str(button.get(key, "")) for key in ("aria-label", "title", "value")
        ) + " " + button.get_text(" ", strip=True)
        label = label.lower()
        if any(term in label for term in ("add to cart", "buy now", "buy this")):
            if "disabled" not in button.attrs and button.get("aria-disabled") != "true":
                return "in_stock", "Enabled purchase button found"

    if "in stock" in text:
        return "in_stock", "Flipkart page says in stock"
    # A seller and delivery estimate can remain visible when purchase is
    # blocked until login or checkout. They are not enough to confirm stock.
    return "unknown", "No active purchase control or structured stock signal found"


async def _confirm_buy(page: Page) -> tuple[Stock, str]:
    # Flipkart renders its purchase CTA as a custom div/span on some product
    # pages, so restricting this lookup to native <button> elements misses it.
    # Exact visible text avoids matching descriptions or unrelated controls.
    buy_actions = page.get_by_text(re.compile(r"^\s*buy\s+now\s*$", re.IGNORECASE))
    buy_action = None
    for index in range(await buy_actions.count()):
        candidate = buy_actions.nth(index)
        try:
            if await candidate.is_visible() and await candidate.is_enabled():
                buy_action = candidate
                break
        except PlaywrightError:
            continue

    if buy_action is None:
        return "unknown", "No enabled Buy Now button to verify purchase"

    try:
        await buy_action.scroll_into_view_if_needed(timeout=3_000)
        await buy_action.click(timeout=8_000)
        await page.wait_for_timeout(2_000)
    except PlaywrightError as exc:
        return "unknown", f"Buy Now check failed: {type(exc).__name__}"

    pages = [candidate for candidate in page.context.pages if not candidate.is_closed()]
    observations: list[tuple[str, str]] = []
    for candidate in pages:
        try:
            body_text = await candidate.locator("body").inner_text(timeout=2_000)
            observations.append((candidate.url.lower(), body_text.lower()))
        except PlaywrightError:
            continue

    unavailable_markers = (
        "item not available for purchase",
        "items not available for buy",
        "item is not available for purchase",
        "not available for buy",
        "currently unavailable",
        "out of stock",
    )
    if any(marker in text for _url, text in observations for marker in unavailable_markers):
        return "out_of_stock", "Flipkart Buy Now says item is not available for purchase"

    login_markers = ("enter email/mobile number", "login to continue", "please login")
    if any(marker in text for _url, text in observations for marker in login_markers):
        return "unknown", "Flipkart requires a valid login cookie to buy"

    success_markers = ("added to cart", "go to cart", "view cart", "order summary")
    if any(
        any(path in url for path in ("/checkout", "/viewcart", "/cart"))
        or any(marker in text for marker in success_markers)
        for url, text in observations
    ):
        return "in_stock", "Flipkart Buy Now opened the cart or checkout"
    return "unknown", "Buy Now did not confirm an available purchase"


async def _check(page: Page, url: str, cookies_loaded: bool, verify_buy: bool) -> ProductCheck:
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        if response is not None and response.status >= 400:
            return ProductCheck(url, "PlayStation gift card", "Unknown", "unknown", f"HTTP {response.status}")
        await page.wait_for_timeout(2500)
    except PlaywrightError as exc:
        return ProductCheck(url, "PlayStation gift card", "Unknown", "unknown", f"Navigation failed: {type(exc).__name__}")

    host = urlparse(page.url).hostname or ""
    if host != "flipkart.com" and not host.endswith(".flipkart.com"):
        return ProductCheck(url, "PlayStation gift card", "Unknown", "unknown", "Link did not resolve to Flipkart")

    soup = BeautifulSoup(await page.content(), "html.parser")
    structured_title, structured_price, availability = _structured_product(soup)
    title_node = soup.select_one("span.B_NuCI, h1")
    title = structured_title or (title_node.get_text(" ", strip=True) if title_node else "PlayStation gift card")
    price_node = soup.select_one(".Nx9bqj, ._30jeq3, [class*='price'], meta[itemprop='price'], meta[property='product:price:amount']")
    if price_node and price_node.name == "meta":
        price = price_node.get("content", "Unknown")
    else:
        price = price_node.get_text(" ", strip=True) if price_node else "Unknown"
    if structured_price:
        price = chr(0x20B9) + structured_price
    if price == "Unknown":
        number_pattern = r"([\d,]+(?:\.\d{1,2})?)"
        visible_price = re.search(r"(?:Rs\.?\s*|INR\s*)" + number_pattern, soup.get_text(" ", strip=True), re.IGNORECASE)
        if not visible_price:
            visible_price = re.search(re.escape(chr(0x20B9)) + r"\s*" + number_pattern, soup.get_text(" ", strip=True))
        if visible_price:
            price = chr(0x20B9) + visible_price.group(1)

    candidate_stock, detail = _classify(soup, availability)
    if candidate_stock == "out_of_stock":
        return ProductCheck(url, title, price, candidate_stock, detail)
    if not cookies_loaded:
        return ProductCheck(url, title, price, "unknown", "Flipkart cookie file missing or expired; buy check skipped")
    if not verify_buy:
        if candidate_stock == "in_stock":
            return ProductCheck(url, title, price, "in_stock", "Recent Buy Now confirmation remains valid")
        return ProductCheck(url, title, price, "unknown", "Buy Now recheck is not due yet")

    confirmed_stock, detail = await _confirm_buy(page)
    return ProductCheck(url, title, price, confirmed_stock, detail)


def _alert(product: ProductCheck) -> str:
    checked = datetime.now(LOCAL_TIMEZONE).strftime("%d %b %Y, %I:%M:%S %p IST")
    return (
        "<b>PlayStation gift card is in stock!</b>\n\n"
        "<b>Store:</b> <i>Flipkart</i>\n"
        f"<b>Product:</b> <i>{product.title}</i>\n"
        f"<b>Price:</b> <i>{product.price}</i>\n"
        f"<b>Link:</b> <i>{product.url}</i>\n"
        f"<b>Checked:</b> <i>{checked}</i>"
    )


async def monitor_flipkart(send_alert: AlertSender) -> None:
    state = _read_state()
    cookies = _load_flipkart_cookies()
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(headless=True)
        except PlaywrightError:
            log.warning("Bundled Chromium missing; trying installed Google Chrome")
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
        context = await browser.new_context(locale="en-IN", timezone_id="Asia/Kolkata")
        if cookies:
            await context.add_cookies(cookies)
        page = await context.new_page()
        try:
            while True:
                for url in PRODUCTS:
                    previous, last_alert_at = _read_stock_record(state.get(url))
                    now = datetime.now(LOCAL_TIMEZONE)
                    repeat_due = (
                        last_alert_at is None
                        or (now - last_alert_at).total_seconds() >= ALERT_REPEAT_SECONDS
                    )
                    result = await _check(
                        page,
                        url,
                        bool(cookies),
                        verify_buy=(previous != "in_stock" or repeat_due),
                    )
                    log.info("Flipkart | %s | %s | price=%s | %s", result.stock.upper(), result.title, result.price, result.detail)
                    if result.stock == "in_stock" and (previous != "in_stock" or repeat_due):
                        try:
                            await send_alert(_alert(result))
                            state[url] = {
                                "status": "in_stock",
                                "last_alert_at": now.isoformat(timespec="seconds"),
                            }
                            _save_state(state)
                        except Exception:
                            log.exception("Telegram alert failed; will retry next cycle")
                            continue
                    if result.stock == "out_of_stock":
                        state[url] = result.stock
                        _save_state(state)
                    await asyncio.sleep(2)
                await asyncio.sleep(POLL_SECONDS)
        finally:
            await context.close()
            await browser.close()
