"""Flipkart PlayStation gift-card stock monitor."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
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


def _classify(soup: BeautifulSoup, structured_availability: str = "", price: str = "") -> tuple[Stock, str]:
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
    # Some Flipkart pages show a live seller and delivery promise without a
    # button label. Require both signals and a displayed price to avoid
    # treating a bare product description as availability.
    if price != "Unknown" and "delivery by" in text and ("fulfilled by" in text or "seller:" in text):
        return "in_stock", "Flipkart shows a seller and delivery estimate"
    return "unknown", "No clear stock signal found"


async def _check(page: Page, url: str) -> ProductCheck:
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        if response is not None and response.status >= 400:
            return ProductCheck(url, "PlayStation gift card", "Unknown", "unknown", f"HTTP {response.status}")
        await page.wait_for_timeout(2500)
    except PlaywrightError as exc:
        return ProductCheck(url, "PlayStation gift card", "Unknown", "unknown", f"Navigation failed: {type(exc).__name__}")

    host = urlparse(page.url).hostname or ""
    if not host.endswith("flipkart.com"):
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
        price = f"₹{structured_price}"
    if price == "Unknown":
        visible_price = re.search(r"(?:₹|Rs\.?\s*)([\d,]+(?:\.\d{1,2})?)", soup.get_text(" ", strip=True))
        if visible_price:
            price = f"₹{visible_price.group(1)}"

    stock, detail = _classify(soup, availability, price)
    return ProductCheck(url, title, price, stock, detail)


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
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(headless=True)
        except PlaywrightError:
            log.warning("Bundled Chromium missing; trying installed Google Chrome")
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
        context = await browser.new_context(locale="en-IN", timezone_id="Asia/Kolkata")
        page = await context.new_page()
        try:
            while True:
                for url in PRODUCTS:
                    result = await _check(page, url)
                    log.info("Flipkart | %s | %s | price=%s | %s", result.stock.upper(), result.title, result.price, result.detail)
                    previous, last_alert_at = _read_stock_record(state.get(url))
                    now = datetime.now(LOCAL_TIMEZONE)
                    repeat_due = (
                        last_alert_at is None
                        or (now - last_alert_at).total_seconds() >= ALERT_REPEAT_SECONDS
                    )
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
