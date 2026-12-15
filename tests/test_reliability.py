import asyncio
import hashlib
import hmac
import json
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app import db, drafter, interested_sheet, main, pipeline, reply_classifier, scheduler, smartlead, webhook
from app.config import settings


class _NoStartThread:
    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        pass


class ReliabilityTests(unittest.TestCase):
    def test_inbox_groups_statuses_and_prioritizes_oldest_followups(self):
        with db.db_session() as conn:
            for lead_id, category, date in (
                (1, "waiting", "2026-10-26T10:00:00+00:00"),
                (2, "followup", "2026-10-25T10:00:00+00:00"),
                (3, "reply", "2026-10-23T10:00:00+00:00"),
                (4, "followup", "2026-10-20T10:00:00+00:00"),
                (5, "reply", "2026-10-25T12:00:00+03:00"),
                (6, "waiting", "2026-10-20T10:00:00+00:00"),
                (7, "reply", None), (8, "followup", None),
                (9, "auto_reply", "2026-10-26T11:00:00+00:00"),
                (10, "reply", "2026-10-25T10:00:00+00:00"),
            ):
                db.upsert_lead_state(conn, lead_id, 10, interested=1,
                    category=category, last_message_at=date,
                    temperature="hot" if lead_id in (1, 2, 3) else "cold",
                    snooze_until="2020-01-01T00:00:00+00:00" if lead_id == 6 else None)
            self.assertEqual([r["lead_id"] for r in db.list_inbox(conn)],
                             [10, 5, 3, 7, 4, 2, 8, 1, 6, 9])

    def test_browser_inbox_sort_keeps_groups_with_saved_date_sort(self):
        source = Path("app/static/app.js").read_text(encoding="utf-8")
        start = source.index("function applySortOrder()")
        end = source.index("// ---------- campaign filter", start)
        script = """
const assert = require('node:assert/strict');
const CATEGORY_ORDER = ['reply', 'followup', 'waiting'];
const leadCategory = (lead) => lead.category || 'waiting';
const state = { view: 'inbox', sortOrder: 'default', leads: [] };
const rows = [
  ['w-new', 'waiting', '2026-10-26'], ['f-new', 'followup', '2026-10-25'],
  ['r-old', 'reply', '2026-10-20'], ['f-old', 'followup', '2026-10-20'],
  ['r-new', 'reply', '2026-10-25'], ['w-old', 'waiting', '2026-10-20'],
  ['f-missing', 'followup', null], ['r-invalid', 'reply', 'invalid']
].map(([id, category, last_message_at_raw]) => ({id, category, last_message_at_raw}));
""" + source[start:end] + """
for (const [order, expected] of [
  ['default', ['r-new', 'r-old', 'r-invalid', 'f-old', 'f-new', 'f-missing', 'w-new', 'w-old']],
  ['date_desc', ['r-new', 'r-old', 'r-invalid', 'f-new', 'f-old', 'f-missing', 'w-new', 'w-old']],
  ['date_asc', ['r-old', 'r-new', 'r-invalid', 'f-old', 'f-new', 'f-missing', 'w-old', 'w-new']]
]) {
  state.sortOrder = order;
  state.leads = [...rows];
  applySortOrder();
  assert.deepEqual(state.leads.map(l => l.id), expected);
}
state.leads = rows.filter(l => l.category !== 'reply');
state.sortOrder = 'default';
applySortOrder();
assert.deepEqual(state.leads.map(l => l.id), ['f-old', 'f-new', 'f-missing', 'w-new', 'w-old']);
state.view = 'archive';
state.leads = [...rows];
applySortOrder();
assert.deepEqual(state.leads, rows);
"""
        subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)

    def test_booked_location_priority_uses_actual_clinic_and_keeps_unknowns(self):
        from app import client_assets
        with patch.object(client_assets, "CLIENT_DIR", client_assets.REPO_ROOT / "clients" / "onebodyldn"):
            for location, expected in (("One Body LDN - Mill Hill", "Yes"),
                                       (" one body ldn – ALDGATE EAST ", "Yes"),
                                       ("High Street Kensington", "Yes"),
                                       ("One Body LDN - Shoreditch", "No"),
                                       ("", "Unknown"), ("New unknown clinic", "Unknown"),
                                       ("Wimbledon Village", "Unknown")):
                with self.subTest(location=location):
                    self.assertEqual(client_assets.booking_location_priority(location), expected)

    def test_booking_retry_enriches_location_without_duplicate_or_erasing_it(self):
        row = self._booking_row("provider-1", "a@x.com", "42") + [""]
        with patch.object(settings, "interested_sheet_id", "sheet-1"), patch.object(
            interested_sheet, "_ensure_booking_tabs"
        ), patch.object(interested_sheet, "_booking_rows", return_value=[(2, row)]), patch.object(
            interested_sheet.client_assets, "booking_location_priority", return_value="Yes"
        ), patch.object(interested_sheet.sheets, "write_range") as write, patch.object(
            interested_sheet.sheets, "append_row"
        ) as append:
            status = interested_sheet.record_booking(booking_id="provider-1", location="Mill Hill",
                recorded_at="now", attribution=interested_sheet.ATTRIBUTION_CONTACTED)
            self.assertEqual(status, "duplicate")
            self.assertEqual([c.args[2:] for c in write.call_args_list], [("G2", ["Mill Hill"]), ("M2", ["Yes"])])
            append.assert_not_called()
            row[6], row[12] = "Mill Hill", "Yes"
            write.reset_mock()
            interested_sheet.record_booking(booking_id="provider-1", recorded_at="now",
                attribution=interested_sheet.ATTRIBUTION_CONTACTED)
            write.assert_not_called()

    def test_negative_reply_poll_is_visible_only_when_enabled(self):
        from app.detector import NormalizedMessage
        message = NormalizedMessage("reply", datetime.now(timezone.utc), "remote-reply", "We've gone fully remote for now.")
        recent = [dict(email_lead_id="20", email_campaign_id=10,
                       lead_category_id=3, last_reply_time=message.timestamp.isoformat(),
                       lead_first_name="Ryan", lead_last_name="Chana",
                       lead_email="ryan@example.com", email_campaign_name="London")]
        with patch.object(smartlead, "list_recent_replies", return_value=recent), patch.object(
            smartlead, "fetch_categories", return_value={"Not Interested": 3}
        ), patch.object(pipeline, "fetch_normalized_thread", return_value=[message]) as fetch, patch.object(
            pipeline, "create_draft"
        ) as draft, patch.object(smartlead, "update_lead_category") as recategorize:
            with patch.object(settings, "show_not_interested_leads", False):
                scheduler.run_new_reply_poll()
                with db.db_session() as conn:
                    self.assertIsNone(db.get_lead_state(conn, 20, 10))
            with patch.object(settings, "show_not_interested_leads", True):
                scheduler.run_new_reply_poll()
                scheduler.run_new_reply_poll()
            with db.db_session() as conn:
                row = db.get_lead_state(conn, 20, 10)
                self.assertEqual(row["category"], "not_interested")
                self.assertEqual(row["smartlead_category"], "Not Interested")
                self.assertEqual(row["name"], "Ryan Chana")
                self.assertIn("remote", row["last_message_preview"])
                self.assertEqual(len(db.list_inbox(conn)), 1)
            fetch.assert_called_once()
            draft.assert_not_called()
            recategorize.assert_not_called()

    def test_negative_import_preserves_manual_archive_and_suppression(self):
        lead = dict(id=20, campaign_id=10, first_name="Ryan", email="ryan@example.com")
        for status in ("booked", "stopped", "blacklisted"):
            with self.subTest(status=status), patch.object(pipeline, "fetch_normalized_thread") as fetch:
                with db.db_session() as conn:
                    db.upsert_lead_state(conn, 20, 10, status=status)
                scheduler._show_not_interested_lead(lead, "London", "Not Interested")
                with db.db_session() as conn:
                    self.assertEqual(db.get_lead_state(conn, 20, 10)["status"], status)
                fetch.assert_not_called()
        with db.db_session() as conn:
            db.upsert_lead_state(conn, 20, 10, status="active", name="Correct Name", name_locked=1,
                                 archived_at=db.now_iso(), archive_reason="manual", last_message_at=db.now_iso())
        scheduler._show_not_interested_lead(lead, "London", "Not Interested")
        with db.db_session() as conn:
            row = db.get_lead_state(conn, 20, 10)
            self.assertEqual(row["name"], "Correct Name")
            self.assertEqual(row["archive_reason"], "manual")
            self.assertEqual(len(db.list_inbox(conn)), 0)
            db.upsert_lead_state(conn, 20, 10, archive_reason="Not Interested")
        scheduler._show_not_interested_lead(lead, "London", "Not Interested")
        with db.db_session() as conn:
            self.assertEqual(len(db.list_inbox(conn)), 1)

    def test_replaying_old_reply_preserves_snooze_but_new_reply_clears_it(self):
        with db.db_session() as conn:
            db.upsert_lead_state(conn, 20, 10, interested=1,
                                 last_message_at="2026-10-01T09:00:00+00:00",
                                 snooze_until="2026-11-01T09:00:00+00:00")
            db.mark_lead_replied(conn, 20, 10, preview="Thanks",
                                 received_at="2026-10-01T09:00:00+00:00")
            self.assertEqual(db.get_lead_state(conn, 20, 10)["snooze_until"],
                             "2026-11-01T09:00:00+00:00")
            db.mark_lead_replied(conn, 20, 10, preview="One more question",
                                 received_at="2026-10-02T09:00:00+00:00")
            self.assertIsNone(db.get_lead_state(conn, 20, 10)["snooze_until"])

    def test_reply_in_subsequence_inherits_booking_from_parent_campaign(self):
        with db.db_session() as conn:
            db.upsert_lead_state(conn, 20, 10, interested=1)
            db.mark_lead_booked(conn, 20, 10)
            db.mark_lead_replied(conn, 20, 11, preview="Booked in for Wednesday!",
                                 received_at="2026-11-23T10:02:00+00:00")
            row = db.get_lead_state(conn, 20, 11)
            self.assertEqual(row["status"], "booked")
            self.assertEqual(row["last_message_preview"], "Booked in for Wednesday!")
            db.mark_lead_replied(conn, 21, 11, preview="Sounds good",
                                 received_at="2026-11-23T10:02:00+00:00")
            self.assertEqual(db.get_lead_state(conn, 21, 11)["status"], "awaiting_reply")

    def test_bulk_history_splits_large_campaign_and_preserves_all_threads(self):
        def respond(method, path, **kwargs):
            ids = kwargs["json"]["lead_ids"]
            self.assertLessEqual(len(ids), 100)
            self.assertEqual(kwargs["api_key"], "client-key")
            return {lid: {"history": [{"message_id": lid}]} for lid in ids}

        with patch.object(smartlead, "_request", side_effect=respond) as request:
            result = smartlead.get_message_history_bulk(10, list(range(211)), api_key="client-key")
        self.assertEqual(len(result), 211)
        self.assertEqual([len(c.kwargs["json"]["lead_ids"]) for c in request.call_args_list], [100, 100, 11])
        self.assertEqual(result["210"]["history"][0]["message_id"], "210")

    def test_bulk_history_never_returns_partial_result_after_failure(self):
        with patch.object(smartlead, "_request", side_effect=[{"1": {"history": []}}, smartlead.SmartleadError("throttled")]):
            with self.assertRaises(smartlead.SmartleadError):
                smartlead.get_message_history_bulk(10, list(range(101)))

    def test_restoring_interested_recomputes_due_or_unanswered_status(self):
        from app.detector import NormalizedMessage
        for kind, expected in (("sent", "followup"), ("reply", "reply")):
            with self.subTest(kind=kind):
                with db.db_session() as conn:
                    db.upsert_lead_state(conn, 20, 10, category="waiting", interested=0, archived_at=db.now_iso())
                thread = [NormalizedMessage(kind, datetime.now(timezone.utc) - timedelta(days=35), "last", "Hello")]
                with patch.object(main, "require_auth", return_value=None), patch.object(settings, "dry_run", True), patch.object(pipeline, "fetch_normalized_thread", return_value=thread), patch.object(settings, "followup_wait_days", (3,)), patch.object(settings, "detect_language", False), patch.object(scheduler.signatures, "is_sendable", return_value=True):
                    client = TestClient(main.app)
                    response = client.post("/api/leads/10/20/category", json={"category_name": "Interested"})
                self.assertEqual(response.status_code, 200, response.text)
                with db.db_session() as conn:
                    state = db.get_lead_state(conn, 20, 10)
                    self.assertEqual(state["category"], expected)
                    self.assertEqual(state["interested"], 1)
                    self.assertIsNone(state["archived_at"])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = settings.db_path
        settings.db_path = str(Path(self.tmp.name) / "test.db")
        db.init_db()

    def tearDown(self):
        settings.db_path = self.old_db_path
        self.tmp.cleanup()

    def _scheduled_followup(self) -> int:
        with db.db_session() as conn:
            return db.create_draft(conn, lead_id=20, campaign_id=10, kind="followup",
                                   body_html="<p>Hi</p>", status="scheduled",
                                   scheduled_at="2020-01-01T00:00:00+00:00")

    def test_permanent_smartlead_error_stops_retrying_the_draft(self):
        draft_id = self._scheduled_followup()
        err = smartlead.SmartleadError(
            'POST /campaigns/10/reply-email-thread failed: 400 {"message":"Invalid campaign id (or) email account not found!"}',
            status_code=400,
        )
        with patch.object(scheduler, "_send_due_draft", side_effect=err):
            scheduler.run_due_send_loop()
        with patch.object(scheduler, "_send_due_draft") as send:
            scheduler.run_due_send_loop()
        send.assert_not_called()
        with db.db_session() as conn:
            draft = db.get_draft(conn, draft_id)
        self.assertEqual(draft["status"], "aborted")
        self.assertIn("email account not found", draft["send_error"])

    def test_email_date_header_timestamp_is_parsed(self):
        from app import detector
        dt = detector._parse_timestamp("Thu, 5 Nov 2026 00:22:45 -0800")
        self.assertEqual(dt, datetime(2026, 11, 5, 8, 22, 45, tzinfo=timezone.utc))
        self.assertEqual(detector._parse_timestamp("2026-11-05T08:22:45Z"), dt)

    def test_transient_smartlead_error_keeps_the_draft_scheduled(self):
        draft_id = self._scheduled_followup()
        err = smartlead.SmartleadError("POST x failed: 503 unavailable", status_code=503)
        with patch.object(scheduler, "_send_due_draft", side_effect=err):
            scheduler.run_due_send_loop()
        with db.db_session() as conn:
            self.assertEqual(db.get_draft(conn, draft_id)["status"], "scheduled")

    def test_sender_without_persona_calendar_does_not_override_client_booking_link(self):
        message = drafter._build_user_message(
            "reply",
            {
                "name": "Alex",
                "email": "alex@example.com",
                "sender_name": "Kurt Johnson",
                "calendar_link": "",
            },
            "Lead: Yes please, send the code.",
            use_web_search=False,
        )
        self.assertIn("Follow the system prompt and knowledge base", message)
        self.assertNotIn("No booking link is available", message)
        self.assertNotIn("offer to send times instead", message)

    def test_onebody_positive_templates_contain_fixed_booking_handover(self):
        source = Path("clients/onebodyldn/knowledge/response-templates.md").read_text(
            encoding="utf-8"
        )
        direct_start = source.index('## Direct-to-worker — "yes" / wants the code')
        corporate_start = source.index('## Corporate / HR — "yes" for the team')
        insurance_start = source.index('## "Do you take my insurance?"')
        direct = source[direct_start:corporate_start]
        corporate = source[corporate_start:insurance_start]
        for template in (direct, corporate):
            self.assertIn("VIP8401", template)
            self.assertIn("https://onebodyldn.connect.tm3app.com/book/", template)
        self.assertIn("pick your clinic and time directly from the calendar", direct)
        self.assertIn("availability shows in real time", direct)
        for template in (direct, corporate):
            self.assertIn("£4.99", template)
            self.assertIn("share the attached brochure with your colleagues at {{company_name}}", template)
            self.assertIn("Each person gets one free session", template)
            self.assertNotIn("share the link and code with colleagues too", template)
            self.assertNotIn("will result in a charge", template)

    def test_thread_fetch_populates_cache(self):
        raw = [
            {
                "type": "REPLY",
                "time": "2026-09-04T12:00:00+00:00",
                "message_id": "reply-1",
                "email_body": "Hello",
                "from": "lead@example.com",
            }
        ]
        with patch.object(smartlead, "get_message_history", return_value=raw):
            thread = pipeline.fetch_normalized_thread(10, 20)
        self.assertEqual(thread[-1].message_id, "reply-1")
        with db.db_session() as conn:
            cached = db.get_lead_thread(conn, 20, 10)
        self.assertIsNotNone(cached)
        self.assertEqual(cached["latest_message_id"], "reply-1")

    def test_smartlead_filter_names_ooo_as_auto_reply(self):
        source = Path("app/static/app.js").read_text(encoding="utf-8")
        start = source.index("function smartleadCategoryLabel")
        end = source.index("function smartleadFilterLabel", start)
        script = source[start:end] + "\nconsole.log(smartleadCategoryLabel('Out Of Office'));"
        result = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, check=True
        )
        self.assertEqual(result.stdout.strip(), "Auto-reply / Out of office")

    def test_touch_logging_uses_open_lead_when_list_row_disappears(self):
        with patch.object(main, "_load_thread_raw", return_value=[]):
            detail = main._lead_detail_payload(12, 34)
        self.assertEqual((detail["lead"]["campaign_id"], detail["lead"]["lead_id"]), (12, 34))

        source = Path("app/static/app.js").read_text(encoding="utf-8")
        start = source.index("async function saveTouch()")
        end = source.index("// Every contact WebsiteGenerator", start)
        script = """
const assert = require('node:assert/strict');
const state = { leads: [], selected: -1, detail: {
  lead: { campaign_id: 12, lead_id: 34 }, touches: []
}, touchFormOpen: true };
const fields = {
  'touch-at': { value: '' }, 'touch-channel': { value: 'linkedin' },
  'touch-direction': { value: 'out' }, 'touch-note': { value: 'Sent a note' }
};
const $ = (id) => fields[id];
const calls = [];
const apiPost = async (url, body) => {
  calls.push([url, body]);
  return { touches: [{ id: 1, channel: body.channel }] };
};
const apiDelete = async (url) => {
  calls.push([url]);
  return { touches: [] };
};
const refreshThreadEl = () => {};
const alert = (message) => { throw new Error(message); };
const confirm = () => true;
""" + source[start:end] + """
(async () => {
  await saveTouch();
  assert.equal(calls[0][0], '/api/leads/12/34/touches');
  assert.equal(calls[0][1].channel, 'linkedin');
  assert.equal(state.detail.touches.length, 1);
  await deleteTouch(1);
  assert.equal(calls[1][0], '/api/leads/12/34/touches/1');
  assert.equal(state.detail.touches.length, 0);
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)

    def test_change_status_dropdown_keeps_interested_restore_action(self):
        source = Path("app/static/app.js").read_text(encoding="utf-8")
        self.assertIn("state.categoryList = data.categories;", source)
        self.assertIn('const restoring = name === "Interested";', source)
        self.assertIn('This restores them to your inbox.', source)
        self.assertNotIn(
            'data.categories.filter((c) => c !== "Interested")', source
        )

    def test_verified_category_push_refreshes_filter_mirror_only_after_success(self):
        with db.db_session() as conn:
            db.upsert_lead_state(conn, 20, 10, category="reply")
        with patch.object(settings, "dry_run", False), patch.object(
            smartlead, "fetch_categories", return_value={"Meeting-Booked": 6}
        ), patch.object(smartlead, "update_lead_category") as update:
            update.side_effect = RuntimeError("temporary failure")
            scheduler._push_category_to_smartlead(10, 20, "Meeting-Booked")
            with db.db_session() as conn:
                self.assertIsNone(db.get_lead_state(conn, 20, 10)["smartlead_category"])
            update.side_effect = None
            scheduler._push_category_to_smartlead(10, 20, "Meeting-Booked")
            with db.db_session() as conn:
                self.assertEqual(
                    db.get_lead_state(conn, 20, 10)["smartlead_category"],
                    "Meeting-Booked",
                )
            update.assert_called_with(10, 20, 6, pause_lead=False)

    def test_probabilistic_category_push_is_refused(self):
        with db.db_session() as conn:
            db.upsert_lead_state(conn, 20, 10, category="auto_reply")
        with patch.object(smartlead, "fetch_categories") as fetch, patch.object(
            smartlead, "update_lead_category"
        ) as update:
            changed = scheduler._push_category_to_smartlead(10, 20, "Out Of Office")
        self.assertFalse(changed)
        fetch.assert_not_called()
        update.assert_not_called()

    def test_automatic_category_never_overwrites_existing_smartlead_category(self):
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, 20, 10,
                smartlead_category="Do Not Contact",
                category_message_id="reply-1",
            )
        with patch.object(settings, "dry_run", False), patch.object(
            smartlead, "fetch_categories"
        ) as fetch, patch.object(smartlead, "update_lead_category") as update:
            changed = scheduler._push_category_to_smartlead(
                10, 20, "Not Interested"
            )
        self.assertFalse(changed)
        fetch.assert_not_called()
        update.assert_not_called()
        with db.db_session() as conn:
            self.assertEqual(
                db.get_lead_state(conn, 20, 10)["smartlead_category"],
                "Do Not Contact",
            )

    def test_reply_catch_keeps_a_smartlead_opted_out_lead_out_of_awaiting_reply(self):
        # A reply already judged once, which Smartlead then filed as Lead Opted
        # Out: the five-minute pass must not put it back under "reply".
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, 20, 10, interested=1, status="awaiting_reply",
                category="reply", smartlead_category="Lead Opted Out",
                category_message_id="<r1>",
            )
        history = [
            {"type": "SENT", "time": "2026-12-01T10:00:00Z", "message_id": "<s1>",
             "email_body": "Hi there"},
            {"type": "REPLY", "time": "2026-12-02T10:00:00Z", "message_id": "<r1>",
             "email_body": "No budget for now, good luck."},
        ]
        with patch.object(scheduler, "_reply_campaign_batch", return_value={10}), \
                patch.object(scheduler, "run_new_reply_poll"), \
                patch.object(smartlead, "get_message_history_bulk",
                             return_value={"20": {"history": history}}), \
                patch.object(reply_classifier, "classify") as classify, \
                patch.object(scheduler.pipeline, "create_draft") as create_draft:
            scheduler.run_reply_catch_scan()
        classify.assert_not_called()
        create_draft.assert_not_called()
        with db.db_session() as conn:
            state = db.get_lead_state(conn, 20, 10)
        self.assertEqual(state["category"], "opted_out")
        self.assertEqual(state["status"], "active")
        self.assertEqual(scheduler._closed_smartlead_slug("Interested"), None)
        self.assertEqual(scheduler._closed_smartlead_slug("Not Interested"), "not_interested")

    def test_explicit_opt_out_phrases_are_deterministic_do_not_contact(self):
        phrases = (
            "stop",
            "Please stop the emails.",
            "Don't send me any more emails",
            "Remove me from your list",
            "Take me off your mailing list",
            "Do not contact us again.",
            "Please remove my email from your database.",
            "Don't reach out again.",
        )
        with patch.object(reply_classifier.llm, "complete_for") as complete:
            for phrase in phrases:
                self.assertEqual(
                    reply_classifier.classify(phrase)[0],
                    reply_classifier.DO_NOT_CONTACT,
                    phrase,
                )
        complete.assert_not_called()

    def test_plain_not_interested_is_not_do_not_contact(self):
        with patch.object(
            reply_classifier.llm, "complete_for", return_value=("NOT_INTERESTED", {})
        ):
            self.assertEqual(
                reply_classifier.classify("Thanks, but we're not interested.")[0],
                reply_classifier.NOT_INTERESTED,
            )

    def test_model_cannot_turn_out_of_office_into_do_not_contact(self):
        message = (
            "I am away from the office until Tuesday 15th Sept and will not be "
            "picking up emails. I will reply when back at my office."
        )
        with patch.object(
            reply_classifier.llm, "complete_for", return_value=("DO_NOT_CONTACT", {})
        ):
            label, _ = reply_classifier.classify(message)
        self.assertEqual(label, reply_classifier.INTERESTED)

    def test_do_not_contact_overrides_category_lock_and_globally_suppresses(self):
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, 20, 10,
                email="person@acme.example",
                smartlead_category="Interested",
                category_message_id="reply-0",
            )
        with patch.object(settings, "dry_run", False), patch.object(
            smartlead, "fetch_categories", return_value={"Do Not Contact": 9}
        ), patch.object(smartlead, "update_lead_category") as update, patch.object(
            smartlead, "unsubscribe_lead_globally"
        ) as unsubscribe, patch.object(
            smartlead, "add_to_global_block_list"
        ) as block:
            scheduler.record_do_not_contact(
                20, 10, email="person@acme.example", message_id="reply-1"
            )
        update.assert_called_once_with(10, 20, 9, pause_lead=True)
        unsubscribe.assert_called_once_with(20)
        block.assert_called_once_with("person@acme.example")
        with db.db_session() as conn:
            state = db.get_lead_state(conn, 20, 10)
            self.assertEqual(state["status"], "blacklisted")
            self.assertEqual(state["category"], "do_not_contact")
            self.assertEqual(state["smartlead_category"], "Do Not Contact")
            self.assertEqual(state["category_message_id"], "reply-1")

    def test_reply_refresh_mirrors_smartlead_category_without_writing_it(self):
        with db.db_session() as conn:
            db.upsert_lead_state(conn, 20, 10, category="reply")
        with patch.object(
            smartlead,
            "list_recent_replies",
            return_value=[{
                "email_campaign_id": 10,
                "email_lead_id": 20,
                "lead_category_id": "6",
            }],
        ), patch.object(
            smartlead, "fetch_categories", return_value={"Out Of Office": 6}
        ), patch.object(smartlead, "update_lead_category") as update:
            category = scheduler.refresh_smartlead_category_for_reply(10, 20)
        self.assertEqual(category, "Out Of Office")
        update.assert_not_called()
        with db.db_session() as conn:
            self.assertEqual(
                db.get_lead_state(conn, 20, 10)["smartlead_category"],
                "Out Of Office",
            )

    def test_public_mailbox_domain_is_not_blocked_for_everyone(self):
        self.assertEqual(
            scheduler._block_entries_for_email("Person@Gmail.com"),
            ["person@gmail.com"],
        )

    def test_regular_followup_clock_respects_cadence_and_existing_draft(self):
        from app import detector
        now = datetime.now(timezone.utc)
        thread = [detector.NormalizedMessage(
            kind="sent", timestamp=now - timedelta(days=3, hours=12),
            message_id="sent-1", body="Our last message",
        )]
        with db.db_session() as conn:
            db.upsert_lead_state(conn, 20, 10, name="Fred", category="waiting", temperature="warm")
            row = dict(db.get_lead_state(conn, 20, 10))
        with patch.object(settings, "followup_wait_days", (3, 4, 6, 8)), patch.object(
            scheduler.signatures, "is_sendable", return_value=True
        ), patch.object(db, "has_open_draft", return_value=True):
            later = dict(row, followup_count=1)
            self.assertFalse(scheduler._queue_due_followup(later, 10, thread))
            with db.db_session() as conn:
                self.assertEqual(db.get_lead_state(conn, 20, 10)["category"], "waiting")
                db.upsert_lead_state(conn, 20, 10, category="reply")
                stale_reply = dict(db.get_lead_state(conn, 20, 10), followup_count=1)
            self.assertFalse(scheduler._queue_due_followup(stale_reply, 10, thread))
            with db.db_session() as conn:
                self.assertEqual(db.get_lead_state(conn, 20, 10)["category"], "waiting")
            scheduler._queue_due_followup(row, 10, thread)
            with db.db_session() as conn:
                self.assertEqual(db.get_lead_state(conn, 20, 10)["category"], "followup")

    def test_followup_timing_persists_and_recalculates_both_directions(self):
        from app import followup_settings, detector
        timestamp = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
        message = dict(kind="sent", timestamp=timestamp, message_id="sent-1", body="Hello")
        with db.db_session() as conn:
            db.upsert_lead_state(conn, 20, 10, interested=1, category="waiting")
            db.put_lead_thread(conn, 20, 10, json.dumps([message]), "sent-1", timestamp)
        with patch.object(settings, "followup_wait_days", (3, 4, 6, 8)), patch.object(
            settings, "hot_followup_wait_hours", 24
        ), patch.object(scheduler.signatures, "is_sendable", return_value=True):
            followup_settings.save({"days": 3, "hot_hours": 0})
            settings.followup_wait_days = (99,)
            followup_settings.load()
            self.assertEqual(settings.followup_wait_days, (3,))
            self.assertEqual(settings.hot_followup_wait_hours, 0)
            followup_settings.refresh_due_statuses()
            with db.db_session() as conn:
                self.assertEqual(db.get_lead_state(conn, 20, 10)["category"], "followup")
            followup_settings.save({"days": 5, "hot_hours": 0})
            followup_settings.refresh_due_statuses()
            with db.db_session() as conn:
                self.assertEqual(db.get_lead_state(conn, 20, 10)["category"], "waiting")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 0)
            with self.assertRaises(ValueError):
                followup_settings.save({"days": 0, "hot_hours": 0})
            self.assertEqual(settings.followup_wait_days, (5,))

    def test_followup_settings_api_validates_and_saves(self):
        client = TestClient(main.app)
        with patch.object(main, "require_auth", return_value=None), patch.object(
            main, "require_admin", return_value=None
        ), patch.object(
            settings, "followup_wait_days", (3, 4, 6, 8)
        ), patch.object(settings, "hot_followup_wait_hours", 24):
            self.assertEqual(client.get("/api/followup-settings").json()["cadence"], [3, 4, 6, 8])
            bad = client.post("/api/followup-settings", json={"days": 2.5, "hot_hours": 0})
            self.assertEqual(bad.status_code, 400)
            saved = client.post("/api/followup-settings", json={"days": 4, "hot_hours": 0})
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(saved.json()["cadence"], [4])
            self.assertEqual(client.get("/api/followup-settings").json()["hot_hours"], 0)

    def test_current_cache_avoids_live_smartlead_fetch(self):
        timestamp = "2026-09-04T12:00:00+00:00"
        cached_thread = [
            {
                "kind": "reply",
                "timestamp": timestamp,
                "message_id": "reply-1",
                "body": "Hello",
                "from_email": "lead@example.com",
                "to_email": "sender@example.com",
                "stats_id": "stats-1",
                "cc": "",
            }
        ]
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, 20, 10, interested=1, last_message_at=timestamp,
                category="reply",
            )
            db.put_lead_thread(
                conn, 20, 10, json.dumps(cached_thread), "reply-1", timestamp
            )
        with patch.object(
            pipeline, "fetch_normalized_thread",
            side_effect=AssertionError("live fetch should not run"),
        ):
            result = main._load_thread_raw(10, 20)
        self.assertEqual(result[0]["message_id"], "reply-1")

    def test_webhook_claim_is_durable_and_failed_event_can_retry(self):
        with db.db_session() as conn:
            self.assertTrue(db.claim_webhook_event(conn, "event-1", 10, 20))
        with db.db_session() as conn:
            self.assertFalse(db.claim_webhook_event(conn, "event-1", 10, 20))
            db.finish_webhook_event(conn, "event-1", "failed", "temporary")
        with db.db_session() as conn:
            self.assertTrue(db.claim_webhook_event(conn, "event-1", 10, 20))

    def test_booking_name_fallback_requires_approved_code_and_marks_sheet(self):
        client = TestClient(main.app)
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, 20, 10, interested=1, name="Ben Broughton - Primis",
                email="lead@original.example", category="reply",
            )
        booking_text = """Booking Confirmed
