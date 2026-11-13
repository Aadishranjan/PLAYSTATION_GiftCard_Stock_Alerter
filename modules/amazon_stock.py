"""Amazon India PlayStation gift-card stock checker."""

from __future__ import annotations

import asyncio
import json
import logging
import os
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

PRODUCTS = (
    "https://amzn.in/d/0i7ts8mz",
    "https://amzn.in/d/0hmHMwGe",
)
STATE_FILE = PROJECT_ROOT / "data" / "amazon_stock_state.json"
POLL_SECONDS = max(60, int(os.getenv("POLL_SECONDS", "60")))
LOCAL_TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata"))
log = logging.getLogger("amazon-stock")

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
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
    temporary.replace(STATE_FILE)


def _classify_stock(soup: BeautifulSoup) -> tuple[Stock, str]:
    availability_values = [
        (tag.get("content") or "")
        for tag in soup.select(
            'meta[itemprop="availability"], meta[property="product:availability"]'
        )
    ]
    availability_values.extend(
        (tag.get("href") or "") for tag in soup.select('[itemprop="availability"]')
    )
    status_nodes = soup.select(
        "#availability, #availabilityInsideBuyBox_feature_div, #outOfStock, "
        "#buybox, #buybox_feature_div, #desktop_buybox, #merchant-info, "
        "#offer-display-feature-text, #corePrice_feature_div"
    )
    status_text = " ".join(node.get_text(" ", strip=True) for node in status_nodes)
    action_nodes = soup.select(
        "#add-to-cart-button, #buy-now-button, #submit.add-to-cart, "
        "#submit.buy-now, input[name='submit.add-to-cart'], "
        "input[name='submit.buy-now']"
    )
    action_values: list[str] = []
    for node in action_nodes:
        # Amazon uses both <button> and <input> controls; inputs have no text.
        for attribute in ("value", "aria-label", "title"):
            value = node.get(attribute)
            if value:
                action_values.append(value)
        action_values.append(node.get_text(" ", strip=True))

    action_text = " ".join(action_values)
    signals = " ".join(availability_values + [status_text, action_text]).lower()
    page_text = soup.get_text(" ", strip=True)
    lower_page_text = page_text.lower()

    if any(
        marker in signals
        for marker in (
            "captcha",
            "robot check",
            "automated access",
            "sorry, we just need to make sure",
        )
    ):
        return "unknown", "Amazon returned a CAPTCHA or access check"

    out_markers = (
        "currently unavailable",
        "temporarily out of stock",
        "out of stock",
        "currently not available",
        "unavailable.",
        "outofstock",
        "out_of_stock",
    )
    in_markers = ("instock", "in_stock", "in stock", "add to cart", "buy now")
    explicit_unavailable = (
        "currently unavailable. we don't know when or if this item will be back in stock",
        "currently unavailable",
        "temporarily out of stock",
        "currently not available",
    )
    if any(marker in lower_page_text for marker in explicit_unavailable):
        return "out_of_stock", "Amazon page explicitly says currently unavailable"

    # Amazon sometimes places the availability sentence outside the buy-box
    # nodes (for example, in the main product summary). Check page text for
    # explicit unavailable messages so these listings aren't left as unknown.
    is_out = any(marker in signals for marker in out_markers) or any(
        marker in lower_page_text for marker in out_markers
    )
    is_in = any(marker in signals for marker in in_markers)

    # Amazon's active purchase inputs can be present without visible button text.
    # Only use their presence as a positive signal when they are enabled.
    active_purchase_control = any(
        "disabled" not in node.attrs
        and node.get("aria-disabled", "false").lower() != "true"
        for node in action_nodes
    )
    is_in = is_in or active_purchase_control

    if is_out and not is_in:
        return "out_of_stock", "Page indicates unavailable"
    if is_in and not is_out:
        return "in_stock", "Page indicates available"
    selector_counts = {
        "availability": len(soup.select('[itemprop="availability"], meta[property="product:availability"]')),
        "status": len(status_nodes),
        "purchase_controls": len(action_nodes),
    }
    # Log only relevant, short snippets so the next diagnosis does not expose
    # the complete product page or unrelated account/page content.
    lower_text = lower_page_text
    stock_terms = (
        "currently unavailable", "out of stock", "in stock", "add to cart",
        "buy now", "see all buying options", "temporarily out",
    )
    excerpts: list[str] = []
    for term in stock_terms:
        position = lower_text.find(term)
        if position >= 0:
            excerpts.append(page_text[max(0, position - 70):position + len(term) + 100])
    snippets = " | ".join(dict.fromkeys(excerpts))[:500] or "none"
    return "unknown", (
        f"No unambiguous stock signal found; page signals={selector_counts}; "
        f"stock text={snippets}"
    )


