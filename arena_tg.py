"""Telegram status bot for the Upside Arena market maker.

Reply to /arena (only from the allowed chat) with equity, PnL, HP, today's new
orders against the 2,000 active-day target, today's fills and survival checks.
Read-only: it never places, cancels or signs anything.

Files (mode 0600, never commit):
  ~/.private/telegram.token   bot token from @BotFather, one line
  ~/.private/telegram.chat    your chat id, one line (get it with --whoami)
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from arena_stats import (VN, DAY_TARGET, WEEK_VOLUME, CAMPAIGN, q, day_start_ms,  # noqa: E402
                         today_orders, fills_since)
from arena_api import Wire  # noqa: E402
from arena_trade import profile, authority  # noqa: E402
from argparse import Namespace  # noqa: E402


def read_secret(path):
    p = Path(path).expanduser()
    mode = p.stat().st_mode & 0o777
    if mode & 0o077:
        sys.exit(f"{p} must be mode 0600 (is {oct(mode)})")
    return p.read_text().strip()


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, timeout=60, **params):
        data = urllib.parse.urlencode(params).encode()
        with urllib.request.urlopen(self.base + method, data=data, timeout=timeout) as r:
            body = json.load(r)
        if not body.get("ok"):
            raise RuntimeError(f"telegram {method}: {body.get('description')}")
        return body["result"]


def report(owner, account, name):
    start_ms, start = day_start_ms()
    running = subprocess.run(["pgrep", "-f", "arena_mm.py"], capture_output=True).returncode == 0
    acct = q("userAccount", accountId=account, marketDeployerId=1)
    equity = int(acct["crossEquity"]) / 1e6
    pos_txt = []
    for p in acct.get("positions") or []:
        size = int(p["size"]) / 1e4
        side = "long" if p.get("isLongPosition", True) else "short"
        pos_txt.append(f"{size:g} BTC {side}" if p.get("contractId") == 1 else f"contract {p['contractId']}: {size:g} {side}")
    score = q("arenaScore", campaignId=CAMPAIGN, phase="formal", user=owner)
    status = q("arenaStatus", campaignId=CAMPAIGN, phase="formal", user=owner)
    try:
        hp = float(q("rateLimitStatus", user=owner)["quota"])
    except Exception:
        hp = float(status["hp"]["quota"])
    st, surv = score["stats"], score["survival"]

    new_orders, rejected = today_orders(account, start_ms)
    fills, fill_notional = fills_since(account, start_ms)

    pct = new_orders * 100 / DAY_TARGET
    mark = "✅ đủ 2.000" if new_orders >= DAY_TARGET else "⏳ chưa đủ"
    ok = lambda c: "✅" if c.get("state") == "pass" else "❌"
    now = datetime.now(VN).strftime("%H:%M %d/%m")
    return "\n".join([
        "🤖 Arena",
        f"{'🟢 ĐANG CHẠY' if running else '🔴 BOT ĐANG DỪNG'} · {now}",
        f"👤 {name} · tk {account}",
        "",
        "💰 TÀI SẢN",
        f"  {equity:,.2f} USDC",
        f"  Lời/lỗ: {float(st['pnl']):+,.2f}",
        f"  Vị thế: {', '.join(pos_txt) or 'không có'}",
        "",
        "❤️ HP",
        f"  {hp:,.0f}",
        f"  Rơi về 0: {status.get('downs', st.get('downs'))} lần",
        "",
        f"📨 LỆNH MỚI HÔM NAY (từ {start.strftime('%H:%M %d/%m')})",
        f"  {new_orders:,} / {DAY_TARGET:,} ({pct:.0f}%)  {mark}",
        f"  Bị từ chối: {rejected}",
        "",
        "🤝 KHỚP HÔM NAY",
        f"  {len(fills)} lần · {fill_notional:,.0f} USDC",
        "",
        f"🏁 SURVIVAL (mốc ngày {surv.get('settlementPoint')})",
        f"  {ok(surv['activeDays'])} Ngày active: {surv['activeDays']['value']}/{surv['activeDays']['required']}",
        f"  {ok(surv['qualifiedVolume'])} Volume tuần: {float(surv['qualifiedVolume']['value']):,.0f} / {WEEK_VOLUME:,}",
        f"  {ok(surv['equity'])} Equity ≥ 50.000",
        f"  {ok(surv['hpPositive'])} HP > 0",
        f"  Maker ratio: {float(st['makerRatio']) * 100:.0f}%",
    ])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="maxtran")
    ap.add_argument("--token-file", default="~/.private/telegram.token")
    ap.add_argument("--chat-file", default="~/.private/telegram.chat")
    ap.add_argument("--whoami", action="store_true", help="print chat ids that messaged the bot, then exit")
    ap.add_argument("--once", action="store_true", help="print one report to stdout and exit")
    a = ap.parse_args()

    vault, owner, agent = profile(Namespace(name=a.name, env="dev", state_dir=None))
    account = str(authority(Wire("dev"), owner, agent)[0])
    display = q("arenaRegistration", campaignId=CAMPAIGN, phase="formal", user=owner).get("registration", {}).get("name", a.name)

    if a.once:
        print(report(owner, account, display))
        return

    tg = Telegram(read_secret(a.token_file))
    if a.whoami:
        for u in tg.call("getUpdates", timeout=10):
            m = u.get("message") or {}
            c = m.get("chat") or {}
            print(c.get("id"), c.get("username") or c.get("title"), repr(m.get("text")))
        return

    allowed = int(read_secret(a.chat_file))
    offset = None
    tg.call("setMyCommands", commands=json.dumps([{"command": "arena", "description": "Trạng thái Arena"}]))
    print("telegram bot ready", flush=True)
    while True:
        try:
            params = {"timeout": 50}
            if offset:
                params["offset"] = offset
            for u in tg.call("getUpdates", timeout=60, **params):
                offset = u["update_id"] + 1
                m = u.get("message") or {}
                if (m.get("chat") or {}).get("id") != allowed:
                    continue
                if (m.get("text") or "").split("@")[0].strip() in ("/arena", "/start"):
                    try:
                        text = report(owner, account, display)
                    except Exception as e:
                        text = f"⚠️ Không đọc được dữ liệu: {e!r}"
                    tg.call("sendMessage", chat_id=allowed, text=text)
        except Exception as e:
            print("poll error:", repr(e), flush=True)
            time.sleep(10)


if __name__ == "__main__":
    main()
