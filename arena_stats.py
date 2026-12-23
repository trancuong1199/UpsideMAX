"""Read-only progress counters shared by the market maker and the Telegram bot."""

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SKILLS = Path(os.environ.get("UPSIDE_SKILLS_DIR", Path.home() / "upside-arena"))
sys.path.insert(0, str(SKILLS / "skills/upside-arena/scripts"))

from arena_api import Wire, CAMPAIGN  # noqa: E402

VN = timezone(timedelta(hours=7))
DAY_TARGET = 2000
WEEK_VOLUME = 500_000
# Formal phase opened 2026-12-22 11:00 UTC+7; survival weeks run 7 days from there.
PHASE_START = datetime(2026, 12, 22, 11, 0, tzinfo=VN)


def q(kind, **f):
    return Wire("dev").query(kind, **f)


def day_start_ms(now=None):
    """Competition days roll at 11:00 UTC+7."""
    now = now or datetime.now(VN)
    start = now.replace(hour=11, minute=0, second=0, microsecond=0)
    if now < start:
        start -= timedelta(days=1)
    return int(start.timestamp() * 1000), start


def week_start_ms(now=None):
    now = now or datetime.now(VN)
    weeks = max(0, (now - PHASE_START).days // 7)
    start = PHASE_START + timedelta(days=7 * weeks)
    return int(start.timestamp() * 1000), start


def page(kind, account, start_ms, rows_key, time_key, id_key, cap=50):
    """All rows since start_ms, paging forward by time and de-duplicating by id."""
    seen, rows, cursor = set(), [], start_ms
    for _ in range(cap):
        d = q(kind, accountId=account, startTime=cursor, limit=1000)
        batch = d.get(rows_key) or []
        new = [r for r in batch if r[id_key] not in seen]
        for r in new:
            seen.add(r[id_key])
        rows += new
        if not d.get("truncated") and len(batch) < 1000:
            break
        last = max(int(r[time_key]) for r in batch)
        if not new or last <= cursor:
            break
        cursor = last
    return rows


def today_orders(account, start_ms=None):
    """(accepted new orders, rejected) since the day start, as the exchange recorded them."""
    start_ms = start_ms or day_start_ms()[0]
    orders = page("orderHistory", account, start_ms, "orders", "updatedTimeMs", "orderId")
    created = [o for o in orders if int(o.get("createdTimeMs", 0)) >= start_ms]
    rejected = sum(1 for o in created if str(o.get("status")) == "Rejected" or int(o.get("rejectCode") or 0))
    seen = {str(x["orderId"]) for x in created}
    live = q("userOrders", accountId=account, marketDeployerId=1).get("orders") or []
    extra = sum(1 for o in live if int(o.get("timestamp", 0) or 0) >= start_ms and str(o.get("id")) not in seen)
    return len(created) - rejected + extra, rejected


def fills_since(account, start_ms):
    """(fill rows, notional USDC) since start_ms."""
    fills = page("userFills", account, start_ms, "fills", "timeMs", "execId")
    fills = [f for f in fills if int(f["timeMs"]) >= start_ms]
    return fills, sum(int(f["notional"]) for f in fills) / 1e6


def role_notional(account, start_ms):
    """(maker, taker) notional USDC from own fills since start_ms."""
    fills = fills_since(account, start_ms)[0]
    maker = sum(int(f["notional"]) for f in fills if f.get("sideRole") == "Maker") / 1e6
    taker = sum(int(f["notional"]) for f in fills if f.get("sideRole") == "Taker") / 1e6
    return maker, taker


def week_volume(owner, account):
    """Volume this survival week: the larger of own fills and arenaScore.

    arenaScore can lag by hours (its view.asOfTime freezes), so own fills are
    the live figure; the score is kept only in case it counts more.
    """
    fills = fills_since(account, week_start_ms()[0])[1]
    try:
        s = q("arenaScore", campaignId=CAMPAIGN, phase="formal", user=owner)
        score = float(s["survival"]["qualifiedVolume"]["value"])
    except Exception:
        return fills, "fills"
    return (fills, "fills") if fills >= score else (score, "score")
