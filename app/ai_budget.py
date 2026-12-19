"""A hard daily ceiling on what this app may spend on AI.

On 18 Dec 2026 a retry loop made 1,100 paid calls for 35 drafts and cost $18,
and only an empty credit balance stopped it. Nothing in the app knew what it
was spending. Every paid call now goes through here: it reserves its worst-case
cost BEFORE the request and is refused if that would cross
`DAILY_AI_BUDGET_USD`; afterwards the reservation is replaced by the real cost.

- The day is UTC, so the numbers line up with the Anthropic console.
- All containers share one ledger (`AI_BUDGET_DB`, a shared volume in
  docker-compose.yml), so the ceiling is for the whole app, not per client.
- It fails closed: if the ledger can't be read, nothing is spent.
"""

import json
import logging
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings

log = logging.getLogger(__name__)

_WEB_SEARCH_USD = 0.01
# Allowance for pages a tool call pulls into the prompt, unknowable up front.
_TOOLS_RESERVE_USD = 0.10
# A model we have no price for is assumed to be expensive.
_UNKNOWN_PRICE = (10.0, 50.0)


class BudgetExceeded(RuntimeError):
    pass


def _path() -> Path:
    if settings.ai_budget_db:
        return Path(settings.ai_budget_db)
    return Path(settings.db_path).parent / "ai_spend.db"


def _connect():
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS spend (id INTEGER PRIMARY KEY, day TEXT NOT NULL,"
        " at TEXT NOT NULL, client TEXT, model TEXT, usd REAL NOT NULL,"
        " settled INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS spend_day ON spend(day)")
    return conn


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def spent_today() -> float:
    with closing(_connect()) as conn:
        return conn.execute(
            "SELECT COALESCE(SUM(usd), 0) FROM spend WHERE day = ?", (_today(),)
        ).fetchone()[0]


def reserve(model: str, usd: float) -> int:
    """Set aside `usd` for one call, or raise BudgetExceeded."""
    limit = settings.daily_ai_budget_usd
    try:
        with closing(_connect()) as conn:
            # IMMEDIATE: check and insert are one step, so two calls at once
            # can't both take the last of the budget.
            conn.execute("BEGIN IMMEDIATE")
            spent = conn.execute(
                "SELECT COALESCE(SUM(usd), 0) FROM spend WHERE day = ?", (_today(),)
            ).fetchone()[0]
            if spent + usd > limit:
                conn.execute("ROLLBACK")
                raise BudgetExceeded(
                    f"Daily AI limit reached: ${spent:.2f} of ${limit:.2f} used today and this "
                    f"could cost up to ${usd:.2f}. It resets at midnight UTC. "
                    "You can still write the message yourself or use a template."
                )
            row = conn.execute(
                "INSERT INTO spend (day, at, client, model, usd) VALUES (?, ?, ?, ?, ?)",
                (_today(), datetime.now(timezone.utc).isoformat(), settings.client_dir_name, model, usd),
            ).lastrowid
            conn.execute("COMMIT")
            return row
    except (sqlite3.Error, OSError) as exc:
        raise BudgetExceeded(f"AI spending can't be tracked, so nothing was sent: {exc}") from exc


def settle(reservation: int, usd: float) -> None:
    """Replace the reservation with the real cost. If this fails the higher
    reservation stands, which is the safe direction."""
    try:
        with closing(_connect()) as conn:
            conn.execute("UPDATE spend SET usd = ?, settled = 1 WHERE id = ?", (usd, reservation))
    except (sqlite3.Error, OSError):
        log.exception("could not settle AI spend %s", reservation)


def _price(model: str, prompt_tokens: float = 0) -> tuple[float, float]:
    from app import models_registry

    if model == "claude-haiku-5-5" and prompt_tokens > 100_000:
        return 0.50, 2.50
    entry = models_registry.ANTHROPIC_MODELS.get(model)
    if entry:
        return entry[1], entry[2]
    if "/" in model:
        live = models_registry._openrouter_live_prices().get(model) or {}
        fallback = models_registry._OPENROUTER_FALLBACK.get(model)
        price_in, price_out = live.get("input"), live.get("output")
        if price_in is None and fallback:
            price_in = fallback[1]
        if price_out is None and fallback:
            price_out = fallback[2]
        if price_in is not None and price_out is not None:
            return price_in, price_out
    return _UNKNOWN_PRICE


