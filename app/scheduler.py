import json
import logging
import math
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app import (
    auto_draft,
    batch_gen, booking_guard, db, deliverability_health, detector, interested_sheet, lead_language, lead_temperature, pipeline,
    placement, reply_classifier, sequences, signatures, smartlead,
)
from app.config import settings
from app.email_clean import to_plain_text
from app.thread_utils import guess_timezone

log = logging.getLogger("scheduler")

_CATEGORY = {
    detector.Action.REPLY: "reply",
    detector.Action.FOLLOWUP: "followup",
    detector.Action.NONE: "waiting",
}


def norm_category_name(s: str) -> str:
    """Case/punctuation-insensitive form of a category name — the account's
    real category is "Meeting-Booked" but config/humans write "Meeting
    booked"; both should compare equal."""
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _category_id_fuzzy(categories: dict[str, int], name: str) -> int | None:
    """Resolve a Smartlead category id by name, ignoring case and punctuation."""
    want = norm_category_name(name)
    for cat_name, cat_id in categories.items():
        if norm_category_name(cat_name) == want:
            return cat_id
    return None


def _lead_language(lead: dict, thread) -> str | None:
    """The lead's language, by the one ranking in app/lead_language.py:
    Smartlead's own per-lead field, then the thread (their replies before our
    sends), then whatever is already stored.

    The scan is the writer of `leads_state.language`, so it deliberately does
    not read the stored value back in — `lead_row` is left out and a scan that
    can't tell writes nothing rather than a guess (see `_summary_for`).
    `DETECT_LANGUAGE=false` turns the thread half off for clients that mail in
    one language only."""
    code, _source = lead_language.resolve(
        thread=thread, lead=lead, use_detection=settings.detect_language
    )
    return code


def _summary_for(lead: dict, thread, category: str, last_msg) -> dict:
    """The inbox summary the scan writes onto leads_state.

    `language` is included ONLY when it was actually determined, because
    upsert_lead_state writes every field it is handed — a None would overwrite
    a known language with NULL. Detection needs 20+ characters of the lead's
    own writing and the scan re-runs it on every pass, so a thread whose
    replies are all short ("Ok, thanks") used to wipe a correct value, and the
    next quick template then went out in English instead of the lead's
    language, with nothing anywhere saying why."""
    summary = dict(
        category=category,
        last_message_preview=to_plain_text(last_msg.body)[:200] if last_msg else None,
        last_message_at=last_msg.timestamp.isoformat() if last_msg else None,
        last_message_kind=last_msg.kind if last_msg else None,
    )
    lang = _lead_language(lead, thread)
    if lang:
        summary["language"] = lang
    return summary


def draft_attachments(draft) -> list[dict]:
    from app import client_assets, library

    attachments = _stored_draft_attachments(draft)
    if client_assets.CLIENT_DIR == client_assets.REPO_ROOT / "clients" / "onebodyldn":
        slug = "one-body-ldn-partnership-brochure.pdf"
        entry = next((e for e in library.listing() if e["slug"] == slug), None)
        if entry is None:
            raise RuntimeError("Required OneBody partnership brochure is missing")
        if not any(a.get("slug") == slug or a.get("file_name") == entry["file_name"] for a in attachments):
            attachments.append({"slug": slug, "file_name": entry["file_name"],
                                "file_url": entry["url"], "file_type": entry["file_type"],
                                "file_size": entry["file_size"]})
    return attachments


def _stored_draft_attachments(draft) -> list[dict]:
    """The files this draft ships with, decoded from drafts.attachments.

    Fail-soft on purpose: an unreadable column returns "no attachments" rather
    than raising, because the alternative is a send that aborts over a garbled
    JSON blob when the message itself is perfectly fine. The dashboard shows
    what's attached before the click, so a silently missing file is visible
    there rather than being a surprise on the far end.
    """
    raw = None
    try:
        raw = draft["attachments"]
    except (KeyError, IndexError):
        return []  # pre-migration row
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        log.warning("draft %s has unreadable attachments column", draft["id"])
        return []
    if not isinstance(data, list):
        return []
    return [a for a in data if isinstance(a, dict) and a.get("file_url") and a.get("file_name")]


def compose_send_body(draft: dict, fallback_signature_html: str | None = None) -> str:
    """The actual email body to send: the message body (body_html) plus the
    persona's signature (signature_html), appended once here.

    signature_html is captured once, at draft-creation time, and never
    recomputed — so a draft whose creation couldn't resolve the persona (an
    empty sender address, or Smartlead's email-account list not answering that
    second) keeps an empty column for good and would ship unsigned. That's what
    `fallback_signature_html` is for: the caller re-derives it from the thread
    it has just fetched. This guard existed before, was dropped when the
    signature moved out of body_html, and is restored here.

    body_html now holds the message body ONLY — the signature is never baked
    into it and is never part of the translate/localize round trip (that used
    to translate the signature and append a second, mangled copy). Appending
    here is the single, deterministic place the signature is added, so what
    ships is exactly "edited body + untouched signature".

    The append is guarded by a substring check purely to protect any legacy
    draft created before this change (whose body_html may still have the
    signature baked in): new drafts never contain it, so the check is reliably
    True and appends once."""
    body = draft["body_html"] or ""
    sig = draft["signature_html"] or fallback_signature_html or ""
    if sig and sig not in body:
        body = f"{body}<br><br>{sig}" if body else sig
    log.info(
        "[SIG-DEBUG] compose_send_body: draft_id=%s body_len=%d has_sig=%s contains_table_tag=%s",
        draft.get("id"), len(body), bool(sig), "<table" in body,
    )
    return body

_scan_lock = threading.Lock()


def is_scan_running() -> bool:
    return _scan_lock.locked()


def _run_scan_locked() -> None:
    if _scan_lock.locked():
        log.info("scan already running, skipping this trigger")
        return
    with _scan_lock:
        try:
            run_daily_scan()
        except Exception:
            log.exception("scan failed")


def trigger_scan_in_background() -> bool:
    """Starts a scan in a background thread. Returns False (no-op) if one is
    already running, so a second click can't stack scans on top of each other."""
    if _scan_lock.locked():
        return False
    threading.Thread(target=_run_scan_locked, daemon=True).start()
    return True


_reply_catch_lock = threading.Lock()
_reply_campaign_last_checked: dict[int, float] = {}


def _reply_campaign_batch(
    campaign_ids, sweep_minutes: int, now_mono: float | None = None
) -> set[int]:
    """Oldest slice due now, sized to finish one sweep in `sweep_minutes`."""
    ids = list(dict.fromkeys(campaign_ids))
    if not ids:
        return set()
    sweep_minutes = max(1, sweep_minutes)
    now_mono = time.monotonic() if now_mono is None else now_mono
    eligible = [
        campaign_id
        for campaign_id in sorted(
            ids, key=lambda cid: _reply_campaign_last_checked.get(cid, 0.0)
        )
        if campaign_id not in _reply_campaign_last_checked
        or now_mono - _reply_campaign_last_checked[campaign_id] >= sweep_minutes * 60
    ]
    take = max(1, math.ceil(len(ids) / sweep_minutes))
    selected = set(eligible[:take])
    for campaign_id in selected:
        _reply_campaign_last_checked[campaign_id] = now_mono
    return selected


# Smartlead categories that mean "don't put this in the inbox". Everything else
# — including a lead with NO category at all — is adopted by
# _adopt_unknown_repliers. Deliberately a small denylist rather than the
# allowlist the daily scan uses: see that function for why. This is about
# whether to create a row at all for a brand-new replier — it has nothing to
# do with app/reply_classifier.py, which is what sorts a reply already on file
# (see db.sort_replied_lead).
_SKIP_ADOPT_CATEGORIES = {
    "not interested",
    "do not contact",
    "wrong person",
    "out of office",
    "auto-reply",
    "auto reply",
    "sender originated bounce",
    "we opted out",
    "lead opted out",
    "lead done",
    "unsubscribed",
    "bounced",
}

# Smartlead category name (lowercased) -> the local `category` key the
# dashboard renders a chip for. The app is meant to be 1:1 with whatever
# Smartlead calls a lead — this is just giving the handful of standard names a
# stable, readable key instead of using the raw string as one. "Interested"
# and the configured Meeting-Booked name are deliberately absent: those are
# handled by the thread-based reply/followup/waiting flow and db.mark_lead_
# booked respectively, never by this generic mapping.
_KNOWN_CATEGORY_SLUGS = {
    "out of office": "auto_reply",
    "auto-reply": "auto_reply",
    "auto reply": "auto_reply",
    "not interested": "not_interested",
    "lead done": "not_interested",
    "do not contact": "do_not_contact",
    "wrong person": "wrong_person",
    "unsubscribed": "opted_out",
    "lead opted out": "opted_out",
    "we opted out": "opted_out",
    "sender originated bounce": "bounced",
    "bounced": "bounced",
}


# Smartlead categories that close a conversation. A lead filed under one of
# these must not sit in "Awaiting your reply". Do Not Contact and Auto-Reply
# have their own handling and are not listed.
_CLOSED_SMARTLEAD_CATEGORIES = {
    "not interested", "lead done", "wrong person", "unsubscribed",
    "lead opted out", "we opted out", "sender originated bounce", "bounced",
}


def _closed_smartlead_slug(sl_category_name: str | None) -> str | None:
    """The local category for a closing Smartlead category, else None."""
    if not sl_category_name:
        return None
    key = sl_category_name.strip().lower()
    if key not in _CLOSED_SMARTLEAD_CATEGORIES:
        return None
    return _local_category_slug(sl_category_name)


