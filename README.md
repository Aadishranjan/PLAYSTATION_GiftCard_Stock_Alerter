<div align="center">

# 🎮 PlayStation Gift Card Stock Alert Bot

**Track Indian PlayStation wallet top-ups across multiple stores and get stock alerts in Telegram.**

[![Typing animation](https://readme-typing-svg.demolab.com?font=Fira+Code&weight=600&size=20&pause=1000&color=36BCF7&center=true&vCenter=true&width=700&lines=PlayStation+Gift+Card+Stock+Monitor;Telegram+Alerts+When+Stock+Is+Confirmed;Headless+Monitoring+for+Your+VPS)](https://git.io/typing-svg)

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Telegram](https://img.shields.io/badge/Telegram-Alerts-26A5E4?logo=telegram&logoColor=white)
![Playwright](https://img.shields.io/badge/Browser-Playwright-2EAD33?logo=playwright&logoColor=white)

</div>

---

## ✨ Features

| Feature | Details |
| --- | --- |
| 🛍️ Multiple stores | Amazon India, Flipkart, Games The Shop, DigiStore, HGWorld, SimplyGaming, and Rooter Shop |
| 🔔 Telegram notifications | Alerts include store, product, price, direct link, and check time |
| ✅ Conservative stock checks | Unavailable products and uncertain page results do not trigger an in-stock alert |
| 🛒 Flipkart purchase verification | Uses a private cookie export and confirms the Buy Now flow before alerting |
| 💾 Persistent state | Remembers prior status and alert times in `data/` |
| 🖥️ VPS friendly | Runs headlessly; no visible browser window is needed |

Flipkart's Buy Now verification can add an item to the account's cart. The bot does not submit an order or payment. Keep the Flipkart cookie file private and refresh it after the login expires.

## 🏬 Monitored stores

| Store | Products | State file |
| --- | ---: | --- |
| Amazon India | 2 | `data/amazon_stock_state.json` |
| Flipkart | 6 | `data/flipkart_stock_state.json` |
| Games The Shop | 3 | `data/games_the_shop_stock_state.json` |
| DigiStore | 3 | `data/digi_store_stock_state.json` |
| HGWorld | 7 | `data/hgworld_stock_state.json` |
| SimplyGaming | 5 | `data/simplygaming_stock_state.json` |
| Rooter Shop | 5 | `data/rooter_stock_state.json` |

Product URLs and monitor logic are maintained in `modules/`. Unknown results, such as access checks or pages that cannot be confirmed, do not generate stock alerts.

## 🚀 Setup

### 1. Get the project

```bash
git clone <your-repository-url>
cd PLAYSTATION
```

### 2. Install Python dependencies

Python 3.10 or newer is required.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install --with-deps chromium
```

On Windows PowerShell, activate the environment with:

```powershell
.venv\Scripts\Activate.ps1
```

### 3. Configure Telegram

Create a `.env` file in the project root:

```dotenv
API_ID=your_telegram_api_id
API_HASH=your_telegram_api_hash
BOT_TOKEN=your_bot_token
CHAT_ID=your_chat_or_channel_id,another_chat_or_channel_id
DM_ID=your_telegram_user_id,another_telegram_user_id
```

Separate multiple group or channel IDs in `CHAT_ID` with commas. `DM_ID` is optional and accepts one or more Telegram user IDs separated by commas; alerts are sent to both the configured chats and DMs. Get `API_ID` and `API_HASH` from [my.telegram.org](https://my.telegram.org/). Create a bot with [@BotFather](https://t.me/BotFather). Add the bot to each group or channel and give it permission to post. Each DM recipient must start a conversation with the bot first.

Never commit `.env` or share your bot token.

### 4. Add Flipkart cookies (optional)

Export your Flipkart cookies in Netscape format and place the file here:

```text
cookies/www.flipkart.com_cookies.txt
```

The `cookies/` folder is kept in Git with an empty `.gitkeep` file, while cookie exports are ignored. Copy the cookie file to the VPS through a private method; do not commit or publish it. Without valid cookies, Flipkart purchase verification is unavailable and will not send a confirmed in-stock alert.

### 5. Start the bot

```bash
python bot.py
```

The browser monitor runs headlessly. Keep the process running with your VPS service manager or terminal multiplexer. Stop it with `Ctrl+C` when running interactively.

## ⚙️ Configuration

Optional settings can be added to `.env`:

| Variable | Default | Purpose |
| --- | --- | --- |
| `POLL_SECONDS` | `60` | Delay between full polling passes; minimum 60 seconds |
| `TIMEZONE` | `Asia/Kolkata` | Time zone used in alert timestamps |
| `LOG_LEVEL` | `INFO` | Python logging level |

The monitors check product pages sequentially and pause briefly between requests. Repeat alerts may arrive slightly after their configured interval, on the next polling pass.

## 🧰 Troubleshooting

| Issue | What to check |
| --- | --- |
| Bot does not start | Confirm `.env` has valid `API_ID`, `API_HASH`, `BOT_TOKEN`, and `CHAT_ID` values |
| Telegram alerts fail | Check the destination ID and make sure the bot can post there |
| Flipkart reports `UNKNOWN` | Confirm the cookie file exists at the path above and has not expired |
| Chromium does not launch on VPS | Run `python -m playwright install --with-deps chromium` |
| Amazon reports `UNKNOWN` | Check that `curl_cffi` is installed and inspect the logged Amazon fetch detail; Amazon may return a challenge or omit the availability block |
| Product status is `UNKNOWN` | The page could not be confirmed; unknown results intentionally do not alert |

## 👨‍💻 Credits

<div align="center">

### Main Developer

[![Aadish Ranjan on GitHub](https://img.shields.io/badge/GitHub-Aadish%20Ranjan-181717?style=for-the-badge&logo=github)](https://github.com/aadishranjan)


</div>

---

<div align="center">

Made for keeping an eye on PlayStation wallet top-ups 🎮

</div>
