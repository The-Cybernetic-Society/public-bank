"""
What the AI costs, counted where it is spent.

Every model call the service makes is written to `ai_calls` with the tokens it used and what that cost at the
published price, so the person paying can see the month so far (WhatsApp COSTS), is told at 80% and 100% of the
month's budget, and gets one line a week while anything is being spent. Past the budget the model is not called:
the conversation gives way to the fixed questions, drafting to word matching, and ASK to its plain answer, all of
which were always there for a service with no key.

Prices are US dollars per million tokens, from Anthropic's pricing page on 20 Dec 2026 and DeepSeek's pricing page
(https://api-docs.deepseek.com/quick_start/pricing.md, peak rates) on 26 Dec 2026; PB_AI_PRICES overrides them
(JSON, {"model-prefix": [input, output]}). A model not listed is priced as the dearest one here, so an unknown is
never undercounted. When the provider reports no token counts (tests, an odd response) they are estimated from
length and the row is marked `estimated`.
"""
from __future__ import annotations

import calendar
import json
import logging
import os
import time

from .db import new_id, now, row, rows, tx

log = logging.getLogger("publicbank.aicost")
PRICES = {
    "claude-opus-5-5": (4.0, 20.0),         # Anthropic pricing page, 20 Dec 2026
    "claude-sonnet-5-5": (2.0, 10.0),       # Anthropic pricing page, 20 Dec 2026
    "claude-haiku-5-5": (0.10, 0.50),       # Anthropic pricing page, 20 Dec 2026
    "deepseek-flash": (0.30, 1.20),         # https://api-docs.deepseek.com/quick_start/pricing.md (peak, 26 Dec 2026)
    "deepseek-v4-flash": (0.30, 1.20),      # https://api-docs.deepseek.com/quick_start/pricing.md (peak, 26 Dec 2026)
    "deepseek-v4-pro": (1.32, 3.96),        # https://api-docs.deepseek.com/quick_start/pricing.md (peak, 26 Dec 2026)
}
try:
    PRICES |= {k: (float(v[0]), float(v[1])) for k, v in json.loads(os.environ.get("PB_AI_PRICES", "") or "{}").items()}
except Exception:
    pass
BUDGET_USD = float(os.environ.get("PB_AI_BUDGET_USD", "25") or 0)       # a month; 0 = no limit
ASK_PER_DAY = int(os.environ.get("PB_ASK_PER_DAY", "20") or 0)          # free-form questions one person may put to the model in a day


def price(model: str) -> tuple[float, float]:
    for k, v in PRICES.items():
        if str(model).startswith(k):
            return v
    return max(PRICES.values())


def _token_count(x) -> int | None:
    if isinstance(x, bool) or not isinstance(x, int) or x < 0:
        return None
    return x


def record(con, purpose: str, ref: str | None, model: str, request, response: str, ms: int, ok: bool, usage=None) -> None:
    """One call into the log. `usage` is (input tokens, output tokens) as the provider reported them, or None."""
    req = request if isinstance(request, str) else json.dumps(request, ensure_ascii=False)
    est = 0
    tin = _token_count(usage[0]) if isinstance(usage, (tuple, list)) and len(usage) >= 2 else None
    tout = _token_count(usage[1]) if isinstance(usage, (tuple, list)) and len(usage) >= 2 else None
    if tin is None or tout is None:
        usage, est = (len(req) // 4 + 1, len(response or "") // 4 + 1), 1
    else:
        usage = (tin, tout)
    pin, pout = price(model)
    micros = int(round(usage[0] * pin + usage[1] * pout))                # dollars per million tokens = micro-dollars per token
    with tx(con):
        con.execute("INSERT INTO ai_calls (id,purpose,ref,model,request,response,ms,ok,tokens_in,tokens_out,micros,estimated,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (new_id("ai_"), purpose, ref, model, req, response or "", int(ms), 1 if ok else 0, int(usage[0]), int(usage[1]), micros, est, now()))


def _month_start(t: float | None = None) -> int:
    g = time.gmtime(t or time.time())
    return calendar.timegm((g.tm_year, g.tm_mon, 1, 0, 0, 0))


def _usd(micros) -> float:
    """Micro-dollars as dollars. Postgres hands a SUM back as a Decimal and SQLite as an int; both become a float here."""
    return float(micros or 0) / 1e6


def spent(con, since: int | None = None) -> float:
    """Dollars since `since` (default: the first of this month, UTC)."""
    r = row(con.execute("SELECT COALESCE(SUM(micros),0) AS m FROM ai_calls WHERE created_at>=?", (since if since is not None else _month_start(),)).fetchone())
    return _usd(r["m"])


def over(con) -> bool:
    """Is the month's budget spent? A fault in the counting must never stop a conversation, so on any error: no."""
    try:
        return bool(BUDGET_USD) and spent(con) >= BUDGET_USD
    except Exception:
        log.exception("aicost: could not read the month's spend")
        return False


def asks_today(con, who: str) -> int:
    return row(con.execute("SELECT COUNT(*) AS c FROM ai_calls WHERE purpose='ask' AND ref=? AND created_at>=?", (who, now() - 86400)).fetchone())["c"]


def summary(con) -> str:
    since = _month_start()
    by = rows(con.execute("SELECT purpose, COUNT(*) AS n, SUM(tokens_in) AS i, SUM(tokens_out) AS o, SUM(micros) AS m, SUM(estimated) AS e FROM ai_calls WHERE created_at>=? GROUP BY purpose ORDER BY SUM(micros) DESC", (since,)).fetchall())
    total = sum(_usd(b["m"]) for b in by)
    week = spent(con, now() - 7 * 86400)
    lines = [f"AI cost this month: ${total:.2f}" + (f" of a ${BUDGET_USD:.0f} budget" if BUDGET_USD else " (no budget set)") + f". Last 7 days: ${week:.2f}."]
    for b in by:
        lines.append(f"- {b['purpose']}: {b['n']} calls, ${_usd(b['m']):.2f}")
    if not by:
        lines.append("No model calls this month.")
    if any(int(b["e"] or 0) for b in by):
        lines.append("Some token counts were estimated from length.")
    lines.append("This is the service's own count at published prices. The provider's console is the bill.")
    return "\n".join(lines)