def _local_category_slug(sl_category_name: str) -> str:
    """A stable local key for a Smartlead category name. Known names get a
    short, readable slug (see _KNOWN_CATEGORY_SLUGS); anything else — a custom
    category Andrew adds in Smartlead — is derived from the name itself, so
    the app never has to guess and never silently drops it into the wrong
    bucket. app/static/app.js falls back to showing `smartlead_category`
    verbatim for any slug it doesn't have its own chip label for."""
    key = sl_category_name.strip().lower()
    slug = _KNOWN_CATEGORY_SLUGS.get(key)
    if slug:
        return slug
    return re.sub(r"[^a-z0-9]+", "_", key).strip("_") or "other"


def _sync_category_from_smartlead(
    lead_id: int, campaign_id: int, sl_category_name: str | None
) -> None:
    """Mirror Smartlead's own category onto a lead this pass otherwise has no
    reason to touch — the whole point being that the app is 1:1 with
    Smartlead for every status Smartlead itself tracks (Not Interested, Do
    Not Contact, Wrong Person, Unsubscribed, Bounced, a custom category,
    whatever). "Interested" and the configured Meeting-Booked category are
    explicitly skipped: those go through the thread-based reply/followup/
    waiting flow and db.mark_lead_booked, which already run for a lead in
    either of those.

    `status` stays 'active', never 'stopped' — so this is always reversible:
    if Smartlead's category later moves back to Interested, the normal
    is_interested path in run_daily_scan takes back over on the very next
    pass with no un-freeze logic required, exactly like an un-booked lead.
    Only ever corrects a lead already on file (never creates a row off this
    alone — same caution _adopt_unknown_repliers takes), and never touches a
    booked/stopped/blacklisted lead, whose category means something a bare
    Smartlead reading must not override."""
    with db.db_session() as conn:
        state = db.get_lead_state(conn, lead_id, campaign_id)
    if not state:
        return
    # A running subsequence whose trigger category the lead has left stops
    # here. Before every early return below, since "Interested" and the
    # booked category both return early and both mean the sequence is over.
    sequences.on_smartlead_category(lead_id, campaign_id, sl_category_name)
    if state["status"] == "booked":
        if not sl_category_name or norm_category_name(sl_category_name) != norm_category_name(
            settings.meeting_booked_category_name
        ):
            _push_category_to_smartlead(
                campaign_id, lead_id, settings.meeting_booked_category_name,
                pause=True, override_lock=True,
            )
        return
    if (
        state["status"] != "blacklisted"
        and sl_category_name
        and norm_category_name(sl_category_name)
        == norm_category_name(settings.do_not_contact_category_name)
    ):
        # Smartlead already made the correct compliance decision. Preserve it
        # and ensure the stronger account-wide suppression is in place too.
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, lead_id, campaign_id, smartlead_category=sl_category_name
            )
        record_do_not_contact(
            lead_id, campaign_id, email=(state["email"] or "")
        )
        return
    if not sl_category_name or state["status"] in ("stopped", "blacklisted"):
        return
    key = sl_category_name.strip().lower()
    if key == settings.interested_category_name.strip().lower():
        return
    if norm_category_name(sl_category_name) == norm_category_name(
        settings.meeting_booked_category_name
    ):
        booking_guard.enforce_booked_lead(lead_id, campaign_id, state["email"] or "")
        return
    slug = _local_category_slug(sl_category_name)
    with db.db_session() as conn:
        state = db.get_lead_state(conn, lead_id, campaign_id)
        if not state or state["status"] in ("booked", "stopped", "blacklisted"):
            return
        if state["category"] == slug and state["smartlead_category"] == sl_category_name:
            return
        db.upsert_lead_state(
            conn, lead_id, campaign_id,
            category=slug, smartlead_category=sl_category_name, status="active",
        )


def _show_not_interested_lead(lead: dict, campaign_name: str, category: str, *, thread=None) -> None:
    """Import negative leads for human review; never draft or recategorize them.

    Fetch history once for missing summaries. Preserve manual archive/snooze,
    bookings and contact suppression; only undo category-driven archives.
    """
    lid, cid = int(lead["id"]), int(lead["campaign_id"])
    with db.db_session() as conn:
        state = db.get_lead_state(conn, lid, cid)
    if state and state["status"] in ("booked", "stopped", "blacklisted"):
        return
    fields = dict(
        interested=1, category="not_interested", smartlead_category=category,
        status="active", email=lead.get("email"), campaign_name=campaign_name,
        timezone_guess=guess_timezone(campaign_name),
    )
    if not state or not state["name_locked"]:
        fields["name"] = lead.get("name") or lead.get("first_name") or (state["name"] if state else None)
    for key in ("website", "company"):
        value = lead.get("company_name" if key == "company" else key)
        if value:
            fields[key] = value
    if state and norm_category_name(state["archive_reason"] or "") == norm_category_name(category):
        fields.update(archived_at=None, archive_reason=None)
    if not state or not state["last_message_at"]:
        if thread is None:
            thread = pipeline.fetch_normalized_thread(cid, lid)
        if thread:
            last = thread[-1]
            fields.update(
                last_message_preview=to_plain_text(last.body)[:200],
                last_message_at=last.timestamp.astimezone(timezone.utc).isoformat(),
                last_message_kind=last.kind,
                category_message_id=last.message_id,
            )
    with db.db_session() as conn:
        # Recheck after network I/O so a concurrent booking/stop stays frozen.
        current = db.get_lead_state(conn, lid, cid)
        if current and current["status"] in ("booked", "stopped", "blacklisted"):
            return
        db.upsert_lead_state(conn, lid, cid, **fields)


def _push_category_to_smartlead(
    campaign_id: int,
    lead_id: int,
    category_name: str,
    pause: bool = False,
    *,
    override_lock: bool = False,
) -> bool:
    """Write a deterministic booking or explicit-opt-out verdict to Smartlead.

    Every probabilistic classifier target is rejected at this boundary. The
    dashboard's manual category endpoint does not use this helper and remains
    the only general-purpose path allowed to recategorize an existing lead.

    `pause` stops Smartlead's automated sequence for the lead too. Verified
    booking and opt-out callers pass True; tests may use False to verify the
    write/mirror behavior independently.

    Best-effort and fails soft — a failure here must not cost the local
    relabel, which has already happened by the time this runs. Respects
    DRY_RUN like every other Smartlead category write (api_set_category, the
    booking webhook). Returns True only when the remote write succeeded."""
    with db.db_session() as conn:
        state = db.get_lead_state(conn, lead_id, campaign_id)
    existing_category = (state["smartlead_category"] or "").strip() if state else ""
    existing_is_dnc = norm_category_name(existing_category) == norm_category_name(
        settings.do_not_contact_category_name
    )
    target_is_dnc = norm_category_name(category_name) == norm_category_name(
        settings.do_not_contact_category_name
    )
    target_is_booked = norm_category_name(category_name) == norm_category_name(
        settings.meeting_booked_category_name
    )
    if not (target_is_dnc or target_is_booked):
        log.warning(
            "refusing non-deterministic automatic Smartlead category change "
            "for lead %s/%s to %r",
            campaign_id,
            lead_id,
            category_name,
        )
        return False
    if existing_is_dnc and not target_is_dnc:
        log.info(
            "leaving lead %s/%s locked at Do Not Contact; ignored %r",
            campaign_id, lead_id, category_name,
        )
        return False
    if not override_lock and existing_category:
        log.info(
            "leaving lead %s/%s Smartlead category locked at %r; ignored automatic %r",
            campaign_id, lead_id, existing_category or "previous classification",
            category_name,
        )
        return False
    if settings.dry_run:
        log.info(
            "[DRY_RUN] would set lead %s/%s Smartlead category to %r (pause=%s)",
            campaign_id, lead_id, category_name, pause,
        )
        return False
    try:
        category_id = _category_id_fuzzy(smartlead.fetch_categories(), category_name)
        if category_id is None:
            log.warning(
                "could not resolve '%s' category id — leaving lead %s/%s as-is in Smartlead",
                category_name, campaign_id, lead_id,
            )
            return False
        smartlead.update_lead_category(campaign_id, lead_id, category_id, pause_lead=pause)
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, lead_id, campaign_id, smartlead_category=category_name
            )
        return True
    except Exception:
        log.exception(
            "failed to push '%s' category to Smartlead for lead %s/%s",
            category_name, campaign_id, lead_id,
        )
        return False


def refresh_smartlead_category_for_reply(campaign_id: int, lead_id: int) -> str | None:
    """Refresh Smartlead's canonical label when a reply arrives.

    The reply webhook itself carries no category. Smartlead's recent-replies
    endpoint does, once its classifier has produced one, so check that cheap
    account-wide feed and mirror the matching value locally. This function
    never writes a category back to Smartlead and never delays reply handling
    when Smartlead is still uncategorized or temporarily unavailable.
    """
    try:
        recent = smartlead.list_recent_replies(limit=20)
        match = next(
            (
                row for row in recent
                if int(row.get("email_campaign_id") or 0) == int(campaign_id)
                and int(row.get("email_lead_id") or 0) == int(lead_id)
            ),
            None,
        )
        category_id = match.get("lead_category_id") if match else None
        if not category_id:
            return None
        category_id = int(category_id)
        categories = {cid: name for name, cid in smartlead.fetch_categories().items()}
        category_name = categories.get(category_id)
        if not category_name:
            return None
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, lead_id, campaign_id, smartlead_category=category_name
            )
        return category_name
    except Exception:
        log.warning(
            "lead %s/%s: could not refresh Smartlead category for reply",
            campaign_id,
            lead_id,
            exc_info=True,
        )
        return None


