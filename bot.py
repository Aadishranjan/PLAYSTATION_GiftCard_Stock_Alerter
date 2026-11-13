from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from pyrogram import Client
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
log = logging.getLogger("telegram-bot")


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required .env setting: {name}")
    return value


def get_destination() -> str | int:
    raw = os.getenv("CHAT_ID", os.getenv("chat_id", "")).strip()
    if not raw:
        raise RuntimeError("Missing required .env setting: chat_id")
    try:
        return int(raw)
    except ValueError:
        return raw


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
    destination = get_destination()

    await app.start()
    log.info("Telegram bot started; PlayStation GiftCard stock monitor is running")

    async def send_alert(message: str) -> None:
        await app.send_message(
            destination,
            message,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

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