Client Name: Mr Ben Broughton
Email: ben.personal@example.com
Discount Code: OBLACCESS55
"""
        with patch.object(settings, "booking_webhook_secret", ""), patch.object(
            settings, "booking_match_codes", ("OBLACCESS55", "OBLACCESS25")
        ), patch.object(settings, "dry_run", True), patch.object(
            webhook.interested_sheet, "mark_booked_match"
        ) as mark_sheet, patch.object(
            webhook.interested_sheet, "record_booking", return_value="recorded"
        ) as record_booking:
            missing_code = client.post(
                "/webhooks/booking-confirmed",
                json={"name": "Mr Ben Broughton", "email": "different@example.com"},
            )
            self.assertEqual(missing_code.status_code, 404)
            response = client.post(
                "/webhooks/booking-confirmed", json={"body": booking_text}
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["matched_by"], "name")
            mark_sheet.assert_called_once_with(
                email="lead@original.example", name="Ben Broughton - Primis", lead_id=20
            )
            self.assertEqual(
                record_booking.call_args.kwargs["attribution"],
                webhook.interested_sheet.ATTRIBUTION_CONTACTED,
            )
        with db.db_session() as conn:
            row = db.get_lead_state(conn, 20, 10)
            self.assertEqual((row["status"], row["category"]), ("booked", "booked"))

    def test_signed_calendly_booking_matches_email_then_trusted_full_name(self):
        client = TestClient(main.app)
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, 20, 10, interested=1, name="Mr Ben Broughton - Primis",
                email="lead@original.example", category="reply",
            )
        payload = {
            "event": "invitee.created",
            "payload": {
                "uri": "https://api.calendly.com/invitees/booking-1",
                "email": "ben.personal@example.com",
                "name": "Ben Broughton",
                "scheduled_event": {
                    "event_type": "https://api.calendly.com/event_types/30min",
                    "start_time": "2026-09-12T09:00:00Z",
                },
            },
        }
        raw = json.dumps(payload, separators=(",", ":")).encode()
        timestamp = int(time.time())
        signature = hmac.new(
            b"calendly-test-key",
            str(timestamp).encode() + b"." + raw,
            hashlib.sha256,
        ).hexdigest()
        with patch.object(
            settings, "calendly_webhook_signing_key", "calendly-test-key"
        ), patch.object(
            settings, "calendly_event_type_uri",
            "https://api.calendly.com/event_types/30min",
        ), patch.object(settings, "dry_run", True), patch.object(
            webhook.interested_sheet, "mark_booked_match"
        ) as mark_sheet, patch.object(
            webhook.interested_sheet, "record_booking", return_value="recorded"
        ) as record_booking:
            response = client.post(
                "/webhooks/calendly",
                content=raw,
                headers={
                    "content-type": "application/json",
                    "calendly-webhook-signature": f"t={timestamp},v1={signature}",
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["matched_by"], "name")
        mark_sheet.assert_called_once_with(
            email="lead@original.example", name="Mr Ben Broughton - Primis", lead_id=20
        )
        self.assertEqual(
            record_booking.call_args.kwargs["booking_id"],
            "https://api.calendly.com/invitees/booking-1",
        )
        with db.db_session() as conn:
            row = db.get_lead_state(conn, 20, 10)
            self.assertEqual((row["status"], row["category"]), ("booked", "booked"))

    def test_calendly_rejects_bad_signature_and_ignores_other_event_type(self):
        client = TestClient(main.app)
        payload = {
            "event": "invitee.created",
            "payload": {
                "email": "lead@example.com",
                "name": "Lead Person",
                "scheduled_event": {
                    "event_type": "https://api.calendly.com/event_types/other"
                },
            },
        }
        raw = json.dumps(payload, separators=(",", ":")).encode()
        timestamp = int(time.time())
        valid = hmac.new(
            b"calendly-test-key",
            str(timestamp).encode() + b"." + raw,
            hashlib.sha256,
        ).hexdigest()
        with patch.object(
            settings, "calendly_webhook_signing_key", "calendly-test-key"
        ), patch.object(
            settings, "calendly_event_type_uri",
            "https://api.calendly.com/event_types/30min",
        ):
            rejected = client.post(
                "/webhooks/calendly",
                content=raw,
                headers={"calendly-webhook-signature": f"t={timestamp},v1=bad"},
            )
            ignored = client.post(
                "/webhooks/calendly",
                content=raw,
                headers={"calendly-webhook-signature": f"t={timestamp},v1={valid}"},
            )
        self.assertEqual(rejected.status_code, 401)
        self.assertEqual(ignored.status_code, 200)
        self.assertEqual(ignored.json()["status"], "ignored")

    def _post_signed_calendly(self, client, payload):
        raw = json.dumps(payload, separators=(",", ":")).encode()
        timestamp = int(time.time())
        signature = hmac.new(
            b"calendly-test-key", str(timestamp).encode() + b"." + raw, hashlib.sha256
        ).hexdigest()
        return client.post(
            "/webhooks/calendly",
            content=raw,
            headers={
                "content-type": "application/json",
                "calendly-webhook-signature": f"t={timestamp},v1={signature}",
            },
        )

    def test_calendly_any_event_type_books_shared_mailbox_lead_by_domain(self):
        client = TestClient(main.app)
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, 21, 11, interested=1, name=None,
                email="office@diamondheatcool.com", category="followup",
            )
        payload = {
            "event": "invitee.created",
            "payload": {
                "email": "derien@diamondheatcool.com",
                "name": "Derien Gee",
                "scheduled_event": {
                    "event_type": "https://api.calendly.com/event_types/website-redesign",
                },
            },
        }
        with patch.object(
            settings, "calendly_webhook_signing_key", "calendly-test-key"
        ), patch.object(settings, "calendly_event_type_uri", ""), patch.object(
            settings, "dry_run", True
        ), patch.object(webhook.interested_sheet, "mark_booked_match"), patch.object(
            webhook.interested_sheet, "record_booking", return_value="recorded"
        ):
            response = self._post_signed_calendly(client, payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["matched_by"], "domain")
        with db.db_session() as conn:
            row = db.get_lead_state(conn, 21, 11)
            self.assertEqual((row["status"], row["category"]), ("booked", "booked"))

    def test_calendly_domain_fallback_skips_freemail(self):
        client = TestClient(main.app)
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, 22, 12, interested=1, name=None,
                email="someone@gmail.com", category="followup",
            )
        payload = {
            "event": "invitee.created",
            "payload": {
                "email": "stranger@gmail.com",
                "name": "Stranger Person",
                "scheduled_event": {"event_type": "https://api.calendly.com/event_types/x"},
            },
        }
        with patch.object(
            settings, "calendly_webhook_signing_key", "calendly-test-key"
        ), patch.object(settings, "calendly_event_type_uri", ""):
            response = self._post_signed_calendly(client, payload)
        self.assertEqual(response.status_code, 404)

    def test_booking_matches_chris_to_christian_only_with_approved_code(self):
        client = TestClient(main.app)
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, 20, 10, interested=1, name="Chris Roberts",
                email="christian.roberts@sucfin.com", category="reply",
            )
        with patch.object(settings, "booking_webhook_secret", ""), patch.object(
            settings, "booking_match_codes", ("VIP8401", "OBLACCESS55", "OBLACCESS25")
        ), patch.object(settings, "dry_run", True), patch.object(
            webhook.interested_sheet, "mark_booked_match"
        ) as mark_sheet, patch.object(
            webhook.interested_sheet, "record_booking", return_value="recorded"
        ):
            response = client.post(
                "/webhooks/booking-confirmed",
                json={
                    "email": "different.personal@gmail.com",
                    "client_name": "Mr Christian Roberts",
                    "discount_code": "vip8401",
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["matched_by"], "name")
        mark_sheet.assert_called_once_with(
            email="christian.roberts@sucfin.com", name="Chris Roberts", lead_id=20
        )

    def test_booking_with_shared_code_is_recorded_without_a_smartlead_lead(self):
        client = TestClient(main.app)
        with patch.object(settings, "booking_webhook_secret", ""), patch.object(
            settings, "booking_match_codes", ("VIP8401", "OBLACCESS55", "OBLACCESS25")
        ), patch.object(
            webhook.interested_sheet, "record_booking", return_value="recorded"
        ) as record_booking:
            response = client.post(
                "/webhooks/booking-confirmed",
                json={
                    "booking_id": "outlook-message-123",
                    "email": "colleague@example.com",
                    "client_name": "New Colleague",
                    "discount_code": "VIP8401",
                    "location": "Blackfriars",
                    "date": "18 September 2026",
                    "time": "10:00",
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["attribution"], "shared_code")
        self.assertEqual(response.json()["matches"], [])
        kwargs = record_booking.call_args.kwargs
        self.assertEqual(kwargs["code"], "VIP8401")
        self.assertEqual(kwargs["booking_id"], "outlook-message-123")
        self.assertEqual(kwargs["location"], "Blackfriars")
        self.assertEqual(kwargs["appointment_date"], "18 September 2026")
        self.assertEqual(
            kwargs["attribution"], webhook.interested_sheet.ATTRIBUTION_SHARED
        )

    def test_unmatched_shared_booking_retries_when_sheet_is_unavailable(self):
        client = TestClient(main.app)
        with patch.object(settings, "booking_webhook_secret", ""), patch.object(
            settings, "booking_match_codes", ("OBLACCESS55",)
        ), patch.object(
            webhook.interested_sheet, "record_booking", return_value="failed"
        ):
            response = client.post(
                "/webhooks/booking-confirmed",
                json={
                    "email": "colleague@example.com",
                    "client_name": "New Colleague",
                    "discount_code": "OBLACCESS55",
                },
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "not_recorded")

    def test_booking_sheet_creates_summary_and_deduplicates_provider_id(self):
        with patch.object(settings, "interested_sheet_id", "sheet-1"), patch.object(
            interested_sheet.sheets, "list_tabs", return_value=[]
        ), patch.object(interested_sheet.sheets, "create_tab") as create_tab, patch.object(
            interested_sheet.sheets, "write_header"
        ), patch.object(interested_sheet.sheets, "write_range") as write_range, patch.object(
            interested_sheet.sheets, "read_range", return_value=[]
        ), patch.object(interested_sheet.sheets, "append_row") as append_row:
            status = interested_sheet.record_booking(
                booking_id="provider-123",
                email="colleague@example.com",
                name="New Colleague",
                code="OBLACCESS55",
                location="Blackfriars",
                appointment_date="18 September 2026",
                appointment_time="10:00",
                recorded_at="2026-09-09T12:00:00+00:00",
                attribution=interested_sheet.ATTRIBUTION_SHARED,
            )
        self.assertEqual(status, "recorded")
        self.assertEqual(
            [call.args[1] for call in create_tab.call_args_list],
            [interested_sheet.BOOKINGS_TAB, interested_sheet.BOOKING_SUMMARY_TAB],
        )
        self.assertEqual(write_range.call_count, 7)
        row = append_row.call_args.args[2]
        self.assertEqual(row[0], "provider-123")
        self.assertEqual(row[8], interested_sheet.ATTRIBUTION_SHARED)

    def _booking_row(self, key, email, lead_id):
        return [key, "2026-09-01", "", "", "Name", email, "", "", "Contacted lead", "", "1", lead_id]

    def test_confirmation_replaces_unconfirmed_booking_for_same_lead(self):
        tabs = [interested_sheet.BOOKINGS_TAB, interested_sheet.BOOKING_SUMMARY_TAB]
        existing = [self._booking_row("unconfirmed:1:42", "a@x.com", "42")]
        with patch.object(settings, "interested_sheet_id", "sheet-1"), patch.object(
            interested_sheet.sheets, "list_tabs", return_value=tabs
        ), patch.object(
            interested_sheet.sheets, "read_range", side_effect=lambda _s, _t, cells: [["priority_location"]] if cells == "M1" else existing
        ), patch.object(interested_sheet.sheets, "write_range") as write_range, patch.object(
            interested_sheet.sheets, "append_row"
        ) as append_row:
            status = interested_sheet.record_booking(
                booking_id="provider-1", email="a@x.com", code="OBLACCESS55",
                recorded_at="now", attribution=interested_sheet.ATTRIBUTION_CONTACTED,
                campaign_id=1, lead_id=42,
            )
            again = interested_sheet.record_lead_booking(
                campaign_id=1, lead_id=42, email="a@x.com", name="", booked_at="now",
                source="lead_reply",
            )
        self.assertEqual(status, "recorded")
        append_row.assert_not_called()
        confirmation = next(c for c in write_range.call_args_list if c.args[2] == "A2")
        self.assertEqual(confirmation.args[3][0], "provider-1")
        # A later unconfirmed record for a lead that already has a row is a no-op.
        self.assertEqual(again, "duplicate")

    def test_reconcile_adds_every_booked_lead_missing_from_bookings(self):
        tabs = ["Interested", interested_sheet.BOOKINGS_TAB, interested_sheet.BOOKING_SUMMARY_TAB]
        bookings = [self._booking_row("provider-1", "other@x.com", "10")]
        interested = [
            ["Hand Typed", "", "hand@x.com", "", "", "", "TRUE"],
            ["Not Booked", "", "no@x.com", "1", "30", "", ""],
        ]

        def read_range(_sheet, tab, _cells):
            if _cells == "M1":
                return [["priority_location"]]
            return interested if tab == "Interested" else bookings

        booked_leads = [
            {"campaign_id": 1, "lead_id": 10, "email": "zara@x.com", "name": "Zara", "booked_at": "t"},
            {"campaign_id": 1, "lead_id": 20, "email": "ben@x.com", "name": "Ben", "booked_at": "t"},
        ]
        with patch.object(settings, "interested_sheet_id", "sheet-1"), patch.object(
            interested_sheet.sheets, "list_tabs", return_value=tabs
        ), patch.object(interested_sheet.sheets, "read_range", side_effect=read_range), patch.object(
            interested_sheet.sheets, "append_row"
        ) as append_row:
            added = interested_sheet.reconcile_bookings(booked_leads)
        self.assertEqual(added, 2)
        appended = [c.args[2] for c in append_row.call_args_list]
        self.assertEqual([row[5] for row in appended], ["ben@x.com", "hand@x.com"])
        self.assertEqual(appended[0][0], "unconfirmed:1:20")
        self.assertEqual([row[9] for row in appended], ["lead_status", "interested_sheet"])

    def test_onebody_booking_workflow_forwards_name_and_code(self):
        workflow = json.loads(
            Path("clients/onebodyldn/n8n-booking-workflow.json").read_text(encoding="utf-8")
        )
        nodes = {node["name"]: node for node in workflow["nodes"]}
        extractor = nodes["Extract booked email"]["parameters"]["jsCode"]
        request_body = nodes["Mark booked"]["parameters"]["jsonBody"]
        self.assertEqual(extractor, Path("clients/onebodyldn/booking-extractor.js").read_text(encoding="utf-8"))
        self.assertEqual(nodes["New booking email"]["parameters"]["output"], "raw")
        self.assertEqual(nodes["New booking email"]["parameters"]["filters"]["readStatus"], "both")
        self.assertTrue(nodes["Mark booked"]["retryOnFail"])
        self.assertIn("client_name: $json.client_name", request_body)
        self.assertIn("discount_code: $json.discount_code", request_body)
        self.assertIn("location: $json.location", request_body)
        self.assertIn("date: $json.date", request_body)
        self.assertIn("time: $json.time", request_body)

    def test_onebody_booking_extractor_handles_full_html_multiple_items_and_empty_code(self):
        source = Path("clients/onebodyldn/booking-extractor.js").read_text(encoding="utf-8")
        messages = [
            {"id": "vip-1", "body": {"content": "<p>" + "Details " * 100 + "</p><table>"
                "<tr><td>Client Name:</td><td>Ms Alex Smith</td></tr>"
                "<tr><td>Email:</td><td>alex@example.com</td></tr>"
                "<tr><td>Discount Code:</td><td>vip8401</td></tr>"
                "<tr><td>Location:</td><td>Wimbledon</td></tr></table>"}},
            {"id": "vip-2", "body": {"content": "Client Name: Sam Jones\nEmail: sam@example.com\nDiscount Code: VIP8401\nAppointment Date: 24 October\nAppointment Time: 10:00"}},
            {"id": "empty-code", "body": {"content": "Client Name: Other Person\nEmail: other@example.com\nDiscount Code:\nDiscount Code Value: 0\nLocation: Aldgate East"}},
            {"id": "legacy", "body": {"content": "Client Name: Legacy Person\nEmail: old@example.com\nDiscount Code: OBLACCESS55"}},
            {"id": "unrelated", "body": {"content": "Client Name: Other Person\nDiscount Code: ANOTHER"}},
            {"id": "mail-office", "body": {"content": "Client Name: Pat Office\nEmail: pat@example.com\nDiscount Code: waterloowork\nLocation: One Body LDN - Waterloo"}},
            {"id": "mail-home", "body": {"content": "Client Name: Kim Home\nEmail: kim@example.com\nDiscount Code: WATERLOOHOME"}},
        ]
        runner = "const run = new Function('$input', " + json.dumps(source) + "); console.log(JSON.stringify(run({all: () => " + json.dumps([{"json": m} for m in messages]) + "})));"
        result = subprocess.run(["node", "-e", runner], capture_output=True, text=True, check=True)
        parsed = json.loads(result.stdout)
        self.assertEqual([r["json"]["booking_id"] for r in parsed], ["vip-1", "vip-2", "legacy", "mail-office", "mail-home"])
        self.assertEqual(parsed[3]["json"]["discount_code"], "WATERLOOWORK")
        self.assertEqual(parsed[0]["json"]["discount_code"], "VIP8401")
        self.assertEqual(parsed[0]["json"]["email"], "alex@example.com")
        self.assertEqual(parsed[1]["json"]["date"], "24 October")
        self.assertEqual(parsed[1]["pairedItem"], {"item": 1})

    def test_explicit_all_booked_reply_is_deterministic(self):
        label, _ = reply_classifier.classify("Many thanks — all booked!")
        self.assertEqual(label, reply_classifier.BOOKED)
        with patch.object(reply_classifier.llm, "complete_for", return_value=("INTERESTED", {})):
            label, _ = reply_classifier.classify("Sorry, we're all booked up this week")
        self.assertEqual(label, reply_classifier.INTERESTED)

    def test_scan_cannot_unbook_lead_when_smartlead_drifts(self):
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, 20, 10, interested=1, name="Ben", email="ben@example.com"
            )
            db.mark_lead_booked(conn, 20, 10)
        lead = {
            "id": 20, "campaign_id": 10, "email": "ben@example.com",
            "company_name": "Acme", "website": "", "first_name": "Ben",
        }
        with patch.object(scheduler, "_push_category_to_smartlead") as push, patch.object(
            pipeline, "fetch_normalized_thread",
            side_effect=AssertionError("booked lead must not fetch or reopen its thread"),
        ):
            scheduler._process_lead(
                lead, "Campaign", is_booked=False, smartlead_category="Interested"
            )
            push.assert_called_once_with(
                10,
                20,
                settings.meeting_booked_category_name,
                pause=True,
                override_lock=True,
            )
        with db.db_session() as conn:
            row = db.get_lead_state(conn, 20, 10)
            self.assertEqual((row["status"], row["category"]), ("booked", "booked"))
            scheduler._mark_lead_waiting_on_them(conn, 20, 10)
        with db.db_session() as conn:
            row = db.get_lead_state(conn, 20, 10)
            self.assertEqual((row["status"], row["category"]), ("booked", "booked"))

    def test_only_manual_category_change_releases_booking(self):
        with db.db_session() as conn:
            db.upsert_lead_state(conn, 20, 10, interested=1, email="ben@example.com")
            db.mark_lead_booked(conn, 20, 10)
        with patch.object(main, "require_auth", return_value=None), patch.object(
            settings, "dry_run", True
        ), patch.object(pipeline, "fetch_normalized_thread", return_value=[]):
            response = TestClient(main.app).post(
                "/api/leads/10/20/category", json={"category_name": "Interested"}
            )
        self.assertEqual(response.status_code, 200)
        with db.db_session() as conn:
            row = db.get_lead_state(conn, 20, 10)
            self.assertEqual((row["status"], row["category"]), ("active", "waiting"))

    def test_webhook_records_reply_before_background_work(self):
        old_secret = settings.smartlead_webhook_secret
        settings.smartlead_webhook_secret = "test-secret"
        payload = {
            "campaign_id": 10,
            "sl_email_lead_id": 20,
            "to_email": "lead@example.com",
            "to_name": "Alex",
            "time_replied": "2026-09-04T12:00:00Z",
            "reply_message": {"text": "Yes, please send the code."},
        }
        try:
            with patch.object(webhook.threading, "Thread", _NoStartThread):
                with TestClient(main.app) as client:
                    response = client.post(
                        "/webhooks/smartlead",
                        json=payload,
                        headers={"X-Webhook-Secret": "test-secret"},
                    )
                    self.assertEqual(response.status_code, 202)
            with db.db_session() as conn:
                lead = db.get_lead_state(conn, 20, 10)
            self.assertEqual(lead["category"], "reply")
            self.assertIn("send the code", lead["last_message_preview"])
        finally:
            settings.smartlead_webhook_secret = old_secret

    def test_retry_after_header_wins(self):
        response = httpx.Response(429, headers={"Retry-After": "7"})
        self.assertEqual(smartlead._retry_delay(response, 1), 7.0)

    def test_retry_after_http_date_is_supported(self):
        retry_at = datetime.now(timezone.utc) + timedelta(seconds=10)
        response = httpx.Response(
            429, headers={"Retry-After": retry_at.strftime("%a, %d %b %Y %H:%M:%S GMT")}
        )
        delay = smartlead._retry_delay(response, 1)
        self.assertGreater(delay, 8.0)
        self.assertLessEqual(delay, 10.0)

    def test_reply_campaigns_are_spread_across_sweep(self):
        scheduler._reply_campaign_last_checked.clear()
        ids = list(range(1, 22))
        batches = [
            scheduler._reply_campaign_batch(ids, 5, now_mono=1000 + minute * 60)
            for minute in range(5)
        ]
        self.assertTrue(all(len(batch) <= 5 for batch in batches))
        self.assertEqual(set().union(*batches), set(ids))

    def _draft(self):
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, 20, 10, interested=1, category="reply",
                last_message_at="2026-09-04T12:00:00+00:00",
            )
            return db.create_draft(
                conn,
                lead_id=20,
                campaign_id=10,
                kind="reply",
                body_html="Hello",
                status="pending",
            )

    def test_send_is_claimed_before_smartlead_and_failure_is_retryable(self):
        draft_id = self._draft()
        old_password = settings.app_password
        settings.app_password = "pw"

        def fail_after_claim(draft, **kwargs):
            self.assertEqual(draft["status"], "sending")
            raise RuntimeError("temporary upstream failure")

        try:
            with patch.object(main.scheduler, "_send_due_draft", side_effect=fail_after_claim):
                with TestClient(main.app, raise_server_exceptions=False) as client:
                    client.post("/login", data={"password": "pw"})
                    response = client.post(
                        f"/api/drafts/{draft_id}/send", json={"body_html": "Edited"}
                    )
            self.assertEqual(response.status_code, 500)
            with db.db_session() as conn:
                draft = db.get_draft(conn, draft_id)
            self.assertEqual(draft["status"], "pending")
            self.assertIn("temporary upstream", draft["send_error"])
        finally:
            settings.app_password = old_password

    def test_sending_draft_rejects_second_send(self):
        draft_id = self._draft()
        old_password = settings.app_password
        settings.app_password = "pw"
        with db.db_session() as conn:
            db.update_draft(conn, draft_id, status="sending")
        try:
            with TestClient(main.app) as client:
                client.post("/login", data={"password": "pw"})
                response = client.post(f"/api/drafts/{draft_id}/send", json={})
            self.assertEqual(response.status_code, 409)
        finally:
            settings.app_password = old_password

    def test_slow_send_does_not_block_the_event_loop(self):
        draft_id = self._draft()
        entered = threading.Event()

        def slow_send(_draft, **kwargs):
            entered.set()
            time.sleep(0.3)
            return "sent"

        async def exercise():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                with (
                    patch.object(main, "require_auth", return_value=None),
                    patch.object(main.scheduler, "_send_due_draft", side_effect=slow_send),
                ):
                    send_task = asyncio.create_task(
                        client.post(f"/api/drafts/{draft_id}/send", json={})
                    )
                    self.assertTrue(await asyncio.to_thread(entered.wait, 0.2))
                    started = time.perf_counter()
                    inbox_response = await client.get("/api/inbox")
                    inbox_elapsed = time.perf_counter() - started
                    send_response = await send_task
            return inbox_response, inbox_elapsed, send_response

        inbox_response, inbox_elapsed, send_response = asyncio.run(exercise())
        self.assertEqual(inbox_response.status_code, 200)
        self.assertLess(inbox_elapsed, 0.2)
        self.assertEqual(send_response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
