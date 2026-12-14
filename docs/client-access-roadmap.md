# Client access: what's done and what's next

Audit of 14 Dec 2026, run with three Agency Agents personas (UX Architect + Persona Walkthrough, Identity & Access Engineer, Accessibility Auditor + UI Finish Gate). Goal: clients answer, follow up, schedule and book meetings entirely inside the dashboard.

## Done (14 Dec 2026)
- Per-user logins with admin/client roles, enforced on the server (`app/auth.py`, `python -m app.users`), lockout after repeated failed logins, who-sent-it recorded on drafts.
- Clients don't see: model picker and prices, Rescan, Pregled, Campaigns/Health/Stats, Subsequences, Models, Follow-up timing, auto-reply toggle, "Smartlead:" labels.
- "What needs you" summary line above the inbox; plain empty state.
- Draft actions grouped (send · change · discard); Schedule is the primary button for follow-ups; two-step Send ("Click again to send to …"); toasts after send/schedule/discard/stop.
- Plain labels: "Time to follow up", "Out of office", "Waiting on them", "Write reply with AI", "Improve with AI", "Discard draft", "Stop all emails to <name>", "Automatic follow-ups".
- Accessibility: visible focus ring, chip colours to 4.5:1, keyboard-reachable lead rows, labelled search/login/regenerate inputs, live region for AI generation.
- `DISPLAY_TIMEZONE` per container.

## Done (14 Dec 2026, second pass: UI/UX)
- "✓ Meeting booked" button in the lead actions row; clients get a plain status menu (Interested / Not interested / Wrong person / Out of office / Don't contact again / Start automatic follow-ups) instead of every raw category.
- Undo on Discard draft (`POST /api/drafts/{id}/restore`) and on Archive.
- Every `alert()` now shows as a red toast instead of a blocking browser box.
- Filters folded behind one "Filters" button with a count of active filters.
- Original/English tabs, "Show whole thread in English" and per-message English boxes hidden for English leads; "en" badge dropped from rows.

## Before the first client logs in (deploy steps)
1. Set a long random `SECRET_KEY`, **different in each `.env.*`** (the app only warns about a missing or default one).
2. In each container: `python -m app.users add <agency-admin> --role admin`, then one `--role client` user per client staff member.
3. OneBodyLDN: `DISPLAY_TIMEZONE=Europe/London`.

## Next (P1)
- Webhooks fail closed when their secret is blank, compare with `hmac.compare_digest`, and stop accepting `?secret=` in the URL (`app/webhook.py`).
- Origin check on state-changing requests (CSRF) once client sub-domains exist.
- Turn the models, templates and library modals into native `<dialog>`s (focus trap, focus return).
- Search across all tabs, not only the one open.
- `sent_by` for scheduler sends (`scheduled_by` or `'scheduler'`).

## Later (P2)
- Filters behind one "Filter" button on phones; a simple "Replies & meetings this month" card for clients.
- Template editing admin-only (decide with clients).
- Type/spacing scale in `style.css`; 2FA for admins.