async def check_product(page: Page, url: str) -> ProductCheck:
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        if response is not None and response.status == 429:
            return ProductCheck(
                url,
                "PlayStation Store Gift Card",
                "Unknown",
                "unknown",
                "Amazon rate limited the request",
            )
        if response is not None and response.status >= 400:
            return ProductCheck(
                url,
                "PlayStation Store Gift Card",
                "Unknown",
                "unknown",
                f"Amazon returned HTTP {response.status}",
            )
        # Availability and buy-box controls are populated by page JavaScript.
        await page.wait_for_timeout(2500)
    except PlaywrightError as exc:
        return ProductCheck(
            url,
            "PlayStation Store Gift Card",
            "Unknown",
            "unknown",
            f"Browser navigation failed: {type(exc).__name__}",
        )

    final_host = urlparse(page.url).hostname or ""
    if final_host != "amazon.in" and not final_host.endswith(".amazon.in"):
        return ProductCheck(
            url,
            "PlayStation Store Gift Card",
            "Unknown",
            "unknown",
            "Short link did not resolve to Amazon India",
        )

    soup = BeautifulSoup(await page.content(), "html.parser")
    title_tag = soup.select_one('meta[property="og:title"]')
    title = (title_tag.get("content") or "").strip() if title_tag else ""
    if not title:
        title_node = soup.select_one("#productTitle")
        title = title_node.get_text(" ", strip=True) if title_node else "PlayStation Store Gift Card"

    price_tag = soup.select_one(
        'meta[property="product:price:amount"], meta[itemprop="price"]'
    )
    price = ((price_tag.get("content") or "") if price_tag else "").strip()
    if not price:
        price_node = soup.select_one(
            "#corePrice_feature_div .a-offscreen, #priceblock_ourprice, #priceblock_dealprice"
        )
        price = price_node.get_text(" ", strip=True) if price_node else "Unknown"
    elif not price.startswith("₹"):
        price = f"₹{price}"

    stock, detail = _classify_stock(soup)
    return ProductCheck(url, title, price, stock, detail)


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
    """Check both links and alert once when each enters the in-stock state."""
    state = _read_state()
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(headless=True)
        except PlaywrightError:
            log.warning(
                "Playwright Chromium is not installed; trying installed Google Chrome"
            )
            try:
                browser = await playwright.chromium.launch(
                    channel="chrome",
                    headless=True,
                )
            except PlaywrightError as exc:
                raise RuntimeError(
                    "No usable browser found. Retry `py -m playwright install chromium`, "
                    "or install Google Chrome."
                ) from exc
        context = await browser.new_context(
            locale="en-IN",
            timezone_id="Asia/Kolkata",
            viewport={"width": 1920, "height": 1080},
        )
        page = await context.new_page()
        try:
            while True:
                for url in PRODUCTS:
                    result = await check_product(page, url)
                    log.info(
                        "Amazon India | %s | %s | price=%s | %s",
                        result.stock.upper(),
                        result.title,
                        result.price,
                        result.detail,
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

                    # Visit products sequentially and avoid a request burst.
                    await asyncio.sleep(2)

                await asyncio.sleep(POLL_SECONDS)
        finally:
            await context.close()
            await browser.close()