def _block_entries_for_email(email: str) -> list[str]:
    """Return the one mailbox that explicitly opted out.

    An individual's opt-out is not an instruction to suppress every colleague
    at the same company. Domain blocking is intentionally never inferred from
    an inbound reply; it remains a separate manual Smartlead action.
    """
    email = (email or "").strip().lower()
    if "@" not in email:
        return []
    return [email]


def record_do_not_contact(
    lead_id: int,
    campaign_id: int,
    *,
    email: str = "",
    message_id: str | None = None,
) -> None:
    """Freeze locally, then enforce Smartlead's account-wide suppression.

    DNC is the only automatic category action allowed to tighten an existing
    category. It can never weaken or replace a DNC verdict.
    """
    with db.db_session() as conn:
        state = db.get_lead_state(conn, lead_id, campaign_id)
        resolved_email = email or ((state["email"] or "") if state else "")
        existing_category = ((state["smartlead_category"] or "") if state else "")
        db.mark_lead_do_not_contact(conn, lead_id, campaign_id, message_id)
        # The same person can have work in multiple campaigns. Freeze every
        # matching local record before relying on any Smartlead network call.
        related = conn.execute(
            "SELECT lead_id, campaign_id FROM leads_state WHERE lead_id=? OR (? != '' AND lower(trim(email))=lower(trim(?)))",
            (lead_id, resolved_email, resolved_email),
        ).fetchall()
        for row in related:
            db.mark_lead_do_not_contact(conn, row["lead_id"], row["campaign_id"])
        db.set_setting(conn, f"dnc_suppression_pending:{lead_id}", json.dumps({
            "lead_id": lead_id, "campaign_id": campaign_id, "email": resolved_email,
        }))

    already_dnc = norm_category_name(existing_category) == norm_category_name(
        settings.do_not_contact_category_name
    )
    if not already_dnc:
        _push_category_to_smartlead(
            campaign_id,
            lead_id,
            settings.do_not_contact_category_name,
            pause=True,
            override_lock=True,
        )

    _retry_dnc_suppression(lead_id, campaign_id, resolved_email)


def _retry_dnc_suppression(lead_id: int, campaign_id: int, email: str) -> None:
    if settings.dry_run:
        log.info("[DRY_RUN] would globally suppress lead %s/%s", campaign_id, lead_id)
        return
    succeeded = True
    try:
        smartlead.unsubscribe_lead_globally(lead_id)
    except Exception:
        succeeded = False
        log.exception("failed to globally unsubscribe lead %s/%s", campaign_id, lead_id)
    entries = _block_entries_for_email(email)
    if entries:
        try:
            smartlead.add_to_global_block_list(*entries)
        except Exception:
            succeeded = False
            log.exception("failed to add lead %s/%s to global block list", campaign_id, lead_id)
    else:
        succeeded = False
        log.warning("lead %s/%s has no usable email for global block list", campaign_id, lead_id)
    if succeeded:
        with db.db_session() as conn:
            conn.execute("DELETE FROM app_settings WHERE key = ?", (f"dnc_suppression_pending:{lead_id}",))


def retry_dnc_suppressions() -> None:
    if settings.dry_run:
        return
    with db.db_session() as conn:
        pending = conn.execute("SELECT value FROM app_settings WHERE key LIKE 'dnc_suppression_pending:%' LIMIT 50").fetchall()
    for row in pending:
        try:
            _retry_dnc_suppression(**json.loads(row["value"]))
        except Exception:
            log.exception("could not retry do-not-contact suppression")


def record_explicit_booking(
    lead_id: int,
    campaign_id: int,
    *,
    email: str = "",
    name: str = "",
    message_id: str | None = None,
    record_sheet: bool = True,
) -> None:
    """Freeze a lead who explicitly confirms their booking is complete.

    record_sheet=False is for the booking webhooks, which write the Bookings
    row themselves with the confirmation's real date, location and code."""
    with db.db_session() as conn:
        db.mark_lead_booked(conn, lead_id, campaign_id)
        if message_id:
            db.upsert_lead_state(
                conn, lead_id, campaign_id, category_message_id=message_id
            )
    # Commit the freeze before any network call. Pausing only the parent does
    # not stop Smartlead's independent child campaigns.
    booking_guard.enforce_booked_lead(lead_id, campaign_id, email)
    _push_category_to_smartlead(
        campaign_id, lead_id, settings.meeting_booked_category_name,
        pause=True, override_lock=True,
    )
    interested_sheet.mark_booked_match(email=email, name=name, lead_id=lead_id)
    if record_sheet:
        interested_sheet.record_lead_booking(
            campaign_id=campaign_id, lead_id=lead_id, email=email, name=name,
            booked_at=db.now_iso(), source="lead_reply",
        )
    log.info(
        "lead %s/%s marked booked from explicit reply confirmation",
        campaign_id, lead_id,
    )


_new_reply_lock = threading.Lock()


def run_new_reply_poll() -> None:
    """`_adopt_unknown_repliers` on its own, frequent schedule.

    Two Smartlead calls and no per-lead work, against the reply-catch pass's
    one bulk thread fetch per campaign — three orders of magnitude apart in
    cost, so there is no reason for the cheap one to wait on the expensive
    one's cadence. This is the job that decides how long a lead's first reply
    stays invisible, which is the number that actually matters here
    (NEW_REPLY_POLL_SECONDS). The reply-catch pass still calls it inline first,
    so a lead adopted here is drafted for on the same pass rather than the
    next one."""
    if _new_reply_lock.locked():
        return
    with _new_reply_lock:
        try:
            _adopt_unknown_repliers()
        except Exception:
            log.exception("new-reply poll failed")


def _adopt_unknown_repliers() -> None:
    """Pull in leads who have replied but that we don't track yet.

    This is the fix for the app's worst failure: **a lead's first reply was
    invisible.** Three things had to line up for that, and they all did.

    The daily scan (and "Rescan now") only records leads whose Smartlead
    category is `Interested`. But Smartlead assigns that category with its own
    AI, minutes to hours after the reply lands — so at the moment a lead first
    answers they typically have *no category at all*. The scan skips them. The
    reply-catch pass below can't help either: it reads leads_state, and there
    is no row yet. And the webhook only fires for replies n8n classified as
    relevant. Net effect, measured against production on 2026-08-11: of the 20
    most recent replies in the Smartlead inbox, 16 had no row in the database
    at all — 7 of those purely because Smartlead hadn't categorised them yet,
    one of them a reply from that same morning. Clicking "Rescan now" appeared
    to fix it only because by then Smartlead had usually caught up and stamped
    `Interested`, which is the real five minutes people were waiting on.

    So this asks the opposite question: not "which leads are Interested?" but
    **"who has written to us lately?"** — one call to Smartlead's unified inbox
    across every campaign (smartlead.list_recent_replies). A reply is a reply;
    waiting for someone else's classifier before showing it to a human is the
    bug. Only the explicitly negative categories are skipped for *adoption*
    (_SKIP_ADOPT_CATEGORIES), and *no category* is emphatically not one of
    them.

    For a lead already on file, this call is cheap enough to also mirror
    Smartlead's category onto it (_sync_category_from_smartlead) — the app is
    meant to be 1:1 with Smartlead for everything except the reply/followup/
    waiting sub-states and temperature, which have no Smartlead equivalent.
    Smartlead is the canonical source for these labels. The app's probabilistic
    classifier only controls local workflow, so this pull deliberately replaces
    a provisional local label when Smartlead has since supplied its own verdict.

    It writes the summary only, never a draft: the row plus the timestamp is
    enough to make the lead visible and to hand them to the loop below, which
    fetches the real thread anyway. Best-effort — this is a safety net, and a
    Smartlead hiccup here must not stop the pass that follows it."""
    try:
        recent = smartlead.list_recent_replies(limit=20)
        categories = {cid: name for name, cid in smartlead.fetch_categories().items()}
    except Exception:
        log.exception("reply-catch: could not list recent replies")
        return

    adopted = 0
    for row in recent:
        category = categories.get(row.get("lead_category_id")) or ""
        try:
            lead_id = int(row.get("email_lead_id") or 0)
            campaign_id = int(row.get("email_campaign_id") or 0)
        except (TypeError, ValueError):
            continue
        if not lead_id or not campaign_id:
            continue
        replied_at = row.get("last_reply_time")
        if not isinstance(replied_at, str) or not replied_at.strip():
            continue

        if settings.show_not_interested_leads and norm_category_name(category) == norm_category_name(settings.not_interested_category_name):
            try:
                _show_not_interested_lead(
                    dict(id=lead_id, campaign_id=campaign_id,
                         email=row.get("lead_email"),
                         name=" ".join(p for p in (row.get("lead_first_name"), row.get("lead_last_name")) if p)),
                    row.get("email_campaign_name") or "", category,
                )
            except Exception:
                log.exception("could not import Not Interested reply %s/%s", campaign_id, lead_id)
            continue

        with db.db_session() as conn:
            existing = db.get_lead_state(conn, lead_id, campaign_id)

        if existing:
            # A lead in a subsequence who has written since its last email:
            # record the reply, which stops the sequence (the hook inside
            # mark_lead_replied). The webhook normally got there first; this is
            # the one-minute backstop for when it didn't. Checked before the
            # write so an old reply isn't re-marked every minute, which would
            # undo the classifier's sorting of it.
            with db.db_session() as conn:
                if db.enrollment_reply_is_new(conn, lead_id, campaign_id, _to_utc_iso(replied_at)):
                    db.mark_lead_replied(
                        conn, lead_id, campaign_id,
                        preview=None, received_at=_to_utc_iso(replied_at),
                    )
            # Already tracked — mirror Smartlead's category the same way
            # run_daily_scan does for a lead it isn't otherwise processing
            # (_sync_category_from_smartlead opens its own session, so this
            # runs after the one above has closed rather than nesting one
            # inside it).
            if existing["status"] not in ("booked", "stopped", "blacklisted"):
                _sync_category_from_smartlead(lead_id, campaign_id, category or None)
            continue
        if category.strip().lower() in _SKIP_ADOPT_CATEGORIES:
            continue
        name = " ".join(
            part for part in (row.get("lead_first_name"), row.get("lead_last_name")) if part
        ).strip()
        with db.db_session() as conn:
            db.mark_lead_replied(
                conn, lead_id, campaign_id,
                preview=None,  # this endpoint carries no body; the thread fetch fills it in
                received_at=_to_utc_iso(replied_at),
                email=row.get("lead_email"),
                name=name or None,
                campaign_name=row.get("email_campaign_name"),
                timezone_guess=guess_timezone(row.get("email_campaign_name") or ""),
                smartlead_category=category or None,
            )
        adopted += 1

    if adopted:
        log.info("reply-catch: adopted %d lead(s) who replied but weren't tracked", adopted)


