"""Rooter Shop PlayStation wallet-card stock monitor."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from uuid import uuid4
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright

MODULES_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = MODULES_DIR.parent
load_dotenv(PROJECT_ROOT / ".env")
POLL_SECONDS = max(60, int(os.getenv("POLL_SECONDS", "60")))
ALERT_REPEAT_SECONDS = 5 * 60
LOCAL_TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata"))
STATE_FILE = PROJECT_ROOT / "data" / "rooter_stock_state_runtime.json"
LEGACY_STATE_FILE = PROJECT_ROOT / "data" / "rooter_stock_state.json"
PRODUCT_URL = "https://shop.rooter.gg/product/playstation-gift-cards"
DENOMINATIONS = (1000, 2000, 3000, 4000, 5000)
log = logging.getLogger("rooter-stock")

Stock = Literal["in_stock", "out_of_stock", "unknown"]
AlertSender = Callable[[str], Awaitable[None]]


@dataclass
class ProductCheck:
    denomination: int
    title: str
    price: str
    stock: Stock
    detail: str


def _state_key(denomination: int) -> str:
    return f"{PRODUCT_URL}#rs-{denomination}"


def _read_state() -> dict[str, object]:
    for path in (STATE_FILE, LEGACY_STATE_FILE):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                return value
        except (OSError, json.JSONDecodeError):
            continue
    return {}


def _save_state(state: dict[str, object]) -> None:
    temporary = STATE_FILE.with_name(f"{STATE_FILE.stem}.{os.getpid()}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(temporary, STATE_FILE)
    except OSError as exc:
        # A locked state file must not stop every store monitor.
        log.warning("Could not save Rooter stock state; continuing with in-memory state: %s", exc)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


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


def _check_status_lines(text: str, denomination: int) -> tuple[Stock, str]:
    normalized = re.sub(r"\s+", " ", text).lower()
    option_pattern = re.compile(
        r"rs\.?\s*(1000|2000|3000|4000|5000)\s+wallet\s+code\b",
        re.IGNORECASE,
    )
    matches = list(option_pattern.finditer(normalized))
    for index, match in enumerate(matches):
        if int(match.group(1)) != denomination:
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else match.end() + 180
        option_text = normalized[match.start():end]
        if re.search(r"\b(out of stock|sold out|unavailable)\b", option_text):
            return "out_of_stock", "Rooter option says out of stock"
        if re.search(r"\b(in stock|available)\b", option_text):
            return "in_stock", "Rooter option says available"
        return "unknown", "Rooter option has no clear stock label"
    return "unknown", "Denomination not found on Rooter product page"


async def _check_all(page: Page) -> list[ProductCheck]:
    try:
        response = await page.goto(PRODUCT_URL, wait_until="domcontentloaded", timeout=30_000)
        if response is not None and response.status >= 400:
            return [
                ProductCheck(denomination, "PlayStation gift card", "Unknown", "unknown", f"HTTP {response.status}")
                for denomination in DENOMINATIONS
            ]
        try:
            await page.wait_for_function(
                "() => /PlayStation Gift Cards India/i.test(document.body.innerText) && /Wallet Code/i.test(document.body.innerText)",
                timeout=15_000,
            )
        except PlaywrightError:
            pass
        text = await page.locator("body").inner_text(timeout=5_000)
    except PlaywrightError as exc:
        return [
            ProductCheck(denomination, "PlayStation gift card", "Unknown", "unknown", f"Page check failed: {type(exc).__name__}")
            for denomination in DENOMINATIONS
        ]

    host = (urlparse(page.url).hostname or "").lower().removeprefix("www.")
    if host != "rooter.gg" and not host.endswith(".rooter.gg"):
        return [
            ProductCheck(denomination, "PlayStation gift card", "Unknown", "unknown", "Link did not resolve to Rooter Shop")
            for denomination in DENOMINATIONS
        ]

    results = []
    for denomination in DENOMINATIONS:
        stock, detail = _check_status_lines(text, denomination)
        if stock == "unknown":
            try:
                option = page.get_by_text(
                    re.compile(rf"Rs\.?\s*{denomination}\s+Wallet\s+Code", re.IGNORECASE)
                ).first
                await option.click(timeout=5_000)
                pay_button = page.get_by_text(
                    re.compile(rf"^Pay\s*\u20b9\s*{denomination:,}$", re.IGNORECASE)
                ).first
                try:
                    await pay_button.wait_for(state="visible", timeout=5_000)
                except PlaywrightError:
                    pass
                text = await page.locator("body").inner_text(timeout=5_000)
                stock, detail = _check_status_lines(text, denomination)
                if stock == "unknown":
                    if await pay_button.count() and await pay_button.is_visible() and await pay_button.is_enabled():
                        stock, detail = "in_stock", "Enabled payment control for this denomination"
            except PlaywrightError:
                pass
        title = f"PlayStation Gift Card India - Rs.{denomination} Wallet Code"
        price = f"\u20b9{denomination:,}"
        results.append(ProductCheck(denomination, title, price, stock, detail))
    return results


def _alert(product: ProductCheck) -> str:
    checked = datetime.now(LOCAL_TIMEZONE).strftime("%d %b %Y, %I:%M:%S %p IST")
    return (
        "<b>PlayStation gift card is in stock!</b>\n\n"
        "<b>Store:</b> <i>Rooter Shop</i>\n"
        f"<b>Product:</b> <i>{product.title}</i>\n"
        f"<b>Price:</b> <i>{product.price}</i>\n"
        f"<b>Link:</b> <i>{PRODUCT_URL}</i>\n"
        f"<b>Checked:</b> <i>{checked}</i>"
    )


async def monitor_rooter(send_alert: AlertSender) -> None:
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
                results = await _check_all(page)
                for result in results:
                    log.info(
                        "Rooter Shop | %s | %s | price=%s | %s",
                        result.stock.upper(), result.title, result.price, result.detail,
                    )
                    key = _state_key(result.denomination)
                    previous, last_alert_at = _read_record(state.get(key))
                    now = datetime.now(LOCAL_TIMEZONE)
                    due = last_alert_at is None or (now - last_alert_at).total_seconds() >= ALERT_REPEAT_SECONDS
                    if result.stock == "in_stock" and (previous != "in_stock" or due):
                        try:
                            await send_alert(_alert(result))
                        except Exception:
                            log.exception("Telegram alert failed; will retry next cycle")
                        else:
                            state[key] = {"status": "in_stock", "last_alert_at": now.isoformat(timespec="seconds")}
                            _save_state(state)
                    elif result.stock == "out_of_stock":
                        state[key] = "out_of_stock"
                        _save_state(state)
                await asyncio.sleep(2)
                await asyncio.sleep(POLL_SECONDS)
        finally:
            await context.close()
            await browser.close()
