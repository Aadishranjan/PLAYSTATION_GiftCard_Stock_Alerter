"""SimplyGaming PlayStation gift-card stock monitor."""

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
STATE_FILE = PROJECT_ROOT / "data" / "simplygaming_stock_state.json"
log = logging.getLogger("simplygaming-stock")

PRODUCTS = (
    "https://www.simplygaming.in/products/psn-gift-card-1000-inr-india",
    "https://www.simplygaming.in/products/psn-gift-card-2000-inr-india",
    "https://www.simplygaming.in/products/psn-gift-card-3000-inr-india",
    "https://www.simplygaming.in/products/psn-gift-card-4000-inr-india",
    "https://www.simplygaming.in/products/psn-gift-card-5000-inr-india",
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


def _classify(soup: BeautifulSoup, availability: str) -> tuple[Stock, str]:
    availability = availability.lower()
    if any(term in availability for term in ("outofstock", "soldout", "discontinued")):
        return "out_of_stock", "Product structured data says unavailable"
    if any(term in availability for term in ("instock", "limitedavailability", "presale")):
        return "in_stock", "Product structured data says available"

    scope = soup.select_one(".product__info-container, .product__info-wrapper, .product__details, main") or soup
    product_text = " ".join(scope.stripped_strings).lower()
    if re.search(r"\b(sold\s+out|out\s+of\s+stock|unavailable)\b", product_text):
        return "out_of_stock", "Product page says sold out"
    if re.search(r"\b(?:status|availability)\s*:\s*(?:in\s+stock|available)\b", product_text):
        return "in_stock", "Product page says available"

    for button in scope.select("button, input[type='submit'], [role='button']"):
        label = " ".join(
            [str(button.get(key, "")) for key in ("aria-label", "title", "value")]
            + [button.get_text(" ", strip=True)]
        ).lower()
        if "sold out" in label or "unavailable" in label:
            return "out_of_stock", "Product purchase control says sold out"
        if any(term in label for term in ("add to cart", "buy now", "purchase")):
            if "disabled" not in button.attrs and button.get("aria-disabled") != "true":
                return "in_stock", "Enabled product purchase control found"
    return "unknown", "No clear product stock signal found"


def _format_price(value: str) -> str:
    if not value:
        return "Unknown"
    cleaned = value.strip()
    if cleaned.startswith(("₹", "Rs", "INR")):
        return cleaned
    if re.fullmatch(r"[\d,]+(?:\.\d{1,2})?", cleaned):
        return "\u20b9" + cleaned
    match = re.search(r"(?:\u20b9|Rs\.?\s*)([\d,]+(?:\.\d{1,2})?)", cleaned)
    return "\u20b9" + match.group(1) if match else cleaned


async def _check(page: Page, url: str) -> ProductCheck:
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        if response is not None and response.status >= 400:
            return ProductCheck(url, "PlayStation gift card", "Unknown", "unknown", f"HTTP {response.status}")
        try:
            await page.wait_for_function(
                "() => document.querySelector('h1') && /PlayStation|PSN|gift card/i.test(document.body.innerText)",
                timeout=10_000,
            )
        except PlaywrightError:
            pass
        await page.wait_for_timeout(500)
    except PlaywrightError as exc:
        return ProductCheck(url, "PlayStation gift card", "Unknown", "unknown", f"Navigation failed: {type(exc).__name__}")

    if (urlparse(page.url).hostname or "").removeprefix("www.") != "simplygaming.in":
        return ProductCheck(url, "PlayStation gift card", "Unknown", "unknown", "Link did not resolve to SimplyGaming")

    soup = BeautifulSoup(await page.content(), "html.parser")
    structured_title, structured_price, availability = _structured_product(soup)
    scope = soup.select_one(".product__info-container, .product__info-wrapper, .product__details, main") or soup
    title_node = scope.select_one("h1")
    title = structured_title or (title_node.get_text(" ", strip=True) if title_node else "PlayStation gift card")

    price_node = scope.select_one(
        "meta[property='product:price:amount'], meta[itemprop='price'], .price-item--regular, .price-item, [class*='price']"
    )
    if price_node and price_node.name == "meta":
        visible_price = price_node.get("content", "")
    elif price_node:
        visible_price = price_node.get_text(" ", strip=True)
    else:
        visible_price = ""
    price = _format_price(structured_price or visible_price)
    stock, detail = _classify(soup, availability)
    return ProductCheck(url, title, price, stock, detail)


def _alert(product: ProductCheck) -> str:
    checked = datetime.now(LOCAL_TIMEZONE).strftime("%d %b %Y, %I:%M:%S %p IST")
    return (
        "<b>PlayStation gift card is in stock!</b>\n\n"
        "<b>Store:</b> <i>SimplyGaming</i>\n"
        f"<b>Product:</b> <i>{product.title}</i>\n"
        f"<b>Price:</b> <i>{product.price}</i>\n"
        f"<b>Link:</b> <i>{product.url}</i>\n"
        f"<b>Checked:</b> <i>{checked}</i>"
    )


async def monitor_simplygaming(send_alert: AlertSender) -> None:
    state = _read_state()
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
        except PlaywrightError:
            log.warning("Google Chrome unavailable; using headless bundled Chromium")
            browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context(locale="en-IN", timezone_id="Asia/Kolkata")
        page = await context.new_page()
        try:
            while True:
                for url in PRODUCTS:
                    result = await _check(page, url)
                    log.info("SimplyGaming | %s | %s | price=%s | %s", result.stock.upper(), result.title, result.price, result.detail)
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