def _to_utc_iso(raw: str) -> str:
    """Smartlead timestamp -> UTC ISO string. last_message_at is compared as
    text (list_inbox's ordering, and db.mark_lead_replied's archive check), so
    a value carrying another offset would sort against the table wrongly."""
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc).isoformat()
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def run_reply_catch_scan() -> None:
    """Frequent, cheap safety-net for replies the webhook missed.

    The webhook (webhook.py) is the fast path, but it's fire-and-forget with no
    retry — a reply that lands while the app is restarting for a deploy is lost,
    and the lead only resurfaces on the next daily scan or a manual "Rescan
    now". This closes that gap without the daily scan's cost: it never walks the
    full campaign lead lists, it only re-checks the leads we already track as
    live conversations (interested, not stopped/booked) and pulls their threads
    in bulk — roughly one Smartlead call per campaign. A lead whose newest
    message is an unanswered reply, with no open draft, gets an auto-reply
    drafted, exactly as the webhook would have. Reading the thread from a bulk
    fetch minutes after the reply also sidesteps the propagation lag that can
    make the webhook's own instant re-fetch miss the reply.

    Two things this used to get wrong, both of which made a caught reply
    invisible rather than merely late:

    - It wrote no inbox summary at all — see db.mark_lead_replied. Spotting the
      reply and drafting for it are not the same as *showing* it, and only the
      daily scan wrote the columns the inbox list reads. That is why "Rescan
      now" looked like the only way to see new mail.
    - Being keyed off leads_state, it could not see a lead replying for the
      first time. _adopt_unknown_repliers covers that in one extra call.

    It also carries every eligible lead's follow-up clock (_queue_due_followup),
    for the plain reason that it already holds every live lead's thread and the
    daily scan is otherwise the only thing that ever decides a follow-up is due.
    """
    if _reply_catch_lock.locked():
        log.info("reply-catch scan already running, skipping this trigger")
        return
    with _reply_catch_lock:
        # The independent one-minute job already does this. Keep the inline
        # fallback only when that job is explicitly disabled.
        if settings.new_reply_poll_seconds <= 0:
            run_new_reply_poll()

        with db.db_session() as conn:
            rows = conn.execute(
                """SELECT lead_id, campaign_id, name, email, company, website,
                          campaign_name, status, followup_count, temperature,
                          category, category_message_id, smartlead_category
                   FROM leads_state
                   WHERE interested = 1 AND status IN ('active', 'awaiting_reply')"""
            ).fetchall()
        if not rows:
            return

        by_campaign: dict[int, list] = {}
        for row in rows:
            by_campaign.setdefault(row["campaign_id"], []).append(row)

        # A 21-campaign account used to fire all 21 bulk-history requests in a
        # single five-minute burst. Run this job every minute and take the
        # oldest one-fifth instead, so the same coverage has a flat request
        # profile. Small accounts are not checked more often than requested.
        selected = _reply_campaign_batch(
            by_campaign, settings.scan_interval_minutes
        )
        by_campaign = {
            campaign_id: leads
            for campaign_id, leads in by_campaign.items()
            if campaign_id in selected
        }

        drafted = 0
        followups_due = 0
        for campaign_id, leads in by_campaign.items():
            try:
                bulk = smartlead.get_message_history_bulk(
                    campaign_id, [row["lead_id"] for row in leads]
                )
            except Exception:
                log.exception(
                    "reply-catch: bulk history failed for campaign %s", campaign_id
                )
                continue

            for row in leads:
                entry = bulk.get(str(row["lead_id"])) or {}
                raw = entry.get("history") if isinstance(entry, dict) else entry
                thread = detector.normalize_thread(raw or [])
                if not thread:
                    continue
                pipeline.cache_normalized_thread(campaign_id, row["lead_id"], thread)
                if thread[-1].kind != "reply":
                    # Nobody is waiting on us. The one thing still worth
                    # checking is whether the lead's follow-up deadline has passed — see
                    # _queue_due_followup for why it can't wait for the nightly
                    # scan. Costs nothing: the thread is already in hand.
                    try:
                        if _queue_due_followup(row, campaign_id, thread):
                            followups_due += 1
                    except Exception:
                        log.exception(
                            "reply-catch: follow-up check failed for lead %s",
                            row["lead_id"],
                        )
                    continue
                last = thread[-1]
                try:
                    # Show the message first, unconditionally. This pass used to
                    # go straight from spotting a reply to generating a draft
                    # and never touch the inbox summary, so the lead kept the
                    # row, chip, preview and list position the last daily scan
                    # gave them: a reply could sit in the database for hours
                    # with nothing on screen saying it had arrived. Writing it
                    # before the has_draft checks matters just as much — a
                    # message the webhook already drafted for still has to be
                    # visible as a message.
                    with db.db_session() as conn:
                        db.mark_lead_replied(
                            conn, row["lead_id"], campaign_id,
                            preview=to_plain_text(last.body),
                            received_at=last.timestamp.astimezone(timezone.utc).isoformat(),
                        )

                    if row["category_message_id"] is not None and row["category_message_id"] == last.message_id:
                        # Already classified this exact message on an earlier
                        # pass — the verdict on file stands. mark_lead_replied
                        # just reset `category` back to 'reply' unconditionally
                        # (it has no idea this message was already judged), so
                        # an auto_reply/not_interested verdict has to be
                        # re-applied here — with no model call, since nothing
                        # new was learned. This is what stops a lead sitting in
                        # review from being reclassified every single tick:
                        # before this, the classifier re-ran on unchanged text
                        # for as long as a draft sat unreviewed, and could flip
                        # the label mid-review.
                        stored_label = row["category"] if row["category"] in (
                            "auto_reply", "not_interested", "wrong_person"
                        ) else None
                        if stored_label:
                            with db.db_session() as conn:
                                db.sort_replied_lead(
                                    conn, row["lead_id"], campaign_id, stored_label,
                                    message_id=last.message_id,
                                )
                            continue
                        # Smartlead has since filed this lead as closed (Lead
                        # Opted Out, Not Interested, ...). The daily scan
                        # mirrors that, and this pass used to undo it every
                        # five minutes through mark_lead_replied, so 61 leads
                        # who had said no sat in "Awaiting your reply". Only
                        # on a message already judged once: a brand-new reply
                        # gets read before a possibly stale category wins.
                        closed = _closed_smartlead_slug(row["smartlead_category"])
                        if closed:
                            with db.db_session() as conn:
                                db.upsert_lead_state(
                                    conn, row["lead_id"], campaign_id,
                                    category=closed, status="active",
                                )
                            continue
                        # else: previously judged interested. category is
                        # already 'reply' from mark_lead_replied above —
                        # nothing to restore, fall through to draft as usual.
                    else:
                        # A message we haven't judged yet — classify it once.
                        # Recording it first (above) and sorting it second is
                        # the order that matters: the message is on file
                        # either way, and only its placement depends on a
                        # model. Without this the inbox fills with clinic
                        # autoresponders — "Thank you for your email, we aim
                        # to respond within 24 hours" is, structurally, a
                        # reply.
                        label, reason = reply_classifier.classify(last.body)
                        log.info(
                            "reply-catch: lead %s sorted as %s (%s)",
                            row["lead_id"], label, reason,
                        )
                        if label == reply_classifier.BOOKED:
                            record_explicit_booking(
                                row["lead_id"], campaign_id,
                                email=row["email"] or "",
                                name=row["name"] or "",
                                message_id=last.message_id,
                            )
                            continue
                        if label == reply_classifier.DO_NOT_CONTACT:
                            record_do_not_contact(
                                row["lead_id"], campaign_id,
                                email=row["email"] or "",
                                message_id=last.message_id,
                            )
                            continue
                        with db.db_session() as conn:
                            if label == reply_classifier.INTERESTED:
                                db.mark_category_judged(
                                    conn, row["lead_id"], campaign_id, last.message_id
                                )
                            else:
                                db.sort_replied_lead(
                                    conn, row["lead_id"], campaign_id, label,
                                    message_id=last.message_id,
                                )
                        # This verdict controls only local workflow. Smartlead
                        # owns its canonical label; only deterministic booking
                        # and explicit opt-out rules write back automatically.
                        if label != reply_classifier.INTERESTED:
                            continue

                    if settings.show_not_interested_leads and norm_category_name(row["smartlead_category"] or "") == norm_category_name(settings.not_interested_category_name):
                        with db.db_session() as conn:
                            db.sort_replied_lead(
                                conn, row["lead_id"], campaign_id, "not_interested",
                                message_id=last.message_id,
                            )
                        continue

                    interested_sheet.sync_interested(
                        campaign_id, row["lead_id"], row["email"] or "", row["name"] or "",
                        row["company"] or "", db.now_iso(),
                    )

                    from app import onebody_review
                    if onebody_review.held(campaign_id, row["lead_id"], last.message_id):
                        continue

                    # How hot is this? Rated here rather than only in the
                    # webhook, so the rating never depends on a webhook that
                    # fires once and isn't retried — and before the has-draft
                    # checks below, since a lead who asked for a call has to
                    # reach the top of the inbox whether or not this pass is
                    # the one that drafts for them. Costs one cheap call per
                    # new message and nothing at all thereafter
                    # (lead_temperature.read caches on the message id).
                    #
                    # Reached only for an interested reply (auto_reply/
                    # not_interested already `continue`d above): only a human
                    # who wrote to us can be hot, so this never pays for a
                    # second classification that could only ever say cold —
                    # and cold never demotes anyone (see lead_temperature.read).
                    lead_temperature.record(row["lead_id"], campaign_id, thread)

                    with db.db_session() as conn:
                        # Already have a draft for this reply (webhook or an
                        # earlier tick) — don't make a second one.
                        if db.has_open_draft(conn, row["lead_id"], campaign_id):
                            continue
                        if db.has_drafted_reply_to(
                            conn, row["lead_id"], campaign_id, last.message_id
                        ):
                            continue
                        lead = {
                            "id": row["lead_id"],
                            "campaign_id": campaign_id,
                            "first_name": row["name"],
                            "company_name": row["company"],
                            "email": row["email"],
                            "website": row["website"],
                        }
                    if not auto_draft.claim(campaign_id, row["lead_id"], last.message_id):
                        continue
                    log.info(
                        "reply-catch: drafting missed reply for lead %s", row["lead_id"]
                    )
                    with db.db_session() as conn:
                        draft_id = pipeline.create_draft(conn, lead, "", "reply", thread)
                        db.upsert_lead_state(
                            conn, row["lead_id"], campaign_id, status="awaiting_reply"
                        )
                        drafted += 1
                    from app import auto_replies
                    auto_replies.schedule_reviewed(draft_id, thread)
                except Exception:
                    log.exception(
                        "reply-catch: drafting failed for lead %s", row["lead_id"]
                    )

        if drafted:
            log.info("reply-catch scan drafted %d missed reply(ies)", drafted)
        if followups_due:
            log.info("reply-catch scan queued %d lead follow-up(s)", followups_due)


