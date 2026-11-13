# PlayStation Gift Card Stock Alert Bot

A Telegram bot that checks PlayStation gift card availability across Amazon India, Flipkart, Games The Shop, DigiStore, HGWorld, SimplyGaming, and Rooter Shop. Each confirmed in-stock product triggers a message with the store, product name, price, direct link, and check time.

## Monitored stores

| Store           | Products |          State file                    |
| ---             |   ---    | ---                                    |
| Amazon India    |    2     | `data/amazon_stock_state.json`         |
| Flipkart        |    6     | `data/flipkart_stock_state.json`       |
| Games The Shop  |    3     | `data/games_the_shop_stock_state.json` |
| DigiStore       |    3     | `data/digi_store_stock_state.json`     |
| HGWorld         |    7     | `data/hgworld_stock_state.json`        |
| SimplyGaming    |    5     | `data/simplygaming_stock_state.json`   |
| Rooter Shop     |    5     | `data/rooter_stock_state.json`         |

The monitor modules and product URLs are in `modules/`. `bot.py` starts all seven monitors and sends alerts to the configured Telegram chat. Flipkart, Games The Shop, DigiStore, HGWorld, SimplyGaming, and Rooter Shop repeat an alert every five minutes while a product remains in stock. Amazon sends an alert when a product changes to in stock.

Unclear page content and access checks are treated as `unknown` and do not trigger alerts. Stock state is saved between runs in the corresponding JSON file. Keep these files in place so the bot can remember the last known status and alert time.

## Setup

1. Use Python 3.10 or newer.
2. Install dependencies:

   ```powershell
   python -m pip install -r requirements.txt
   ```

3. Install Playwright Chromium if neither its bundled browser nor Google Chrome is available:

   ```powershell
   python -m playwright install chromium
   ```

4. Create `.env` in the project root with these settings:

   ```dotenv
   API_ID=your_telegram_api_id
   API_HASH=your_telegram_api_hash
   BOT_TOKEN=your_telegram_bot_token
   CHAT_ID=your_target_chat_id
   ```

   Keep `.env` private. Add the bot to the target group or channel and allow it to post there. For a private chat, start a conversation with the bot first.

5. Start the bot:

   ```powershell
   python bot.py
   ```

## Configuration

Set optional values in `.env`:

- `POLL_SECONDS`: interval between checks for each store (default 60 seconds; minimum 60).
- `TIMEZONE`: timezone used in alert timestamps (default `Asia/Kolkata`).
- `LOG_LEVEL`: Python logging level (default `INFO`).

The monitors visit products one by one and pause briefly between pages to limit request bursts. A repeat alert can arrive slightly after five minutes because it is sent on the next polling pass.

HGWorld is checked through its public WooCommerce Store API, so its monitor does not launch a browser.