def estimate(model: str, max_tokens: int, prompt, tools=None) -> float:
    """Worst case for one call: nothing cached, the whole output allowance used."""
    text = prompt if isinstance(prompt, str) else json.dumps(prompt, default=str, ensure_ascii=False)
    tokens = len(text) / 3.5
    price_in, price_out = _price(model, tokens)
    write = 2.0 if '"ttl": "1h"' in text else 1.25 if "/" not in model else 1.0
    usd = (tokens * price_in * write + max_tokens * price_out) / 1_000_000
    if tools:
        usd += _TOOLS_RESERVE_USD + _WEB_SEARCH_USD * sum(
            t.get("max_uses") or 5 for t in tools if t.get("name") == "web_search"
        )
    return usd


def _num(obj, name: str) -> float:
    value = getattr(obj, name, None)
    return value if isinstance(value, (int, float)) else 0


def anthropic_cost(model: str, usage) -> float:
    fresh, read = _num(usage, "input_tokens"), _num(usage, "cache_read_input_tokens")
    written = _num(usage, "cache_creation_input_tokens")
    hour = _num(getattr(usage, "cache_creation", None), "ephemeral_1h_input_tokens")
    price_in, price_out = _price(model, fresh + read + written)
    tokens_in = fresh + read * 0.1 + hour * 2 + max(written - hour, 0) * 1.25
    searches = _num(getattr(usage, "server_tool_use", None), "web_search_requests")
    return (
        tokens_in * price_in + _num(usage, "output_tokens") * price_out
    ) / 1_000_000 + searches * _WEB_SEARCH_USD


def _estimate_kwargs(kwargs: dict) -> float:
    return estimate(
        kwargs["model"], kwargs.get("max_tokens", 4096),
        [kwargs.get("system"), kwargs.get("messages"), kwargs.get("tools")],
        kwargs.get("tools"),
    )


def _release_if_refused(reservation: int, exc: Exception) -> None:
    # An HTTP error answer is not billed. A timeout or dropped connection may
    # be, so its reservation stays.
    if isinstance(getattr(exc, "status_code", None), int):
        settle(reservation, 0.0)


class _Batches:
    def __init__(self, batches):
        self._batches = batches

    def __getattr__(self, name):
        return getattr(self._batches, name)

    def create(self, *, requests, **kwargs):
        requests = list(requests)
        # Batch tokens are half price. Usage arrives up to a day later, so the
        # estimate simply stays on the books.
        usd = sum(_estimate_kwargs(r["params"]) for r in requests) / 2
        reservation = reserve("batch", usd)
        try:
            return self._batches.create(requests=requests, **kwargs)
        except Exception as exc:
            _release_if_refused(reservation, exc)
            raise


class _Messages:
    def __init__(self, messages):
        self._messages = messages

    def __getattr__(self, name):
        return getattr(self._messages, name)

    @property
    def batches(self):
        return _Batches(self._messages.batches)

    def create(self, **kwargs):
        reservation = reserve(kwargs["model"], _estimate_kwargs(kwargs))
        try:
            response = self._messages.create(**kwargs)
        except Exception as exc:
            _release_if_refused(reservation, exc)
            raise
        settle(reservation, anthropic_cost(kwargs["model"], response.usage))
        return response

    @contextmanager
    def stream(self, **kwargs):
        reservation = reserve(kwargs["model"], _estimate_kwargs(kwargs))
        try:
            with self._messages.stream(**kwargs) as s:
                yield s
                settle(reservation, anthropic_cost(kwargs["model"], s.get_final_message().usage))
        except Exception as exc:
            _release_if_refused(reservation, exc)
            raise


class _Client:
    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        return getattr(self._client, name)

    @property
    def messages(self):
        return _Messages(self._client.messages)


def client():
    """The only way this app may build an Anthropic client
    (tests/test_ai_budget.py fails on any other)."""
    import anthropic

    return _Client(anthropic.Anthropic(api_key=settings.anthropic_api_key))
