"""DigiStore PlayStation wallet top-up stock monitor."""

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
STATE_FILE = PROJECT_ROOT / "data" / "digi_store_stock_state.json"
log = logging.getLogger("digi-store-stock")

PRODUCTS = (
    "https://digistore.co.in/psn-5000-wallet-topup/",
    "https://digistore.co.in/psn-2000-wallet-topup/",
    "https://digistore.co.in/psn-3000-wallet-topup/",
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


def _structured_product(soup: BeautifulSoup) -> tuple[str, str, str]:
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
                offer = item.get("offers", {})
                if isinstance(offer, list):
                    offer = offer[0] if offer else {}
                if not isinstance(offer, dict):
                    offer = {}
                return str(item.get("name", "")), str(offer.get("price", "")), str(offer.get("availability", ""))
    return "", "", ""


def _classify(soup: BeautifulSoup, availability: str) -> tuple[Stock, str]:
    text = " ".join(soup.stripped_strings).lower()
    availability = availability.lower()
    if any(term in text for term in ("captcha", "access denied", "verify you are", "robot or human")):
        return "unknown", "Store returned an access check"
    if any(term in availability for term in ("outofstock", "soldout", "discontinued")):
        return "out_of_stock", "Product structured data says unavailable"
    if any(term in availability for term in ("instock", "limitedavailability", "presale")):
        return "in_stock", "Product structured data says available"

    # DigiStore shows stock in a red badge and an Availability field.
    product_scope = soup.select_one(".product, .product-info, .summary, main") or soup
    product_text = " ".join(product_scope.stripped_strings).lower()
    if re.search(r"availability\s*:\s*out of stock", product_text) or "out of stock" in product_text or "sold out" in product_text:
        return "out_of_stock", "Product page says unavailable"
    if re.search(r"availability\s*:\s*(in stock|available)", product_text):
        return "in_stock", "Product availability says in stock"
    for button in product_scope.select("button, input[type='submit'], a"):
        label = " ".join([str(button.get(key, "")) for key in ("aria-label", "title", "value")] + [button.get_text(" ", strip=True)]).lower()
        if any(term in label for term in ("add to cart", "buy now", "purchase")):
            if "disabled" not in button.attrs and button.get("aria-disabled") != "true":
                return "in_stock", "Enabled purchase control found"
    return "unknown", "No clear product stock signal found"


async def _check(page: Page, url: str) -> ProductCheck:
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        if response is not None and response.status >= 400:
            return ProductCheck(url, "PlayStation wallet top-up", "Unknown", "unknown", f"HTTP {response.status}")
        try:
            await page.wait_for_function(
                "() => /PSN|PlayStation|Availability/i.test(document.body.innerText)",
                timeout=8_000,
            )
        except PlaywrightError:
            pass
        await page.wait_for_timeout(1000)
    except PlaywrightError as exc:
        return ProductCheck(url, "PlayStation wallet top-up", "Unknown", "unknown", f"Navigation failed: {type(exc).__name__}")
    if not (urlparse(page.url).hostname or "").endswith("digistore.co.in"):
        return ProductCheck(url, "PlayStation wallet top-up", "Unknown", "unknown", "Link did not resolve to DigiStore")

    soup = BeautifulSoup(await page.content(), "html.parser")
    title, structured_price, availability = _structured_product(soup)
    scope = soup.select_one(".product, .product-info, .summary, main") or soup
    title_node = scope.select_one("h1, .product_title")
    title = title or (title_node.get_text(" ", strip=True) if title_node else "PlayStation wallet top-up")
    price_node = scope.select_one("[itemprop='price'], .price, [class*='price']")
    price = structured_price or (price_node.get("content", "") if price_node and price_node.name == "meta" else price_node.get_text(" ", strip=True) if price_node else "")
    if not price:
        match = re.search(r"(?:₹|Rs\.?\s*)\s*[\d,]+(?:\.\d{1,2})?", scope.get_text(" ", strip=True))
        price = match.group(0) if match else "Unknown"
    stock, detail = _classify(soup, availability)
    return ProductCheck(url, title, price, stock, detail)


def _alert(product: ProductCheck) -> str:
    checked = datetime.now(LOCAL_TIMEZONE).strftime("%d %b %Y, %I:%M:%S %p IST")
    return (
        "<b>PlayStation gift card is in stock!</b>\n\n"
        "<b>Store:</b> <i>DigiStore</i>\n"
        f"<b>Product:</b> <i>{product.title}</i>\n"
        f"<b>Price:</b> <i>{product.price}</i>\n"
        f"<b>Link:</b> <i>{product.url}</i>\n"
        f"<b>Checked:</b> <i>{checked}</i>"
    )


async def monitor_digi_store(send_alert: AlertSender) -> None:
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
                    log.info("DigiStore | %s | %s | price=%s | %s", result.stock.upper(), result.title, result.price, result.detail)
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
        finally:
            await context.close()
            await browser.close()
