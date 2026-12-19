import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app import ai_budget, auto_draft, db, openrouter, reply_classifier, scheduler, smartlead
from app.config import settings

MODEL = "claude-sonnet-5-5"


class Refused(Exception):
    status_code = 400


class AiBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        for name, value in (
            ("db_path", str(Path(tmp.name) / "responder.db")), ("ai_budget_db", ""),
            ("daily_ai_budget_usd", 1.0), ("auto_draft_replies", False),
        ):
            p = patch.object(settings, name, value)
            p.start()
            self.addCleanup(p.stop)
        db.init_db()

    def _client(self, **usage):
        inner = MagicMock()
        inner.messages.create.return_value = SimpleNamespace(usage=SimpleNamespace(**usage))
        return inner, ai_budget._Client(inner)

    def _call(self, client):
        return client.messages.create(model=MODEL, max_tokens=4096, messages=[{"role": "user", "content": "hi"}])

    def test_a_runaway_loop_stops_at_the_limit(self):
        inner, client = self._client(input_tokens=5000, output_tokens=2000)  # $0.03
        with self.assertRaises(ai_budget.BudgetExceeded):
            for _ in range(1100):
                self._call(client)
        self.assertLessEqual(ai_budget.spent_today(), 1.0)
        self.assertLess(inner.messages.create.call_count, 40)

    def test_real_cost_replaces_the_reservation(self):
        _, client = self._client(
            input_tokens=1000, output_tokens=1000, cache_read_input_tokens=10000,
            cache_creation_input_tokens=10000,
            cache_creation=SimpleNamespace(ephemeral_1h_input_tokens=10000),
            server_tool_use=SimpleNamespace(web_search_requests=2),
        )
        self._call(client)
        self.assertAlmostEqual(ai_budget.spent_today(), 0.002 + 0.01 + 0.002 + 0.04 + 0.02)

    def test_refused_call_is_free_but_a_timeout_keeps_its_reservation(self):
        inner, client = self._client()
        inner.messages.create.side_effect = Refused()
        with self.assertRaises(Refused):
            self._call(client)
        self.assertEqual(ai_budget.spent_today(), 0)
        inner.messages.create.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self._call(client)
        self.assertGreater(ai_budget.spent_today(), 0)

    def test_no_ledger_means_no_spending(self):
        inner, client = self._client(input_tokens=1, output_tokens=1)
        with patch.object(ai_budget, "_connect", side_effect=OSError("disk")):
            with self.assertRaises(ai_budget.BudgetExceeded):
                self._call(client)
        inner.messages.create.assert_not_called()

    def test_openrouter_counts_and_is_blocked(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"choices": [{"message": {"content": "ok"}}], "usage": {"cost": 0.02}}
        with patch.object(settings, "openrouter_api_key", "k"), \
                patch.object(ai_budget, "_price", return_value=(1.0, 2.0)), \
                patch.object(openrouter.httpx, "post", return_value=resp) as post:
            openrouter.complete("a/b", "s", "u")
            self.assertAlmostEqual(ai_budget.spent_today(), 0.02)
            ai_budget.reserve(MODEL, 0.979)
            with self.assertRaises(ai_budget.BudgetExceeded):
                openrouter.complete("a/b", "s", "u")
        self.assertEqual(post.call_count, 1)

    def test_out_of_budget_is_not_a_verdict(self):
        with patch.object(reply_classifier.llm, "complete_for", side_effect=ai_budget.BudgetExceeded("x")):
            with self.assertRaises(ai_budget.BudgetExceeded):
                reply_classifier.classify("We have a question about the offer")

    def _catch_scan(self, times, create_draft):
        with db.db_session() as conn:
            db.upsert_lead_state(conn, 20, 10, interested=1, status="awaiting_reply",
                                 category="reply", category_message_id="<r1>")
        history = [
            {"type": "SENT", "time": "2026-12-01T10:00:00Z", "message_id": "<s1>", "email_body": "Hi"},
            {"type": "REPLY", "time": "2026-12-02T10:00:00Z", "message_id": "<r1>", "email_body": "Tell me more"},
        ]
        with patch.object(scheduler, "_reply_campaign_batch", return_value={10}), \
                patch.object(scheduler, "run_new_reply_poll"), \
                patch.object(smartlead, "get_message_history_bulk", return_value={"20": {"history": history}}), \
                patch.object(scheduler.lead_temperature, "record"), \
                patch.object(scheduler.pipeline, "create_draft", create_draft):
            for _ in range(times):
                scheduler.run_reply_catch_scan()

    def test_a_reply_is_not_drafted_without_a_click(self):
        create = MagicMock()
        self._catch_scan(3, create)
        create.assert_not_called()
        with db.db_session() as conn:
            self.assertEqual(db.get_lead_state(conn, 20, 10)["category"], "reply")

    def test_even_when_enabled_a_failing_draft_is_tried_once(self):
        # 18 Dec 2026: an empty draft raised, and the lead was paid for every pass.
        create = MagicMock(side_effect=RuntimeError("OneBody review: draft is empty"))
        with patch.object(settings, "auto_draft_replies", True):
            self._catch_scan(5, create)
            self.assertEqual(create.call_count, 1)
            self.assertTrue(auto_draft.claim(10, 20, "<r2>"))

    def test_no_code_builds_an_unmetered_client(self):
        app = Path(__file__).parent.parent / "app"
        bad = [p.name for p in app.rglob("*.py") if p.name != "ai_budget.py"
               and re.search(r"anthropic\.Anthropic\((?!\))|import anthropic|from anthropic", p.read_text(encoding="utf-8"))]
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