def _queue_due_followup(row, campaign_id: int, thread) -> bool:
    """Check every eligible lead's cadence using the thread already fetched.

    Hot leads retain their shorter wait; warm/cold leads retain the configured
    day cadence. No model call or extra network request is needed. Update the
    due chip even if a reviewable draft already exists.
    """
    if row["category"] not in ("waiting", "followup", "reply"):
        return False
    with db.db_session() as conn:
        # A lead in a subsequence is followed up by the sequence, not the AI cadence.
        if sequences.open_enrollment_for_lead(conn, row["lead_id"], campaign_id) is not None:
            return False

    decision = detector.decide(
        thread, row["followup_count"], row["status"],
        hot=(row["temperature"] or lead_temperature.COLD) == lead_temperature.HOT,
    )
    if decision.action is not detector.Action.FOLLOWUP:
        if decision.action is detector.Action.NONE and row["category"] != "waiting":
            with db.db_session() as conn:
                db.upsert_lead_state(conn, row["lead_id"], campaign_id, category="waiting")
                conn.execute(
                    "DELETE FROM candidates WHERE lead_id = ? AND campaign_id = ? "
                    "AND kind = 'followup' AND status = 'open'",
                    (row["lead_id"], campaign_id),
                )
        return False

    # Same guard the daily scan applies: no live mailbox to reply from means
    # the thread is dead, so don't queue an email that couldn't be sent.
    if not signatures.is_sendable(detector.last_sender_email(thread)):
        return False

    last = thread[-1]
    with db.db_session() as conn:
        db.upsert_lead_state(conn, row["lead_id"], campaign_id, category="followup")
        if db.has_open_draft(conn, row["lead_id"], campaign_id):
            return False
        # upsert_candidate only *creates* when there is no row at all — an open
        # one is refreshed, and a dismissed or in-flight one is left alone. So
        # this is what "queued by this call" means, and it's only used for the
        # log line: every 5 minutes, "queued 1 follow-up" has to mean a new one.
        created = conn.execute(
            """SELECT 1 FROM candidates
               WHERE lead_id = ? AND campaign_id = ? AND kind = 'followup'""",
            (row["lead_id"], campaign_id),
        ).fetchone() is None
        db.upsert_candidate(
            conn,
            row["lead_id"],
            campaign_id,
            "followup",
            lead_name=row["name"],
            lead_company=row["company"],
            lead_email=row["email"],
            campaign_name=row["campaign_name"],
            reason=decision.reason,
            last_message_preview=to_plain_text(last.body)[:200],
            last_message_at=last.timestamp.astimezone(timezone.utc).isoformat(),
        )
        # The amber "Follow-up due" chip and list_inbox's tier both read this.
        # Only written when they're actually due — "waiting" stays the daily
        # scan's to write, since it owns the full picture of the thread.
        db.upsert_lead_state(conn, row["lead_id"], campaign_id, category="followup")
    return created


def run_daily_scan() -> None:
    """Cheap pass: no Claude calls. Follow-ups are surfaced as candidates for
    Andrew to generate on demand (single or bulk) from the dashboard. Replies
    (a lead's message sitting unanswered) still auto-draft immediately, since
    that's the "respond fast to a live lead" path — see webhook.py for the
    primary trigger; this is the safety net for any missed webhook. Leads
    Smartlead's own classifier tagged Auto-Reply (out-of-office / autoresponder
    bounces) get pulled in too, with a lightweight "please forward this" nudge
    instead of the normal reply/follow-up pipeline."""
    log.info("daily scan starting")
    categories = smartlead.fetch_categories()
    # id -> name, so pass one below can record what Smartlead actually calls
    # every lead's category, not just the three ids this scan acts on.
    category_names = {cid: name for name, cid in categories.items()}
    interested_id = categories.get(settings.interested_category_name)
    autoreply_id = categories.get(settings.autoreply_category_name)
    booked_id = _category_id_fuzzy(categories, settings.meeting_booked_category_name)
    if interested_id is None:
        log.warning("could not resolve '%s' category id, skipping scan", settings.interested_category_name)
        return
    if autoreply_id is None:
        log.warning(
            "could not resolve '%s' category id — auto-reply leads won't be pulled in this scan",
            settings.autoreply_category_name,
        )
    if booked_id is None:
        log.warning(
            "could not resolve '%s' category id — booked leads won't be detected this scan",
            settings.meeting_booked_category_name,
        )

    still_due_followups: set[tuple[int, int]] = set()
    failed_leads = 0
    failed_campaigns = 0
    booked_seen = 0

    # Two passes over the same leads, split by what they cost.
    #
    # Pass one only *lists* leads — one paginated call per campaign, no per-lead
    # network — and records every booked lead as it goes, since a booking needs
    # no thread to decide anything. Pass two does the expensive part: a thread
    # fetch per interested/auto-reply lead, ~150 of them.
    #
    # The split exists because the two used to be interleaved, and anything that
    # threw during the expensive part of campaign 5 killed campaigns 6..28 for
    # that whole run: only _process_lead was guarded, so a Smartlead 429 or a
    # timeout raised straight out of the loop. It ran that way for two weeks —
    # every campaign older than the fifth stayed frozen at its Jul 20 state, and
    # 34 of the account's 36 Meeting-Booked leads never got a row at all, so
    # they were missing from the dashboard entirely. Bookings are the one thing
    # the scan records that has no other source, so they are now written before
    # anything costly can fail, and a campaign that fails to list no longer
    # takes the rest of the account down with it.
    pending: list[tuple[dict, str, bool, str | None]] = []

    for campaign in smartlead.list_campaigns():
        campaign_id = campaign.get("id")
        campaign_name = campaign.get("name", "")
        if campaign_id is None:
            continue
        try:
            for raw_lead in smartlead.list_campaign_leads(campaign_id):
                lead = smartlead.normalize_lead(raw_lead, campaign_id)
                if lead["id"] is None:
                    continue
                is_autoreply = detector.category_matches(lead, autoreply_id)
                is_booked = detector.category_matches(lead, booked_id)
                sl_name = category_names.get(lead.get("lead_category_id"))
                if settings.show_not_interested_leads and norm_category_name(sl_name or "") == norm_category_name(settings.not_interested_category_name):
                    try:
                        _show_not_interested_lead(lead, campaign_name, sl_name)
                    except Exception:
                        failed_leads += 1
                        log.exception("could not import Not Interested lead %s", lead["id"])
                    continue
                if (
                    not detector.is_interested(lead, interested_id)
                    and not is_autoreply
                    and not is_booked
                ):
                    # This lead isn't one of the three categories this scan
                    # otherwise acts on, so it never reaches _process_lead —
                    # mirror whatever Smartlead calls it instead (costs no
                    # extra network call; the listing above already paid for
                    # it). This is what keeps a lead who moved to Not
                    # Interested/Do Not Contact/a custom category *after*
                    # being tracked as a live conversation from staying stuck
                    # under a stale 'reply'/'followup' label forever.
                    _sync_category_from_smartlead(lead["id"], campaign_id, sl_name)
                    continue
                if is_booked:
                    # Isolate per lead, same as pass two: one lead that can't be
                    # recorded must not cost us the rest of the campaign.
                    try:
                        _process_lead(lead, campaign_name, False, True, smartlead_category=sl_name)
                        booked_seen += 1
                    except Exception:
                        failed_leads += 1
                        log.exception("booked lead %s failed, continuing", lead["id"])
                else:
                    pending.append((lead, campaign_name, is_autoreply, sl_name))
        except Exception:
            failed_campaigns += 1
            log.exception(
                "campaign %s (%r) failed while listing leads, continuing with the next",
                campaign_id,
                campaign_name,
            )

    for lead, campaign_name, is_autoreply, sl_name in pending:
        # Isolate per lead. One bad lead used to abort the whole scan —
        # an Anthropic outage or an exhausted credit balance during
        # language detection took out all remaining campaigns and left
        # leads_state empty, so the inbox looked like the account had no
        # leads at all rather than showing a partial result.
        try:
            if _process_lead(lead, campaign_name, is_autoreply, False, smartlead_category=sl_name):
                still_due_followups.add((lead["id"], lead["campaign_id"]))
        except Exception:
            failed_leads += 1
            log.exception("lead %s failed during scan, continuing", lead["id"])

    # "Every follow-up still due" is only true of a complete pass. A campaign
    # that failed to list contributed no leads to still_due_followups, so
    # clearing against a partial set would dismiss its open candidates as though
    # the leads had answered.
    if failed_campaigns:
        log.warning(
            "%d campaign(s) failed to list — keeping existing follow-up candidates",
            failed_campaigns,
        )
    else:
        with db.db_session() as conn:
            db.clear_stale_open_candidates(conn, "followup", still_due_followups)

    log.info(
        "daily scan done: %d booked lead(s) recorded, %d leads still due for a "
        "follow-up, %d lead(s) failed, %d campaign(s) failed",
        booked_seen,
        len(still_due_followups),
        failed_leads,
        failed_campaigns,
    )

    # Every booking belongs in the Bookings tab, including ones recorded from
    # Smartlead's category, a manual status change or before the tab existed.
    # Fail-soft and a no-op without INTERESTED_SHEET_ID.
    with db.db_session() as conn:
        booked_leads = db.list_booked_leads(conn)
    interested_sheet.reconcile_bookings(booked_leads)

    # Overnight pre-generation: hand every eligible due follow-up to the Batch
    # API (50% token cost) so drafts are waiting for review by morning. The
    # 5-minute poll job (start_scheduler) consumes the results. Failures here
    # must never break the scan — candidates simply stay open for the
    # interactive Generate path.
    if settings.auto_generate_followups and still_due_followups:
        try:
            batch_gen.submit_followup_batch()
        except Exception:
            log.exception("follow-up batch submission failed")


