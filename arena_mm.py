"""Upside Arena market-making bot (Dev, arena-s1).

Quotes post-only (ALO) bid/ask at the top of book on one contract, refreshes them
on a fixed pace so the account reaches the daily active-order requirement, and
keeps inventory, HP and equity inside hard limits. Signs with the page-issued
agent key stored (encrypted) in the launcher profile; never touches the main wallet.
"""

import argparse
import json
import logging
import os
import secrets
import signal
import sys
import time
from argparse import Namespace
from pathlib import Path

SKILLS = Path(os.environ.get("UPSIDE_SKILLS_DIR", Path.home() / "upside-arena"))
SCRIPTS = SKILLS / "skills/upside-arena/scripts"
sys.path.insert(0, str(SCRIPTS))

from arena_api import Wire, Rejected, GatewayError, now  # noqa: E402
from arena_trade import profile, authority, agent_signer, outcome  # noqa: E402
from arena_wallet import envelope  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import arena_stats  # noqa: E402

log = logging.getLogger("mm")
STOP = False


def _stop(*_):
    global STOP
    STOP = True


class Bot:
    def __init__(self, a):
        self.a = a
        ns = Namespace(name=a.name, env="dev", state_dir=None,
                       passphrase_file=a.passphrase_file, wallet_command=None)
        self.vault, self.owner, self.agent = profile(ns)
        self.account, self.valid_until = authority(Wire("dev"), self.owner, self.agent)
        self.signer = None if a.dry_run else agent_signer(ns, self.vault, self.agent)
        cfg = self.q("configs")
        c = next(x for x in cfg["contracts"] if x["name"] == a.contract)
        self.cid, self.md = c["contractId"], c["marketDeployerId"]
        self.qscale = 10 ** c["qtyScale"]
        self.pscale = 10 ** c["priceScale"]
        self.size = int(round(a.size * self.qscale))
        self.max_pos = int(round(a.max_position * self.qscale))
        self.taker_min = int(round(a.taker_min_pos * self.qscale))
        self.live = {}           # cloid -> {"side": "buy"/"sell", "px": int}
        self.sent_today = 0
        self.day = self._day()
        self.last_refresh = 0.0
        self.hp = None
        self.hp_at = 0.0
        self.goal_at = 0.0
        self.taker_at = 0.0       # last taker order time
        self.roles_at = 0.0
        self.maker_n = self.taker_n = 0.0   # week notional by role, from own fills
        log.info("start account=%s owner=%s agent=%s contract=%s(id %s) size=%s maxpos=%s dry=%s",
                 self.account, self.owner, self.agent, a.contract, self.cid, a.size, a.max_position, a.dry_run)

    # ---------- io ----------
    def q(self, kind, **f):
        return Wire("dev").query(kind, **f)

    def send(self, action):
        if self.a.dry_run:
            log.info("DRY %s", json.dumps(action))
            return {"state": "dry"}
        w = Wire("dev")
        with self.vault.lock():
            nonce = self.vault.reserve_nonce(self.signer.address, now())
        req = envelope(self.signer, action, nonce, end=w.end)
        req["sync"] = True
        code, body = w.call("exchange", req)
        return outcome(code, body, action["type"])

    @staticmethod
    def _day():
        # Competition days roll at 11:00 UTC+7 = 04:00 UTC.
        return int((time.time() - 4 * 3600) // 86400)

    # ---------- state ----------
    def book(self):
        d = self.q("l2Book", asset=str(self.cid))
        bids, asks = d["levels"]
        return int(bids[0]["px"]), int(asks[0]["px"])

    def account_state(self):
        d = self.q("userAccount", accountId=str(self.account), marketDeployerId=self.md)
        equity = int(d["crossEquity"]) / 1e6
        pos = 0
        for p in d.get("positions") or []:
            if int(p.get("contractId", -1)) != self.cid:
                continue
            s = abs(int(p["size"]))
            # OneWay rows carry an unsigned size plus isLongPosition.
            if p.get("isLongPosition") is False or int(p["size"]) < 0:
                s = -s
            pos += s
        return equity, pos, d.get("positions")

    def open_orders(self):
        d = self.q("userOrders", accountId=str(self.account), marketDeployerId=self.md, contractId=self.cid)
        return d.get("orders") or []

    def read_hp(self):
        if time.time() - self.hp_at > 60:
            try:
                self.hp = float(self.q("rateLimitStatus", user=self.owner)["quota"])
                self.hp_at = time.time()
            except Exception as e:  # HP read is advisory
                log.warning("hp read failed: %r", e)
        return self.hp

    def goals_met(self):
        """True once today's accepted orders and this week's volume both reach their goals."""
        a = self.a
        if not (a.goal_orders or a.goal_volume) or time.time() - self.goal_at < a.goal_check:
            return False
        self.goal_at = time.time()
        try:
            orders, rej = arena_stats.today_orders(self.account)
            vol, src = arena_stats.week_volume(self.owner, self.account)
        except Exception as e:
            log.warning("goal check failed: %r", e)
            return False
        log.info("goals: orders today %d/%d (rejected %d), week volume %.0f/%.0f (%s)",
                 orders, a.goal_orders, rej, vol, a.goal_volume, src)
        return orders >= a.goal_orders and vol >= a.goal_volume

    def taker_share(self):
        """Taker fraction of this week's traded notional, refreshed every 60 s."""
        if time.time() - self.roles_at > 60:
            try:
                self.maker_n, self.taker_n = arena_stats.role_notional(
                    self.account, arena_stats.week_start_ms()[0])
                self.roles_at = time.time()
            except Exception as e:
                log.warning("role read failed: %r", e)
                return None
        total = self.maker_n + self.taker_n
        return self.taker_n / total if total else None

    def taker_reduce(self, pos, bid, ask):
        """Reduce inventory with one reduce-only IOC that takes the best opposite quote.

        Runs only when inventory is at least --taker-min-pos, the cooldown has passed
        and the week's taker share is below --taker-share (maker share stays above
        1 - taker-share). Own resting orders on the side being hit are cancelled
        first so the IOC can never trade against them.
        """
        a = self.a
        if a.taker_share <= 0 or abs(pos) < self.taker_min:
            return
        if time.time() - self.taker_at < a.taker_cooldown:
            return
        share = self.taker_share()
        if share is None or share >= a.taker_share:
            return
        buy = pos < 0
        hit = "sell" if buy else "buy"
        own = [c for c, o in self.live.items() if o["side"] == hit]
        if own:
            self.cancel(own)
        px = ask if buy else bid
        qty = min(self.size, abs(pos))
        c = str(secrets.randbelow(1 << 62) + 1)
        r = self.send({"type": "order", "grouping": "na", "orders": [{
            "a": self.cid, "b": buy, "p": str(px), "s": str(qty), "r": True,
            "t": {"limit": {"tif": "Ioc"}}, "c": c}]})
        self.taker_at = time.time()
        self.sent_today += 1
        self.roles_at = 0.0
        st = (r.get("statuses") or [r.get("status")])[0] if r.get("state") != "dry" else "dry"
        log.info("taker %s %s @ %s (pos %s, week taker share %.1f%%) -> %s",
                 "buy" if buy else "sell", qty / self.qscale, px, pos / self.qscale,
                 share * 100, json.dumps(st)[:200])

    # ---------- actions ----------
    def cancel(self, cloids):
        if not cloids:
            return
        r = self.send({"type": "cancelByCloid", "cancels": [{"a": self.cid, "cloid": c} for c in cloids]})
        log.info("cancel %d -> %s", len(cloids), r.get("state"))
        for c in cloids:
            self.live.pop(c, None)

    def place(self, legs):
        if not legs:
            return
        orders = []
        for side, px in legs:
            c = str(secrets.randbelow(1 << 62) + 1)
            orders.append({"a": self.cid, "b": side == "buy", "p": str(px), "s": str(self.size),
                           "r": False, "t": {"limit": {"tif": "Alo"}}, "c": c})
        r = self.send({"type": "order", "orders": orders, "grouping": "na"})
        statuses = r.get("statuses") or ([r.get("status")] if r.get("status") is not None else [])
        ok = 0
        for o, st in zip(orders, statuses or [None] * len(orders)):
            if isinstance(st, dict) and "resting" in st:
                self.live[o["c"]] = {"side": "buy" if o["b"] else "sell", "px": int(o["p"])}
                ok += 1
            elif isinstance(st, dict) and "filled" in st:
                ok += 1
        if r.get("state") == "dry":
            ok = len(orders)
        self.sent_today += len(orders)
        log.info("place %s -> %s resting/filled=%d raw=%s",
                 [(s, p) for s, p in legs], r.get("state"), ok, json.dumps(statuses)[:300])

    # ---------- loop ----------
    def step(self):
        if self._day() != self.day:
            log.info("day rollover: sent %d new orders", self.sent_today)
            self.day, self.sent_today = self._day(), 0

        equity, pos, raw_pos = self.account_state()
        if equity < self.a.min_equity:
            log.error("equity %.2f < %.2f: cancelling and stopping", equity, self.a.min_equity)
            self.cancel(list(self.live))
            return False

        hp = self.read_hp()
        bid, ask = self.book()

        # Sync local view with the exchange: drop cloids no longer resting.
        resting = {str(o.get("clientOrderId")) for o in self.open_orders()}
        for c in [c for c in self.live if c not in resting]:
            self.live.pop(c, None)

        # Inventory skew: the side that would add to the position backs off
        # skew ticks per order-size of inventory, so fills lean toward flat.
        lots = pos / self.size if self.size else 0
        back = int(round(abs(lots) * self.a.skew))
        sides = []
        if pos < self.max_pos:
            sides.append("buy")
        if pos > -self.max_pos:
            sides.append("sell")
        want = []
        for k in range(self.a.levels):
            for s in sides:
                if s == "buy":
                    want.append(("buy", bid - (back if pos > 0 else 0) - k * self.a.level_gap))
                else:
                    want.append(("sell", ask + (back if pos < 0 else 0) + k * self.a.level_gap))
        want_set = set(want)

        hp_low = hp is not None and hp < self.a.min_hp
        if not hp_low:
            self.taker_reduce(pos, bid, ask)
        due = time.time() - self.last_refresh >= self.a.refresh
        stale = [c for c, o in self.live.items() if (o["side"], o["px"]) not in want_set]
        # Price-driven re-quotes are rate limited so HP is not burned on every tick.
        if hp_low or time.time() - self.last_refresh < self.a.requote:
            stale = [c for c in stale if self.live[c]["side"] not in sides]
        if hp_low:
            log.warning("HP low (%s): holding quotes", hp)
        elif due:
            stale = list(self.live)

        if stale:
            self.cancel(stale)
        have = {(o["side"], o["px"]) for o in self.live.values()}
        missing = [w for w in want if w not in have]
        if hp_low and not due:
            missing = []
        if missing:
            self.place(missing)
            self.last_refresh = time.time()

        log.info("bid=%s ask=%s pos=%s eq=%.2f hp=%s live=%d sent_today=%d",
                 bid, ask, pos / self.qscale, equity, hp, len(self.live), self.sent_today)
        if raw_pos and not getattr(self, "_pos_logged", False):
            log.info("raw positions: %s", json.dumps(raw_pos)[:500])
            self._pos_logged = True
        return True

    def run(self):
        n = 0
        while not STOP:
            try:
                if not self.step():
                    break
            except (Rejected, GatewayError) as e:
                log.warning("gateway: %r", e)
                time.sleep(5)
            except Exception as e:
                log.exception("unexpected: %r", e)
                time.sleep(10)
            n += 1
            if self.goals_met():
                log.info("goals reached")
                break
            if self.a.stop_at and time.strftime("%H:%M") >= self.a.stop_at:
                log.info("stop-at %s reached", self.a.stop_at)
                break
            if self.a.max_cycles and n >= self.a.max_cycles:
                break
            time.sleep(self.a.interval)
        log.info("stopping: cancelling %d live orders", len(self.live))
        try:
            self.cancel(list(self.live))
        except Exception as e:
            log.error("final cancel failed: %r", e)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--name", default="maxtran")
    p.add_argument("--passphrase-file", default=str(Path.home() / ".private/arena.pass"))
    p.add_argument("--contract", default="BTC-USDC")
    p.add_argument("--size", type=float, default=0.02, help="order size in base units")
    p.add_argument("--max-position", type=float, default=0.3, help="absolute inventory cap in base units")
    p.add_argument("--min-equity", type=float, default=90000, help="stop and cancel below this equity (USDC)")
    p.add_argument("--min-hp", type=float, default=1500, help="stop refreshing quotes below this HP")
    p.add_argument("--refresh", type=float, default=50, help="seconds between forced re-quotes (2 new orders each)")
    p.add_argument("--skew", type=float, default=3, help="ticks to back off per order-size of inventory")
    p.add_argument("--requote", type=float, default=20, help="min seconds between price-driven re-quotes")
    p.add_argument("--interval", type=float, default=5, help="seconds between loop steps")
    p.add_argument("--levels", type=int, default=1, help="price levels quoted per side")
    p.add_argument("--level-gap", type=int, default=2, help="ticks between quoted levels")
    p.add_argument("--stop-at", default="", help="local HH:MM to stop (cancels resting orders)")
    p.add_argument("--taker-share", type=float, default=0,
                   help="max taker fraction of week notional for reduce-only IOC (0 = maker only; 0.35 keeps maker >= 65%%)")
    p.add_argument("--taker-min-pos", type=float, default=0.04, help="inventory (base units) before a taker reduce")
    p.add_argument("--taker-cooldown", type=float, default=15, help="min seconds between taker orders")
    p.add_argument("--goal-orders", type=int, default=0, help="stop once today's accepted new orders reach this")
    p.add_argument("--goal-volume", type=float, default=0, help="...and this week's qualifying volume (USDC) reaches this")
    p.add_argument("--until-done", action="store_true", help="shortcut: --goal-orders 3000 --goal-volume 500000 (3,000 leaves margin over the 2,000 rule)")
    p.add_argument("--goal-check", type=float, default=120, help="seconds between goal checks")
    p.add_argument("--max-cycles", type=int, default=0)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--log", default=str(Path.home() / "arena-bot/logs/mm.log"))
    a = p.parse_args()
    if a.until_done:
        a.goal_orders = a.goal_orders or 3000
        a.goal_volume = a.goal_volume or arena_stats.WEEK_VOLUME
    Path(a.log).parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(a.log), logging.StreamHandler()])
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    Bot(a).run()


if __name__ == "__main__":
    main()
