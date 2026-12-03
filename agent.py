"""
agent.py — Agent mode (prototype) for the Telegram market briefing bot.

Fixed pipeline (main.py / main_en.py): the code decides which feeds to read,
and Claude only writes the summary.

Agent mode: Claude gets a set of tools and decides for itself which ones to
call (and how many times) before writing the briefing. Because an agent can
drift, four guardrails keep it safe:

  1. Call budget        — at most MAX_TOOL_CALLS tool calls per run.
  2. Link verification  — every URL in the briefing must have been returned
                          by a tool; otherwise the briefing is discarded.
  3. Fallback           — on any failure (budget, bad links, API error),
                          the run falls back to the fixed pipeline, so a
                          briefing is always delivered.
  4. Trace logging      — every model turn and tool call is written to
                          traces/agent_<run>.jsonl for later review.

Usage:
  python agent.py --lang zh             # Chinese edition, sends to Telegram
  python agent.py --lang en --dry-run   # English edition, prints instead
"""

import argparse
import importlib
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus

import feedparser
import requests

MAX_TOOL_CALLS = 8          # guardrail 1: total tool calls per run
MAX_TURNS = 10              # hard stop on model round-trips
MAX_BLOCKED_CALLS = 3       # tool calls attempted after the budget is spent
ARTICLE_CHAR_LIMIT = 2500   # keep read_article results small (cost)
SEARCH_RESULT_LIMIT = 5
TRACE_DIR = Path(__file__).parent / "traces"
TOPICS = ("macro", "trump", "markets", "ai")

URL_RE = re.compile(r"https?://[^\s)\]>]+")