def _process_lead(
    lead: dict,
    campaign_name: str,
    is_autoreply: bool = False,
    is_booked: bool = False,
    smartlead_category: str | None = None,
) -> bool:
    """Record the lead's inbox summary and return True if it's an open follow-up
    candidate. Every interested (or auto-reply, or booked) lead gets a
    leads_state row (so it shows in the inbox); replies still auto-draft,
    follow-ups still become candidates, auto-replies get a one-shot nudge
    draft, and booked leads get frozen (db.mark_lead_booked)."""
    if smartlead_category:
        sequences.on_smartlead_category(lead["id"], lead["campaign_id"], smartlead_category)
    with db.db_session() as conn:
        state = db.get_lead_state(conn, lead["id"], lead["campaign_id"])
        followup_count = state["followup_count"] if state else 0
        lead_status = state["status"] if state else "active"
        has_open = db.has_open_draft(conn, lead["id"], lead["campaign_id"])
        name_locked = bool(state["name_locked"]) if state else False

    base_fields = dict(
        email=lead["email"],
        company=lead["company_name"],
        website=lead["website"],
        timezone_guess=guess_timezone(campaign_name),
        interested=1,
        campaign_name=campaign_name,
    )
    if smartlead_category is not None:
        base_fields["smartlead_category"] = smartlead_category
    # Skip once Andrew has manually corrected the name (api_set_lead_name) —
    # otherwise this scan (daily cron or "Rescan now") reverts it right back
    # to Smartlead's own first_name on the very next run.
    if not name_locked:
        base_fields["name"] = lead["first_name"]

    # Meeting booked — the success outcome. Freeze all outreach (open drafts
    # stale, candidates dismissed, status 'booked') but keep the lead visible
    # in the inbox with a "Booked" badge so pre-call context stays one click
    # away. Normally skip the (network) thread fetch: nothing left to decide
    # here, and replies from booked leads still auto-draft via the webhook path.
    #
    # The exception is a lead we have no summary for — booked before we ever
    # saw it as Interested, which is most of them once the scan started
    # recording every booking. With no last_message_at it sorts to the bottom
    # of the inbox as a bare name with no date and no preview. So fetch the
    # thread exactly once, the first time we record the booking; the steady
    # state is still free. A failure here must not lose the booking itself,
    # which is the whole point of recording it before anything expensive.
    if is_booked:
        summary: dict = {}
        if not (state and state["last_message_at"]):
            try:
                thread = pipeline.fetch_normalized_thread(lead["campaign_id"], lead["id"])
                summary = _summary_for(lead, thread, "booked", thread[-1] if thread else None)
            except Exception:
                log.exception(
                    "booked lead %s: thread fetch failed, recording without a preview",
                    lead["id"],
                )
        with db.db_session() as conn:
            db.upsert_lead_state(
                conn, lead["id"], lead["campaign_id"], **base_fields, **summary
            )
            db.mark_lead_booked(conn, lead["id"], lead["campaign_id"])
        if lead_status != "booked":
            booking_guard.enforce_booked_lead(lead["id"], lead["campaign_id"], lead.get("email") or "")
            log.info("lead %s marked as booked (Meeting-Booked category)", lead["id"])
        return False

    # A booking is a manual lock once recorded locally. Smartlead may change its
    # category after another outbound email, but scans must not interpret that
    # provider-side drift as an instruction to reopen the lead. Reassert the
    # booked category remotely and keep the local freeze. Only the dashboard's
    # manual category action can release it.
    if lead_status == "booked":
        if smartlead_category and norm_category_name(smartlead_category) != norm_category_name(
            settings.meeting_booked_category_name
        ):
            _push_category_to_smartlead(
                lead["campaign_id"], lead["id"], settings.meeting_booked_category_name,
                pause=True, override_lock=True,
            )
        with db.db_session() as conn:
            db.mark_lead_booked(conn, lead["id"], lead["campaign_id"])
        return False

    # Stopped/blacklisted leads stay out of the inbox — record the flag, skip the
    # (network) thread fetch, and don't touch their status.
    if lead_status in ("stopped", "blacklisted"):
        with db.db_session() as conn:
            db.upsert_lead_state(conn, lead["id"], lead["campaign_id"], **base_fields)
        return False

    thread = pipeline.fetch_normalized_thread(lead["campaign_id"], lead["id"])
    last_msg = thread[-1] if thread else None

    if is_autoreply:
        # No temperature read here on purpose: Smartlead has already told us this
        # is an autoresponder, which is the cold bucket by definition, and the
        # rating never cools a lead down anyway. Asking a model to confirm it
        # would be a call per auto-reply lead per scan that can't change a thing.
        summary = _summary_for(lead, thread, "auto_reply", last_msg)
        # Committed on its own, before any drafting: see the note below.
        with db.db_session() as conn:
            db.upsert_lead_state(conn, lead["id"], lead["campaign_id"], **base_fields, **summary)
        with db.db_session() as conn:
            in_sequence = sequences.open_enrollment_for_lead(
                conn, lead["id"], lead["campaign_id"]
            ) is not None
            if (
                settings.auto_draft_replies
                and not has_open
                and not in_sequence
                and last_msg is not None
                and not db.has_drafted_reply_to(conn, lead["id"], lead["campaign_id"], last_msg.message_id)
            ):
                log.info("drafting auto-reply nudge for lead %s", lead["id"])
                pipeline.create_draft(conn, lead, campaign_name, "autoreply", thread)
        return False

    # How hot the lead is, before the decision — a 🔥 lead (one who asked to
    # meet or call) is chased on a 24h clock instead of the FOLLOWUP_WAIT_DAYS
    # cadence, so the rating has to be current before decide() reads it. No
    # database session is open here: read() can call a model, and holding a
    # write transaction across one locks every other writer in the process.
    # Free for a lead whose newest message has already been judged, which is
    # every lead on every pass after the first.
    try:
        reading = lead_temperature.read(thread, state)
    except Exception:
        # A rating is an ordering hint. It must never cost the lead its scan.
        log.exception("temperature read failed for lead %s", lead["id"])
        reading = None
    rated = reading.temperature if reading else lead_temperature.current(state)

    decision = detector.decide(
        thread, followup_count, lead_status, hot=rated == lead_temperature.HOT
    )
    summary = _summary_for(
        lead, thread, _CATEGORY.get(decision.action, "waiting"), last_msg
    )
    summary.update(lead_temperature.fields(reading))

    # The inbox summary commits on its own, before anything slow. Two reasons.
    # It used to share a transaction with the create_draft below, so a lead the
    # scan had already read stayed invisible until Claude finished writing to
    # them — on a pass with several replies, minutes. And an open SQLite write
    # transaction is an exclusive writer lock (WAL allows exactly one), so that
    # same wait blocked every other write in the process: the rest of the scan,
    # a send, a webhook recording a brand-new reply.
    with db.db_session() as conn:
        db.upsert_lead_state(
            conn, lead["id"], lead["campaign_id"], **base_fields, **summary
        )

    if has_open:
        # Already have an editable draft for this lead — leave it be.
        return False

    # No live mailbox to reply from (REQUIRE_KNOWN_SENDER clients only):
    # don't draft and don't queue, so a dead thread never reaches the review
    # queue as an email that could not be sent anyway.
    if decision.action != detector.Action.NONE and not signatures.is_sendable(
        detector.last_sender_email(thread)
    ):
        log.info(
            "lead %s skipped: sending mailbox %s is retired, thread is dead",
            lead["id"],
            detector.last_sender_email(thread) or "(unknown)",
        )
        return False

    if decision.action == detector.Action.REPLY:
        from app import onebody_review
        if onebody_review.held(lead["campaign_id"], lead["id"], last_msg.message_id):
            return False
        if not auto_draft.claim(lead["campaign_id"], lead["id"], last_msg.message_id):
            with db.db_session() as conn:
                db.upsert_lead_state(
                    conn, lead["id"], lead["campaign_id"], status="awaiting_reply"
                )
            return False
        log.info("drafting reply for lead %s: %s", lead["id"], decision.reason)
        with db.db_session() as conn:
            draft_id = pipeline.create_draft(conn, lead, campaign_name, "reply", thread)
            db.upsert_lead_state(
                conn, lead["id"], lead["campaign_id"], status="awaiting_reply"
            )
        from app import auto_replies
        auto_replies.schedule_reviewed(draft_id, thread)
        return False

    if decision.action == detector.Action.FOLLOWUP:
        with db.db_session() as conn:
            if sequences.open_enrollment_for_lead(conn, lead["id"], lead["campaign_id"]) is not None:
                return False  # the subsequence is doing the following up
            db.upsert_candidate(
                conn,
                lead["id"],
                lead["campaign_id"],
                "followup",
                lead_name=lead["first_name"],
                lead_company=lead["company_name"],
                lead_email=lead["email"],
                campaign_name=campaign_name,
                reason=decision.reason,
                last_message_preview=summary["last_message_preview"],
                last_message_at=summary["last_message_at"],
            )
        return True

    return False


