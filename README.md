# Telegram Finance Bot

A scheduled Telegram bot that delivers daily market briefings to a channel. Powered by Claude AI for news summarisation and ForexFactory for economic calendar data.

> **Subscribe to the live channel: [t.me/sunnydailynews](https://t.me/sunnydailynews)**

## Features

- Fetches and deduplicates real-time news from RSS feeds (Reuters, CNBC, BBC, Google News, The Verge, TechCrunch)
- Summarises each topic into a concise paragraph using Claude API
- Suggests sector watchlist tickers relevant to each news item
- Pulls upcoming high-impact USD economic events (next 72 hours) from ForexFactory
- Two editions per day: morning and evening
- Available in **Chinese** (`main.py`) and **English** (`main_en.py`)
- **Agent mode (prototype)**: Claude decides which news tools to call, with a call budget, link verification, fallback to the fixed pipeline, and per-turn trace logs (`agent.py`)

## Output Example

```
🌐 Daily Market Briefing
📅 April 06, 2026  |  🌅 Morning

📊 *Macro & Fed*
One-paragraph summary integrating background, market reaction, and implications.
▸ Reuters: Fed signals rate hold through summer
Watchlist: Bonds · Financials　$TLT  $XLF  $JPM

🇺🇸 *Trump & Policy*
...

📈 *Markets*
...

🤖 *AI & Tech*
...

⚠️ Upcoming Key Events

・04/08 (Tue) 08:30 ET
  *Core CPI (MoM)*
  Forecast 0.3%  Prev 0.4%

・04/10 (Fri) 08:30 ET
  *Nonfarm Payrolls*
  Forecast 185K  Prev 151K
```

## Automated Scheduling (GitHub Actions)

This bot runs automatically via GitHub Actions — no server required.

The workflow (`.github/workflows/bot.yml`) is scheduled at **8:00 AM ET** and **8:00 PM ET** daily. GitHub handles DST by running at both UTC offsets:

| Edition | Summer (EDT) | Winter (EST) |
|---------|-------------|-------------|
| Morning | 12:00 UTC | 13:00 UTC |
| Evening | 00:00 UTC | 01:00 UTC |

To set up automated runs on your own fork:

1. Fork this repo
2. Go to **Settings → Secrets and variables → Actions**
3. Add three secrets:

| Secret | Value |
|--------|-------|
| `TELEGRAM_BOT_TOKEN` | Your bot token from `@BotFather` |
| `TELEGRAM_CHANNEL_ID` | Your channel ID (e.g. `@mychannel`) |
| `ANTHROPIC_API_KEY` | Your Anthropic API key |

4. Go to **Actions → Daily Market Briefing → Run workflow** to test manually

## Local Setup

### 1. Clone and install dependencies

```bash
git clone https://github.com/sunnychangchangchang/telegram-daily-news-bot.git
cd telegram-daily-news-bot
pip install -r requirements.txt
```

### 2. Configure environment variables

```bash
cp .env.example .env
```

Edit `.env`:

```
TELEGRAM_BOT_TOKEN=your_telegram_bot_token
TELEGRAM_CHANNEL_ID=@your_channel_or_-100xxxxxxxxxx
ANTHROPIC_API_KEY=your_anthropic_api_key
```

**How to get each key:**
- **Telegram Bot Token**: Message `@BotFather` on Telegram → `/newbot`
- **Telegram Channel ID**: Use `@channel_name` for public channels, or forward a message to `@userinfobot` for the `-100xxxxxxxxxx` ID of private channels
- **Anthropic API Key**: [console.anthropic.com](https://console.anthropic.com)

### 3. Run setup (Mac — registers cron jobs)

```bash
bash setup.sh
```

### 4. Manual run

```bash
# Chinese edition
python3 main.py

# English edition
python3 main_en.py
```

## Agent Mode (Prototype)

The scheduled bot runs a **fixed pipeline**: the code decides which feeds to read, and Claude only writes the summary. `agent.py` is a prototype where **Claude decides how to gather the news** by calling tools, then writes the briefing in the same format.

| | Fixed pipeline (`main.py`) | Agent mode (`agent.py`) |
|---|---|---|
| Who decides what to read | The code (fixed RSS list) | Claude, via tool calls |
| Flexibility | Same steps every run | Can dig deeper into a story or search a gap |
| Predictability / cost | High / fixed | Lower / varies with tool calls, so it needs guardrails |

### Tools available to the agent

| Tool | What it does |
|------|-------------|
| `get_topic_headlines(topic)` | Recent, de-duplicated headlines for `macro`, `trump`, `markets` or `ai` (reuses the fixed pipeline's RSS fetch and filters) |
| `search_news(query)` | Google News search (last 24h) for a specific keyword or event |
| `read_article(url)` | Reads an article's text, only for URLs a tool has already returned |
| `get_economic_calendar()` | Upcoming high-impact USD events (next 72h) |

### Guardrails

1. **Call budget**: at most 8 tool calls per run (`--max-tool-calls`). Calls beyond the budget are refused and the model is told to write the briefing; if it keeps calling tools, the run is abandoned.
2. **Link verification**: every URL in the final briefing must have been returned by a tool. A briefing with an invented or edited link, or with no links at all, is discarded.
3. **Fallback**: any failure (budget, failed link check, API error, too many turns) falls back to the fixed pipeline, so a briefing is always delivered.
4. **Trace logging**: every model turn (stop reason, token usage) and tool call (input, result summary, latency) is written to `traces/agent_<run>.jsonl`.

### Run it

```bash
# Print the briefing instead of sending it
python3 agent.py --lang en --dry-run

# Chinese edition, send to the Telegram channel
python3 agent.py --lang zh

# Offline tests (no API key or network needed)
python3 -m unittest discover tests
```

On GitHub: **Actions → Agent Briefing (prototype) → Run workflow** (dry run by default). The trace log is uploaded as the `agent-trace` artifact. The scheduled workflow (`bot.yml`) still runs the fixed pipeline.

## File Structure

| File | Description |
|------|-------------|
| `main.py` | Chinese edition |
| `main_en.py` | English edition |
| `agent.py` | Agent mode (prototype): tool calling with guardrails |
| `tests/test_agent.py` | Offline tests for the agent guardrails |
| `.github/workflows/bot.yml` | GitHub Actions scheduled workflow |
| `.github/workflows/agent.yml` | Manual workflow for agent mode (dry run by default) |
| `setup.sh` | Local cron job setup (Mac) |
| `requirements.txt` | Python dependencies |
| `.env.example` | Environment variable template |
| `.env` | Your private keys — **do not commit** |

## Requirements

- Python 3.10+
- Anthropic API key
- Telegram Bot Token

## Notes

- **Economic calendar** uses an unofficial ForexFactory JSON feed. If unavailable (404/429/timeout), the calendar section is silently skipped and the briefing still sends.
- **MarkdownV2 fallback**: if Telegram rejects the formatted message, it automatically retries as plain text.
- **API cost estimate**: ~3,000–4,000 tokens per run. At 60 runs/month ≈ $0.10–0.20 USD.