TOOLS = [
    {
        "name": "get_topic_headlines",
        "description": "Get recent (last 12h), de-duplicated headlines for one "
                       "briefing topic from the bot's curated RSS feeds.",
        "input_schema": {
            "type": "object",
            "properties": {"topic": {"type": "string", "enum": list(TOPICS)}},
            "required": ["topic"],
        },
    },
    {
        "name": "search_news",
        "description": "Search Google News (last 24h) for a specific keyword or "
                       "event, when a topic is thin or a story needs context.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "Short English query, e.g. 'Fed Waller rate cut'"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_article",
        "description": "Read the text of one article. Only URLs previously "
                       "returned by get_topic_headlines or search_news are allowed.",
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    {
        "name": "get_economic_calendar",
        "description": "Upcoming high-impact USD economic events in the next 72 hours.",
        "input_schema": {"type": "object", "properties": {}},
    },
]


class AgentError(Exception):
    """Raised when the agent run must be abandoned (triggers the fallback)."""


# ── Tools ─────────────────────────────────────────────────────────────────────

class Toolbox:
    """Tools the model can call. Remembers every URL it hands out."""

    def __init__(self, bot):
        self.bot = bot                  # main (zh) or main_en module
        self.seen_urls: set[str] = set()
        self._news = None               # fetch_news() result, fetched once
        self.calendar = None            # fetch_calendar() result, fetched once

    def _expose(self, articles: list[dict]) -> list[dict]:
        self.seen_urls.update(a["link"] for a in articles)
        return [{
            "title": a["title"],
            "source": a["source"],
            "url": a["link"],
            "published": a.get("published", ""),
            "summary": a.get("summary", ""),
        } for a in articles]

    def get_topic_headlines(self, topic: str) -> dict:
        if topic not in TOPICS:
            return {"error": f"unknown topic '{topic}', use one of {list(TOPICS)}"}
        if self._news is None:
            self._news = self.bot.fetch_news()
        return {"topic": topic, "articles": self._expose(self._news.get(topic, []))}

    def search_news(self, query: str) -> dict:
        query = (query or "").strip()[:100]
        if not query:
            return {"error": "empty query"}
        url = ("https://news.google.com/rss/search?q="
               f"{quote_plus(query)}+when:1d&hl=en-US&gl=US&ceid=US:en")
        feed = feedparser.parse(url)
        if feed.get("bozo") and not feed.entries:
            return {"error": f"search failed: {feed.get('bozo_exception')}"}
        items = []
        for e in feed.entries:
            title, link = e.get("title", "").strip(), e.get("link", "")
            if not title or not link:
                continue
            dt = self.bot.parse_pub_date(e)
            if not self.bot.is_recent(dt, hours=24):
                continue
            source = (e.get("source") or {}).get("title", "Google News")
            items.append({"title": title, "link": link, "source": source,
                          "published": dt.isoformat() if dt else "", "summary": ""})
        items = self.bot.deduplicate(items)[:SEARCH_RESULT_LIMIT]
        return {"query": query, "articles": self._expose(items)}

    def read_article(self, url: str) -> dict:
        if url not in self.seen_urls:
            return {"error": "URL not allowed: only URLs returned by "
                             "get_topic_headlines or search_news can be read."}
        try:
            resp = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
        except Exception as e:
            return {"error": f"could not fetch article: {e}"}
        paragraphs = re.findall(r"<p[^>]*>(.*?)</p>", resp.text, flags=re.S | re.I)
        text = re.sub(r"\s+", " ", " ".join(self.bot.strip_html(p) for p in paragraphs)).strip()
        if not text:
            return {"error": "no readable text (page may need JavaScript or a subscription)"}
        return {"url": url, "text": text[:ARTICLE_CHAR_LIMIT]}

    def get_economic_calendar(self) -> dict:
        if self.calendar is None:
            self.calendar = self.bot.fetch_calendar()
        return {"events": [{
            "time_et": e["_dt"].strftime("%a %m/%d %H:%M"),
            "event": e.get("title", ""),
            "forecast": e.get("forecast") or "TBD",
            "previous": e.get("previous") or "-",
        } for e in self.calendar]}

    def dispatch(self, name: str, args: dict) -> dict:
        handler = {
            "get_topic_headlines": lambda: self.get_topic_headlines(args.get("topic", "")),
            "search_news": lambda: self.search_news(args.get("query", "")),
            "read_article": lambda: self.read_article(args.get("url", "")),
            "get_economic_calendar": self.get_economic_calendar,
        }.get(name)
        if handler is None:
            return {"error": f"unknown tool '{name}'"}
        try:
            return handler()
        except Exception as e:          # a broken tool must not crash the run
            return {"error": f"{name} failed: {e}"}


def result_digest(out: dict) -> dict:
    """Short summary of a tool result for the trace log."""
    if "error" in out:
        return {"error": out["error"]}
    if "articles" in out:
        return {"articles": len(out["articles"]),
                "titles": [a["title"][:80] for a in out["articles"][:3]]}
    if "text" in out:
        return {"chars": len(out["text"])}
    if "events" in out:
        return {"events": len(out["events"])}
    return {}


# ── Trace logging ─────────────────────────────────────────────────────────────

class Tracer:
    """Guardrail 4: one JSON line per event, so every run can be audited."""

    def __init__(self, run_id: str, directory: Path = TRACE_DIR):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / f"agent_{run_id}.jsonl"

    def log(self, **record) -> None:
        record["ts"] = datetime.now(timezone.utc).isoformat()
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        print(f"[TRACE] {line[:240]}")


# ── Prompts ───────────────────────────────────────────────────────────────────

FORMAT_EN = """### Format rules (Telegram MarkdownV2):
- Bold: single asterisk *text* (e.g. *Macro & Fed*, *$NVDA*)
- Hyperlinks: [Source: Brief title](full URL)
- Plain text: no extra symbols, no HTML tags

### Message format:

🌐 Daily Market Briefing
📅 {date_str}  |  {edition_icon}

📊 *Macro & Fed*
Integrate background, market reaction, and forward implications into one fluent paragraph (max 3 sentences).
▸ [Source: Brief title](full URL)
Watchlist: sector name · sector name　$TICKER1  $TICKER2  $TICKER3

🇺🇸 *Trump & Policy*
(same format: paragraph + source link + watchlist)

📈 *Markets*
(same format)

🤖 *AI & Tech*
(same format)

Rules:
- Watchlist: 1-2 sector names, then 2-3 most directly related US tickers.
- If a topic has no articles, write (No recent news) and omit the watchlist line.
- Do not add backslashes to escape any characters; escaping is handled automatically."""

FORMAT_ZH = """### 格式規範（Telegram MarkdownV2）：
- 粗體用單星號：*文字*（例如：*總體經濟與聯準會*、*$NVDA*）
- 超連結用：[來源名稱：繁體中文簡短標題](完整網址)
- 普通文字不加任何符號，不使用 HTML 標籤

### 訊息格式：

🌐 每日市場快報
📅 {date_str}  |  {edition_icon}

📊 *總體經濟與聯準會*
整合背景、市場反應與後續影響，寫成一段流暢的中文摘要（3句以內，不分段）。
▸ [來源名稱：繁體中文簡短標題](完整連結)
板塊關注：相關板塊中文名稱　*$代號1* *$代號2* *$代號3*

🇺🇸 *川普與政策*
（同格式：摘要 + 來源連結 + 板塊關注）

📈 *市場行情*
（同格式）

🤖 *AI 與科技*
（同格式）

規則：
- 板塊關注：先寫1-2個中文板塊名稱，再列2-3個最直接相關的美股代號（加粗）。
- 若某主題無文章，在該區塊寫（暫無相關新聞），板塊關注那行省略。
- 所有內容一律使用繁體中文，股票代號保留英文。
- 不要自己加反斜線（\\）跳脫任何符號，系統會自動處理。"""

SYSTEM_EN = """You are a financial news analyst agent preparing the {edition_icon} Telegram market briefing for {date_str} ET.

You have tools to gather news. Work like this:
1. Call get_topic_headlines for each topic: macro, trump, markets, ai.
2. Only if a topic is thin, or one story clearly needs more context, use search_news or read_article. Skip what you don't need.
3. Call get_economic_calendar only if upcoming data releases matter to the story.
4. You have a budget of {budget} tool calls in total. When you have enough, stop calling tools and write the briefing.

Hard rules:
- Every link you cite must be a URL returned by a tool. Never invent or edit URLs. Links are checked automatically and the briefing is discarded if any link fails the check.
- Base every statement on the tool results; do not add facts from memory.
- Your final message must contain only the briefing, in the exact format below. Write all content in English.

{format_block}"""

SYSTEM_ZH = """你是一位金融新聞分析 Agent，負責製作 {date_str} ET 的 Telegram 市場快報（{edition_icon}）。

你可以使用工具蒐集新聞，請依照以下方式進行：
1. 對每個主題呼叫 get_topic_headlines：macro、trump、markets、ai。
2. 只有在某個主題新聞太少、或某則新聞明顯需要更多背景時，才使用 search_news 或 read_article；用不到就跳過。
3. 只有在即將公布的經濟數據對內容有影響時，才呼叫 get_economic_calendar。
4. 工具呼叫總共只有 {budget} 次額度。資料足夠時就停止呼叫工具，開始撰寫快報。

嚴格規則：
- 引用的每個連結都必須是工具回傳過的網址，不得編造或修改網址。系統會自動檢查連結，只要有一個不符，整份快報就會作廢。
- 每一句內容都要根據工具查到的資料，不可憑記憶補充事實。
- 最後的回覆只能包含快報本身，並完全依照下方格式。

{format_block}"""

KICKOFF = {
    "en": "Build today's briefing. Start by gathering headlines for each topic.",
    "zh": "請製作今天的市場快報，先查詢各主題的新聞。",
}


def build_system_prompt(lang: str, edition: str, date_str: str, budget: int) -> str:
    if lang == "zh":
        icon = "🌅 早報" if edition == "morning" else "🌙 晚報"
        fmt = FORMAT_ZH.format(date_str=date_str, edition_icon=icon)
        return SYSTEM_ZH.format(date_str=date_str, edition_icon=icon, budget=budget, format_block=fmt)
    icon = "🌅 Morning" if edition == "morning" else "🌙 Evening"
    fmt = FORMAT_EN.format(date_str=date_str, edition_icon=icon)
    return SYSTEM_EN.format(date_str=date_str, edition_icon=icon, budget=budget, format_block=fmt)


# ── Agent loop ────────────────────────────────────────────────────────────────

def run_agent(bot, client, lang: str, edition: str, date_str: str, tracer: Tracer,
              max_tool_calls: int = MAX_TOOL_CALLS, max_turns: int = MAX_TURNS):
    """Let Claude call tools until it writes the briefing. Returns (text, toolbox)."""
    toolbox = Toolbox(bot)
    system = build_system_prompt(lang, edition, date_str, max_tool_calls)
    messages = [{"role": "user", "content": KICKOFF[lang]}]
    calls = blocked = 0

    for turn in range(1, max_turns + 1):
        resp = client.messages.create(model=bot.MODEL, max_tokens=8192, system=system,
                                      tools=TOOLS, messages=messages)
        usage = getattr(resp, "usage", None)
        tracer.log(event="model_turn", turn=turn, stop_reason=resp.stop_reason,
                   input_tokens=getattr(usage, "input_tokens", None),
                   output_tokens=getattr(usage, "output_tokens", None))

        if resp.stop_reason == "refusal":
            raise AgentError("model refused the request")

        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason != "tool_use" or not tool_uses:
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            if not text:
                raise AgentError("model returned no briefing text")
            return text, toolbox

        messages.append({"role": "assistant", "content": resp.content})
        results = []
        for tu in tool_uses:
            if calls >= max_tool_calls:                   # guardrail 1
                blocked += 1
                out = {"error": "Tool budget exhausted. Do not call more tools; "
                                "write the final briefing now with what you have."}
                tracer.log(event="tool_blocked", turn=turn, tool=tu.name, input=tu.input)
            else:
                calls += 1
                t0 = time.time()
                out = toolbox.dispatch(tu.name, tu.input or {})
                tracer.log(event="tool_call", turn=turn, call=calls, tool=tu.name,
                           input=tu.input, result=result_digest(out),
                           ms=int((time.time() - t0) * 1000))
            results.append({"type": "tool_result", "tool_use_id": tu.id,
                            "content": json.dumps(out, ensure_ascii=False)})
        messages.append({"role": "user", "content": results})

        if blocked >= MAX_BLOCKED_CALLS:
            raise AgentError(f"kept calling tools after the budget of {max_tool_calls} was spent")

    raise AgentError(f"no briefing after {max_turns} turns")


def verify_links(text: str, allowed: set[str]) -> tuple[set[str], list[str]]:
    """Guardrail 2: every cited URL must have come from a tool result."""
    cited = {u.rstrip(".,;") for u in URL_RE.findall(text)}
    unverified = sorted(u for u in cited if u not in allowed)
    return cited, unverified


# ── Delivery ──────────────────────────────────────────────────────────────────

def preview(msg: str) -> str:
    """How the message reads in Telegram: link titles only, no escape backslashes."""
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", msg)
    return re.sub(r"\\(.)", r"\1", text)


def print_message(msg: str) -> None:
    print("=" * 60)
    print(preview(msg))
    print("=" * 60)


def run_fixed_pipeline(bot, edition: str, date_str: str, deliver) -> None:
    """Guardrail 3: the original, deterministic pipeline from main.py / main_en.py."""
    news = bot.fetch_news()
    calendar = bot.fetch_calendar()
    msg = bot.summarize(news, edition, date_str)
    cal_section = bot.format_calendar_section(calendar)
    if cal_section:
        msg = msg + "\n" + cal_section
    deliver(msg)


def run(bot, client, lang: str, deliver, tracer: Tracer, now_et: datetime,
        max_tool_calls: int = MAX_TOOL_CALLS) -> str:
    """Run the agent; fall back to the fixed pipeline on any failure.
    Returns which path delivered the briefing: 'agent' or 'fixed_pipeline'."""
    edition = "morning" if 6 <= now_et.hour < 18 else "evening"
    date_str = now_et.strftime("%B %d, %Y")
    tracer.log(event="start", lang=lang, edition=edition, budget=max_tool_calls)

    try:
        text, toolbox = run_agent(bot, client, lang, edition, date_str, tracer,
                                  max_tool_calls=max_tool_calls)
        cited, unverified = verify_links(text, toolbox.seen_urls)
        if not cited:
            raise AgentError("briefing cites no source links")
        if unverified:
            raise AgentError(f"{len(unverified)} cited link(s) not returned by any tool: {unverified[:3]}")
        tracer.log(event="links_verified", cited=len(cited))

        msg = bot.escape_mdv2(text)
        calendar = toolbox.calendar if toolbox.calendar is not None else bot.fetch_calendar()
        cal_section = bot.format_calendar_section(calendar)
        if cal_section:
            msg = msg + "\n" + cal_section
        deliver(msg)
        tracer.log(event="delivered", path="agent")
        return "agent"
    except Exception as e:
        tracer.log(event="fallback", reason=str(e))
        print(f"[WARN] Agent run failed ({e}); falling back to the fixed pipeline.")
        run_fixed_pipeline(bot, edition, date_str, deliver)
        tracer.log(event="delivered", path="fixed_pipeline")
        return "fixed_pipeline"


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Agent mode for the market briefing bot")
    parser.add_argument("--lang", choices=["zh", "en"], default="zh")
    parser.add_argument("--dry-run", action="store_true", help="print instead of sending")
    parser.add_argument("--max-tool-calls", type=int, default=MAX_TOOL_CALLS)
    args = parser.parse_args(argv)

    bot = importlib.import_module("main" if args.lang == "zh" else "main_en")
    now_et = datetime.now(bot.ET)
    tracer = Tracer(now_et.strftime("%Y%m%d_%H%M%S") + f"_{args.lang}")
    deliver = print_message if args.dry_run else bot.send_telegram

    try:
        path = run(bot, bot.CLIENT, args.lang, deliver, tracer, now_et, args.max_tool_calls)
        print(f"[INFO] Briefing delivered via {path}. Trace: {tracer.path}")
    except Exception as e:
        if not args.dry_run:
            bot.send_error(f"agent.py failed (agent and fallback): {e}")
        raise


if __name__ == "__main__":
    main()