def run_due_send_loop() -> None:
    # Subsequence bookkeeping first: a queued category write (e.g. the trigger
    # put back on resume) must land before that lead's step is checked.
    try:
        sequences.run_housekeeping()
    except Exception:
        log.exception("sequence housekeeping failed")

    with db.db_session() as conn:
        due = db.list_due_scheduled(conn)

    for draft in due:
        # Claim the draft before anything touches Smartlead. Without this a
        # crash between the send and the "sent" write, or two overlapping
        # loops, could send the same email twice. A claim that never resolves
        # is left as 'sending' for a human rather than retried.
        with db.db_session() as conn:
            claimed = conn.execute(
                "UPDATE drafts SET status = 'sending', send_error = NULL WHERE id = ? AND status = 'scheduled'",
                (draft["id"],),
            ).rowcount
        if not claimed:
            continue
        # One draft failing must not take the rest of this minute's sends down
        # with it, which is what an exception escaping this loop used to do.
        try:
            _send_due_draft(dict(draft))
        except Exception as exc:
            log.exception("scheduled send of draft %s failed", draft["id"])
            with db.db_session() as conn:
                current = db.get_draft(conn, draft["id"])
                if current is None or current["status"] != "sending":
                    continue
                if current["kind"] == "auto_response":
                    db.update_draft(conn, draft["id"], kind="reply", status="pending", scheduled_at=None, send_error="Automatic send stopped; review required: " + str(exc)[:400])
                elif current["kind"] == "sequence":
                    sequences.on_send_failed(conn, current, str(exc))
                elif _permanent_send_error(exc):
                    # Retrying cannot help: the mailbox or campaign is gone in
                    # Smartlead. Five revive follow-ups whose mailboxes had been
                    # removed were retried every minute for four weeks
                    # (21,500 failures in 72 h, Nov 2026).
                    db.update_draft(conn, draft["id"], status="aborted", send_error=str(exc)[:500])
                else:
                    db.update_draft(conn, draft["id"], status="scheduled", send_error=str(exc)[:500])


def _permanent_send_error(exc: Exception) -> bool:
    """A Smartlead 400/404/422: the request itself is invalid, so the same
    send will fail the same way next minute. 401/403/429/5xx may clear up."""
    return isinstance(exc, smartlead.SmartleadError) and getattr(exc, "status_code", None) in (400, 404, 422)


def _mark_lead_waiting_on_them(
    conn, lead_id: int, campaign_id: int, keep_category: bool = False
) -> None:
    """We just sent a message — the ball is in the lead's court now, so the
    chip should say "In conversation", not whatever it said before we sent
    (main.api_send already did this for the immediate "Send now" click; a
    scheduled follow-up firing through this same function used to skip it
    entirely, so a lead stayed marked "Follow-up due" — or, for a hot lead
    sitting above everyone else in the inbox, visibly stale right under the
    🔥 header — until the next daily scan happened to recompute it, up to 24h
    later). Never touches temperature or the hot/24h-vs-72h follow-up clock —
    those are a separate axis (app/lead_temperature.py) that doesn't reset on
    a send."""
    state = db.get_lead_state(conn, lead_id, campaign_id)
    fields = {"last_message_kind": "sent", "last_message_at": db.now_iso()}
    # A subsequence step keeps the lead in its trigger category: 'waiting' is
    # what puts a lead back on the AI follow-up clock (_queue_due_followup).
    if not (state and state["status"] == "booked") and not keep_category:
        fields["category"] = "waiting"
    db.upsert_lead_state(conn, lead_id, campaign_id, **fields)


def _sender_name(draft: dict, sender_email: str | None) -> str:
    """'Kurt' for kurt.johnson@..., used in the Slack 'answered' note."""
    local = (sender_email or draft.get("sender_email") or "").split("@")[0]
    first = re.split(r"[._\-+]", local)[0] if local else ""
    return first.capitalize()


