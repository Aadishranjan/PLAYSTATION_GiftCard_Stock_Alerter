from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from pyrogram import Client, filters
from pyrogram.types import LinkPreviewOptions

from modules.amazon_stock import monitor_stock
from modules.flipkart_stock import monitor_flipkart
from modules.games_the_shop import monitor_games_the_shop
from modules.Digi_store import monitor_digi_store
from modules.hgworld_stock import monitor_hgworld
from modules.simplygaming_stock import monitor_simplygaming
from modules.rooter_stock import monitor_rooter


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)


class StockColorFormatter(logging.Formatter):
    COLORS = {
        "| OUT_OF_STOCK |": "\033[31m",
        "| IN_STOCK |": "\033[32m",
        "| UNKNOWN |": "\033[34m",
    }

    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        if not sys.stderr.isatty():
            return message
        for marker, color in self.COLORS.items():
            if marker in message:
                return f"{color}{message}\033[0m"
        return message


for handler in logging.getLogger().handlers:
    handler.setFormatter(StockColorFormatter("%(asctime)s %(levelname)s %(message)s"))

log = logging.getLogger("telegram-bot")


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required .env setting: {name}")
    return value


def parse_destinations(raw: str) -> list[str | int]:
    destinations: list[str | int] = []
    for item in raw.split(","):
        value = item.strip()
        if not value:
            continue
        try:
            destination: str | int = int(value)
        except ValueError:
            destination = value
        if destination not in destinations:
            destinations.append(destination)
    return destinations


def get_destinations() -> list[str | int]:
    chat_ids = parse_destinations(os.getenv("CHAT_ID") or os.getenv("chat_id", ""))
    if not chat_ids:
        raise RuntimeError("Missing required .env setting: CHAT_ID (or chat_id)")

    dm_ids = parse_destinations(os.getenv("DM_ID", ""))
    return list(dict.fromkeys([*chat_ids, *dm_ids]))

START_TEXT = (
    '<emoji id="5363934885893389858">🎮</emoji> <b>Welcome to PlayStation Stock Alert Bot!</b>\n\n'
    "<i>Never miss a restock again. I monitor PlayStation stock around the clock "
    "and send you an alert the moment it becomes available.</i>\n\n"
    "<b>What you get:</b>\n"
    '<emoji id="5456140674028019486">⚡</emoji> Instant restock alerts\n'
    '<emoji id="6129589862413638401">🔗</emoji> Direct purchase link\n'
    '<emoji id="6129577213734952104">🔔</emoji> Alerts straight to this chat\n\n'
    '<emoji id="6046607276028991903">✅</emoji> <b>You\'re all set!</b> Just keep this chat open '
    "and notifications on. I'll message you as soon as stock is live.\n\n"
    '<i>Stock moves fast. Be ready!</i> <emoji id="5283080528818360566">🚀</emoji>'
)

async def run() -> None:
    try:
        api_id = int(required_env("API_ID"))
    except ValueError as exc:
        raise RuntimeError("API_ID in .env must be an integer") from exc

    app = Client(
        name="playstation_stock_bot",
        api_id=api_id,
        api_hash=required_env("API_HASH"),
        bot_token=required_env("BOT_TOKEN"),
        workdir=str(ROOT),
    )
    destinations = get_destinations()

    await app.start()
    log.info("Telegram bot started; PlayStation GiftCard stock monitor is running")

    @app.on_message(filters.command("start"))
    async def start_command(client: Client, message) -> None:
        await message.reply_text(START_TEXT)

    async def send_alert(message: str) -> None:
        delivered = 0
        failures: list[Exception] = []
        for destination in destinations:
            try:
                await app.send_message(
                    destination,
                    message,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                delivered += 1
            except Exception as exc:
                failures.append(exc)
                log.warning("Could not send alert to Telegram destination %s: %s", destination, exc)
        if not delivered and failures:
            raise RuntimeError("Telegram alert delivery failed for every destination") from failures[0]

    try:
        await asyncio.gather(
            monitor_stock(send_alert),
            monitor_flipkart(send_alert),
            monitor_games_the_shop(send_alert),
            monitor_digi_store(send_alert),
            monitor_hgworld(send_alert),
            monitor_simplygaming(send_alert),
            monitor_rooter(send_alert),
        )
    finally:
        await app.stop()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        log.info("Stopped")
