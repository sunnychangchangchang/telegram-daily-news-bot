"""Offline tests for agent.py — no network, no API key needed.

A scripted fake Claude client drives the agent loop, so each guardrail
(call budget, link verification, fallback, trace logging) can be checked.
Run:  python -m unittest discover tests
"""
import json
import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agent  # noqa: E402

ET = ZoneInfo("America/New_York")
URL_MACRO = "https://example.com/fed-holds-rates"
URL_AI = "https://example.com/new-ai-model"


def make_bot():
    """Stand-in for main / main_en: same function names, no network."""
    news = {
        "macro": [{"title": "Fed holds rates", "link": URL_MACRO, "source": "Reuters",
                   "published": "", "summary": ""}],
        "trump": [], "markets": [],
        "ai": [{"title": "New AI model released", "link": URL_AI, "source": "The Verge",
                "published": "", "summary": ""}],
    }
    bot = types.SimpleNamespace()
    bot.MODEL = "test-model"
    bot.fetch_news = lambda: news
    bot.fetch_calendar = lambda: []
    bot.format_calendar_section = lambda events: ""
    bot.escape_mdv2 = lambda text: text
    bot.strip_html = lambda s: s
    bot.parse_pub_date = lambda e: None
    bot.is_recent = lambda dt, hours=12: True
    bot.deduplicate = lambda items: items
    bot.summarize = lambda news, edition, date_str: "FIXED PIPELINE BRIEFING"
    return bot


def tool_use(id_, name, input_):
    return NS(type="tool_use", id=id_, name=name, input=input_)


def text(t):
    return NS(type="text", text=t)


class FakeClient:
    """Returns pre-scripted responses; repeats the last one when exhausted."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = 0
        self.messages = NS(create=self._create)

    def _create(self, **kwargs):
        resp = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return resp


def resp(stop_reason, *blocks):
    return NS(stop_reason=stop_reason, content=list(blocks),
              usage=NS(input_tokens=100, output_tokens=50))


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tracer = agent.Tracer("test", Path(self.tmp.name))
        self.sent = []
        self.now = datetime(2026, 12, 3, 8, 0, tzinfo=ET)

    def tearDown(self):
        self.tmp.cleanup()

    def events(self):
        return [json.loads(l)["event"] for l in self.tracer.path.read_text().splitlines()]

    def run_agent(self, client, **kw):
        return agent.run(make_bot(), client, "en", self.sent.append, self.tracer, self.now, **kw)

    def test_happy_path_delivers_agent_briefing(self):
        client = FakeClient([
            resp("tool_use", tool_use("t1", "get_topic_headlines", {"topic": "macro"})),
            resp("tool_use", tool_use("t2", "get_topic_headlines", {"topic": "ai"})),
            resp("end_turn", text(f"*Macro & Fed*\n▸ [Reuters: Fed holds]({URL_MACRO})\n"
                                  f"*AI & Tech*\n▸ [Verge: New model]({URL_AI})")),
        ])
        path = self.run_agent(client)
        self.assertEqual(path, "agent")
        self.assertIn(URL_MACRO, self.sent[0])
        self.assertEqual(self.events().count("tool_call"), 2)
        self.assertIn("links_verified", self.events())

    def test_fabricated_link_triggers_fallback(self):
        client = FakeClient([
            resp("tool_use", tool_use("t1", "get_topic_headlines", {"topic": "macro"})),
            resp("end_turn", text("▸ [Made up](https://fake-news.example/invented)")),
        ])
        path = self.run_agent(client)
        self.assertEqual(path, "fixed_pipeline")
        self.assertEqual(self.sent, ["FIXED PIPELINE BRIEFING"])
        self.assertIn("fallback", self.events())

    def test_budget_exhausted_triggers_fallback(self):
        looping = resp("tool_use", tool_use("t", "get_topic_headlines", {"topic": "macro"}))
        path = self.run_agent(FakeClient([looping]), max_tool_calls=2)
        self.assertEqual(path, "fixed_pipeline")
        self.assertEqual(self.events().count("tool_call"), 2)          # budget honoured
        self.assertGreaterEqual(self.events().count("tool_blocked"), 1)

    def test_no_links_triggers_fallback(self):
        path = self.run_agent(FakeClient([resp("end_turn", text("Markets were calm."))]))
        self.assertEqual(path, "fixed_pipeline")

    def test_api_error_triggers_fallback(self):
        class Broken:
            messages = NS(create=lambda **kw: (_ for _ in ()).throw(RuntimeError("API down")))
        self.assertEqual(self.run_agent(Broken()), "fixed_pipeline")

    def test_thinking_block_before_text_is_ignored(self):
        client = FakeClient([
            resp("tool_use", tool_use("t1", "get_topic_headlines", {"topic": "macro"})),
            resp("end_turn", NS(type="thinking", thinking="..."),
                 text(f"▸ [Reuters: Fed holds]({URL_MACRO})")),
        ])
        self.assertEqual(self.run_agent(client), "agent")

    def test_refusal_triggers_fallback(self):
        self.assertEqual(self.run_agent(FakeClient([resp("refusal")])), "fixed_pipeline")

    def test_read_article_rejects_unseen_url(self):
        box = agent.Toolbox(make_bot())
        self.assertIn("error", box.read_article("https://evil.example/page"))

    def test_unknown_tool_returns_error_instead_of_crashing(self):
        box = agent.Toolbox(make_bot())
        self.assertIn("error", box.dispatch("delete_everything", {}))

    def test_verify_links(self):
        cited, bad = agent.verify_links(f"[a]({URL_MACRO}) [b](https://x.example/y).",
                                        {URL_MACRO})
        self.assertEqual(bad, ["https://x.example/y"])
        self.assertEqual(len(cited), 2)


class FormattingTests(unittest.TestCase):
    """Telegram MarkdownV2 escaping in the real bot modules."""

    def test_model_escaped_text_is_not_escaped_twice(self):
        import main, main_en
        raw = "Unemployment 4\\.1%  \\| [Wall St\\.: title](https://x.example/a?b=1) *$NVDA*"
        for m in (main, main_en):
            out = m.escape_mdv2(raw)
            self.assertNotIn("\\\\", out)                 # no double backslash
            self.assertIn("4\\.1%", out)
            self.assertIn("(https://x.example/a?b=1)", out)   # URL untouched

    def test_calendar_event_names_in_new_forexfactory_style(self):
        import main
        self.assertEqual(main._zh_event_name("Average Hourly Earnings m/m"), "平均時薪 月增率")
        self.assertEqual(main._zh_event_name("Non-Farm Employment Change"), "非農就業人數")
        self.assertEqual(main._zh_event_name("Unknown Event"), "")

    def test_dry_run_preview_hides_urls_and_backslashes(self):
        shown = agent.preview("▸ [CNBC：標題](https://cnbc.example/x) 4\\.1%")
        self.assertEqual(shown, "▸ CNBC：標題 4.1%")


if __name__ == "__main__":
    unittest.main()
