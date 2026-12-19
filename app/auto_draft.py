"""Whether a reply may be drafted without anyone clicking. Off by default.

Andrija, 19 Dec 2026: a draft is written only when he clicks Generate.
Replies still show up, get sorted and notify exactly as before.

If AUTO_DRAFT_REPLIES is ever turned back on, each message gets ONE automatic
attempt, recorded before the paid call. The reply-catch pass runs every minute
and used to retry a failed draft forever: One Body's rules say not to answer a
plain no, the model obeyed with an empty draft, the empty draft counted as an
error, and the same leads were paid for again all day.
"""

from app import db
from app.config import settings


def claim(campaign_id: int, lead_id: int, message_id: str | None) -> bool:
    if not settings.auto_draft_replies:
        return False
    key = f"auto_draft_attempt:{campaign_id}:{lead_id}"
    with db.db_session() as conn:
        if db.get_setting(conn, key) == str(message_id):
            return False
        db.set_setting(conn, key, str(message_id))
    return True