def _send_due_draft(draft: dict, *, manual_click: bool = False) -> str:
    lead_id, campaign_id = draft["lead_id"], draft["campaign_id"]
    from app import aftercare
    is_aftercare = draft.get("kind") == "aftercare"
    # Only the dashboard's immediate send action grants this exception. A
    # scheduled draft, sequence step or approved aftercare remains guarded.
    manual_booking_override = manual_click and draft.get("kind") not in ("sequence", "aftercare")

    def stop_suppressed() -> str:
        with db.db_session() as conn:
            db.update_draft(conn, draft["id"], status="stale", send_error="Contact is stopped or opted out.")
        return "stale"

    if booking_guard.is_locally_suppressed(lead_id, draft.get("lead_email") or ""):
        return stop_suppressed()

    if is_aftercare:
        with db.db_session() as conn:
            if aftercare.approval_for(conn, draft, for_send=True) is None:
                db.update_draft(conn, draft["id"], status="stale", send_error="Aftercare approval missing, edited or outside its time window.")
                return "stale"

    def stop_booked() -> str:
        with db.db_session() as conn:
            db.update_draft(conn, draft["id"], status="stale", send_error="Meeting booked; outreach stopped.")
        log.info("draft %s blocked: meeting booked", draft["id"])
        return "stale"

    if not is_aftercare and not manual_booking_override and booking_guard.is_locally_booked(lead_id, draft.get("lead_email") or ""):
        booking_guard.freeze_local(lead_id, campaign_id, draft.get("lead_email") or "")
        return stop_booked()

    thread = pipeline.fetch_normalized_thread(campaign_id, lead_id)
    last = thread[-1] if thread else None
    if draft["kind"] == "auto_response" and not manual_booking_override:
        from app import auto_replies
        if not auto_replies.presend(draft, thread):
            with db.db_session() as conn:
                db.update_draft(conn, draft["id"], kind="reply", status="pending", scheduled_at=None,
                                send_error="Automatic reply stopped: conversation or eligibility changed; review required.")
            return "pending"
    if is_aftercare and (not last or last.message_id != draft.get("reply_message_id")):
        with db.db_session() as conn:
            db.update_draft(conn, draft["id"], status="stale", send_error="Conversation changed since the approved aftercare message.")
        return "stale"
    is_sequence = draft["kind"] == "sequence"

    if is_sequence:
        # Its own, stricter check: any reply since the sequence's last email,
        # the lead's live Smartlead category, and the enrollment still being
        # the one this step belongs to. See sequences.presend_check.
        verdict = sequences.presend_check(draft, thread)
        if verdict == sequences.WAIT:
            with db.db_session() as conn:
                sequences.defer(conn, draft)
            return "scheduled"
        if verdict != sequences.SEND:
            return "stale"

    # Race-check before sending. For a follow-up, the thread's last message is
    # normally *ours* (that's why a follow-up is due) — any reply appearing
    # since we drafted means the lead spoke up and this follow-up is now
    # stale, so abort unconditionally. For a reply/autoreply draft, the last
    # message is *always* the lead's (that's literally what we're replying
    # to) — comparing kind alone would abort every single send. Only abort
    # there if it's a *newer* reply than the one this draft actually answers
    # (draft["reply_message_id"] is the message_id it was drafted against).
    if last and last.kind == "reply" and not is_sequence:
        if draft["kind"] == "followup" or last.message_id != draft["reply_message_id"]:
            with db.db_session() as conn:
                db.update_draft(conn, draft["id"], status="stale")
                state = db.get_lead_state(conn, lead_id, campaign_id)
                if not (state and state["status"] == "booked"):
                    db.upsert_lead_state(conn, lead_id, campaign_id, status="awaiting_reply")
            log.info("draft %s aborted: lead has a newer reply than this draft addresses", draft["id"])
            return "stale"

    if settings.dry_run:
        log.info("[DRY_RUN] would send draft %s to lead %s", draft["id"], lead_id)
        with db.db_session() as conn:
            sent_at = db.now_iso()
            db.update_draft(conn, draft["id"], status="sent", sent_at=sent_at)
            _mark_lead_waiting_on_them(conn, lead_id, campaign_id, keep_category=is_sequence)
            if is_sequence:
                sequences.on_step_sent(conn, draft, sent_at)
        return "sent"

    # Use the freshly-fetched thread's message identifiers rather than the
    # values stored on the draft: a draft can sit around (queued follow-up,
    # scheduled send) while the thread moves on underneath it — e.g. Andrew
    # replies directly from Smartlead's own inbox. Mixing a stale
    # reply_message_id/reply_email_time (pointing at an old message) with a
    # freshly-fetched stats_id confuses Smartlead's threading: a real send
    # went "To" the original sequence recipient instead of continuing the
    # actual thread, because only stats_id was being refreshed here. Keep
    # all three in sync off the same message, falling back to the draft's
    # stored values only if the thread fetch came back empty.
    reply_message_id = last.message_id if last else draft["reply_message_id"]
    reply_email_time = last.timestamp.isoformat() if last else draft["reply_email_time"]
    stats_id = last.stats_id if last else draft["reply_stats_id"]
    sender_email = detector.last_sender_email(thread)
    # Last line of defence for REQUIRE_KNOWN_SENDER clients: the mailbox may
    # have been retired between drafting and the scheduled send.
    if not signatures.is_sendable(sender_email):
        with db.db_session() as conn:
            db.update_draft(conn, draft["id"], status="aborted")
            if is_sequence:
                db.stop_sequence_enrollments(conn, lead_id, campaign_id, "mailbox_dead")
        log.warning(
            "draft %s aborted: sending mailbox %s is retired, thread is dead",
            draft["id"], sender_email or "(unknown)",
        )
        return "aborted"
    # cc_override / to_override are what Andrew put in the recipients row
    # before sending — for cc that includes an empty string, which means he
    # cleared the auto-derived Cc on purpose. Only NULL (never edited) falls
    # back to the auto-derived values.
    cc_override = draft.get("cc_override")
    cc = cc_override if cc_override is not None else detector.next_reply_cc(thread, own_email=sender_email)

    # Always send an explicit To rather than letting Smartlead default it to
    # the *imported* lead email: outreach often goes to a generic info@ and a
    # real person answers from their own mailbox, and the reply belongs to that
    # person. next_reply_to picks the address the lead last wrote from, which
    # is also exactly what the dashboard showed before the click.
    with db.db_session() as conn:
        lead_state = db.get_lead_state(conn, lead_id, campaign_id)
    lead_email = (lead_state["email"] if lead_state else "") or draft.get("lead_email") or ""
    to_email = draft.get("to_override") or detector.next_reply_to(thread, lead_email=lead_email)
    signature = signatures.for_draft(draft["signature_html"], sender_email, campaign_id)
    send_body = compose_send_body({**draft, "signature_html": signature})
    log.info(
        "[SIG-DEBUG] _send_due_draft: draft_id=%s sender=%s stats_id=%s send_body_len=%d "
        "contains_table_tag=%s send_body_tail=%r",
        draft["id"], sender_email, stats_id, len(send_body),
        "<table" in send_body, send_body[-120:],
    )
    # Automated and scheduled sends still fail closed on unreadable status.
    if is_aftercare:
        if not aftercare.allow_send(draft, thread):
            return stop_booked()
    elif not manual_booking_override and not booking_guard.allow_send(lead_id, campaign_id, lead_email):
        return stop_booked()
    if booking_guard.is_locally_suppressed(lead_id, lead_email):
        return stop_suppressed()
    if draft["kind"] == "auto_response" and not manual_booking_override and not auto_replies.enabled():
        with db.db_session() as conn:
            db.update_draft(conn, draft["id"], kind="reply", status="pending", scheduled_at=None,
                            send_error="Automatic replies are off; review required.")
        return "pending"
    resp = smartlead.reply_to_thread(
        campaign_id,
        send_body,
        reply_message_id,
        reply_email_time,
        stats_id,
        cc=cc,
        to_email=to_email,
        attachments=draft_attachments(draft),
    )
    log.info("[SIG-DEBUG] _send_due_draft: draft_id=%s smartlead response=%r", draft["id"], resp)

    with db.db_session() as conn:
        sent_at = db.now_iso()
        db.update_draft(conn, draft["id"], status="sent", sent_at=sent_at)
        if draft["kind"] == "followup":
            db.increment_followup_count(conn, lead_id, campaign_id)
        _mark_lead_waiting_on_them(conn, lead_id, campaign_id, keep_category=is_sequence)
        if is_sequence:
            sequences.on_step_sent(conn, draft, sent_at)
    # OneBody: a reply carrying the booking link puts the lead in its
    # "Interested in 45 ..." category so the subsequence follows up.
    from app import onebody_subsequence
    onebody_subsequence.after_reply_sent(draft, send_body)
    try:
        from app import slack_links
        with db.db_session() as conn:
            slack_links.mark_answered(conn, draft, sent_at, sender=_sender_name(draft, sender_email))
    except Exception:
        log.exception("could not record the Slack 'answered' mark for draft %s", draft["id"])
    log.info("sent draft %s to lead %s", draft["id"], lead_id)
    return "sent"


_scheduler: BackgroundScheduler | None = None


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None


def start_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is not None:
        return _scheduler

    sched = BackgroundScheduler(timezone=timezone.utc)
    sched.add_job(
        _run_scan_locked,
        CronTrigger(hour=settings.daily_scan_hour_utc, minute=0),
        id="daily_scan",
    )
    sched.add_job(run_due_send_loop, "interval", minutes=1, id="due_send_loop")
    sched.add_job(retry_dnc_suppressions, "interval", minutes=1, id="retry_dnc_suppressions", max_instances=1)
    sched.add_job(
        booking_guard.run_native_booking_guard, "interval", seconds=30,
        id="native_booking_guard", max_instances=1, coalesce=True,
        next_run_time=datetime.now(timezone.utc),
    )
    sched.add_job(batch_gen.poll_gen_batches, "interval", minutes=5, id="gen_batch_poll")
    from app import slack_links
    sched.add_job(slack_links.run_sync, "interval", minutes=1, id="slack_links_sync",
                  max_instances=1, coalesce=True)
    if settings.deliverability_health_enabled and settings.mailbox_health_check_hours > 0:
        sched.add_job(
            deliverability_health.run_health_check,
            "interval",
            hours=max(1, settings.mailbox_health_check_hours),
            id="deliverability_health",
            max_instances=1,
            coalesce=True,
            # Populate a fresh install shortly after boot without delaying the
            # web server or competing with init_db/startup.
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30),
        )
        # Both jobs exist in every container but do nothing until that client's
        # Health tab turns placement tests on. Reading finished tests is free and
        # also picks up tests made by hand in Smartlead; starting one spends credits.
        sched.add_job(
            placement.run_collect_and_enforce,
            "interval",
            hours=max(1, settings.placement_collect_hours),
            id="placement_collect",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2),
        )
        sched.add_job(
            placement.run_weekly,
            CronTrigger(day_of_week=settings.placement_weekday, hour=settings.placement_hour_utc, minute=0),
            id="placement_weekly",
            max_instances=1,
            coalesce=True,
        )
    # Frequent, cheap safety-net so a lead's reply surfaces on its own within a
    # few minutes even when the webhook is missed (it's fire-and-forget, and a
    # reply landing during a deploy restart is lost). Unlike the daily scan this
    # doesn't walk every lead in every campaign — it only re-checks the leads we
    # already track as live conversations, pulling their threads in bulk (~one
    # call per campaign). See run_reply_catch_scan.
    if settings.scan_interval_minutes > 0:
        sched.add_job(
            run_reply_catch_scan,
            "interval",
            minutes=1,
            id="reply_catch_scan",
            max_instances=1,
            coalesce=True,
        )
    # How fast a lead's *first* reply shows up, which is the latency that
    # actually costs meetings. Two Smartlead calls, no per-lead work — cheap
    # enough to run far more often than the pass above. See run_new_reply_poll.
    if settings.new_reply_poll_seconds > 0:
        sched.add_job(
            run_new_reply_poll,
            "interval",
            seconds=settings.new_reply_poll_seconds,
            id="new_reply_poll",
            max_instances=1,
            coalesce=True,
        )
    sched.start()
    _scheduler = sched
    return sched
