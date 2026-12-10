"""Telegram slash commands parse, filter and format without touching the API.

Covers the listener core and /volume:
  1. only slash commands parse; /cmd@Bot works,
  2. only TELEGRAM_CHAT_ID is answered,
  3. /volume shows the rounded volume, next line, snapshot time and age,
  4. unknown or broken commands answer instead of going silent.

Usage:  python tests/test_commands.py
Exit 0 = pass, Exit 1 = fail
"""

import json
import os
import sys
import time
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "bot"))

ok = True


def check(label, good, detail=""):
    global ok
    ok = ok and good
    print("%-6s %s%s" % ("PASS" if good else "FAIL", label,
                         (" -> " + detail) if detail else ""))


try:
    import commands
    import monitor
except Exception as e:
    print("FAIL cannot import commands:", repr(e))
    sys.exit(1)

commands.SRC = monitor

check("plain text is ignored", commands.parse("hello") == (None, ""))
check("a slash command parses", commands.parse("/volume") == ("volume", ""))
check("usdc-mode parses to the menu name",
      commands.parse("/usdc-mode") == ("usdcmode", ""))
check("usdc-mode is in the command menu",
      any(c["command"] == "usdcmode" for c in commands.command_menu()))
check("a bot suffix parses", commands.parse("/volume@PolyBot") == ("volume", ""))
check("arguments are kept", commands.parse("/chase ARB") == ("chase", "ARB"))
check("a bare slash is ignored", commands.parse("/") == (None, ""))

old_chat = os.environ.get("TELEGRAM_CHAT_ID")
os.environ["TELEGRAM_CHAT_ID"] = "424242"
check("other chats are ignored", not commands._allowed({"chat": {"id": 7}}))
check("the configured chat is answered",
      commands._allowed({"chat": {"id": 424242}}))
if old_chat is None:
    os.environ.pop("TELEGRAM_CHAT_ID", None)
else:
    os.environ["TELEGRAM_CHAT_ID"] = old_chat

check("an unknown command points at help",
      commands.reply("nope") == "unknown command | /help")


def boom():
    raise RuntimeError("bad")


commands.COMMANDS["boom"] = ("/boom", boom)
check("a broken handler answers instead of going silent",
      commands.reply("boom") == "command failed: bad")
del commands.COMMANDS["boom"]

check("stop is in the command menu",
      any(c["command"] == "stop" for c in commands.command_menu()))
commands.STOP_REQUESTED = False
check("stop requests a halt", "STOP REQUESTED" in commands.reply("stop")
      and commands.STOP_REQUESTED)
check("start clears the halt", "RESUME REQUESTED" in commands.reply("start")
      and not commands.STOP_REQUESTED)

old_src = commands.SRC
from tempfile import TemporaryDirectory

class StopSrc:
    def __init__(self, path):
        self.path = path

    def state_file(self, name):
        return os.path.join(self.path, name)


with TemporaryDirectory() as td:
    commands.SRC = StopSrc(td)
    commands.reply("stop")
    check("stop survives a process restart",
          os.path.isfile(os.path.join(td, "STOP")) and commands.STOP_REQUESTED)
    commands.STOP_REQUESTED = False
    commands.reply("start")
    check("start clears the persisted stop",
          not os.path.isfile(os.path.join(td, "STOP")) and not commands.STOP_REQUESTED)
    with open(os.path.join(td, "STOP"), "w", encoding="utf-8") as f:
        f.write(str(int(time.time() - 25 * 3600)))
    check("a stop from two days ago expires", commands.stop_expired())
    commands.reply("stop")
    check("a fresh stop still holds", not commands.stop_expired())
    commands.reply("usdcmode")
    check("usdc mode turns on and persists",
          commands.USDC_MODE and os.path.isfile(os.path.join(td, "USDC_MODE")))
    commands.reply("usdcmode")
    check("usdc mode toggles off and clears its file",
          not commands.USDC_MODE
          and not os.path.isfile(os.path.join(td, "USDC_MODE")))
    with open(os.path.join(td, "USDC_MODE"), "w", encoding="utf-8") as f:
        f.write(str(int(time.time() - 25 * 3600)))
    check("an old usdc mode expires", commands.usdc_mode_expired())
    commands.clear_usdc_mode()
commands.SRC = old_src

check("a fresh loop is ok", commands.health(3) == "ok")
check("a minute late is slow", commands.health(60) == "slow")
check("five minutes late is stuck", commands.health(300) == "stuck")
check("seconds render as seconds", commands.age_text(45) == "45s")
check("minutes render as minutes", commands.age_text(125) == "2m")
check("hours keep the minutes", commands.age_text(7500) == "2h05m")

commands.VOLUME.update(
    vol=Decimal("8308872.438155897150394647"),
    next=None, tier=4,
    as_of=datetime(2026, 11, 14, 7, 0, tzinfo=timezone.utc),
    checked_at=time.time() - 125)
text = commands.reply("volume")
lines = text.splitlines()
check("volume replies in three lines", len(lines) == 3, str(len(lines)))
check("volume rounds to the nearest 10k", "8,310,000.00" in lines[1], lines[1])
check("the next milestone sits above the rounded volume",
      "next 8,320,000" in lines[1], lines[1])
check("the api snapshot time is shown", "API 07:00 UTC" in lines[2], lines[2])
check("the reading age is shown", "checked 2m ago" in lines[2], lines[2])
check("the vip tier is shown", "tier 4" in lines[2], lines[2])

commands.VOLUME.clear()
check("an unread volume says so",
      "no volume reading yet" in commands.reply("volume"))

class Quality:
    def __init__(self, status, hours):
        self.status = status
        self.incomplete_hours = hours


commands.VOLUME.update(
    vol=Decimal("8308872.438155897150394647"),
    next=None, tier=4,
    as_of=None,
    checked_at=time.time() - 60,
    quality=Quality("incomplete_history", 1))
text = commands.reply("volume")
check("a suppressed volume reading shows its stale quality",
      "quality: incomplete_history (1h missing)" in text, text)
commands.VOLUME.clear()
commands.VOLUME.update(
    vol=Decimal("8308872.438155897150394647"),
    next=None, tier=4,
    as_of=None,
    checked_at=time.time() - 60,
    quality=Quality("complete", 0))
complete = commands.reply("volume")
check("a complete reading does not nag",
      "quality:" not in complete, complete)
commands.VOLUME.clear()

monitor.CHURN.clear()
check("an empty index says so", "no book data yet" in commands.reply("vol"))
now = time.time()
monitor.CHURN["CHOP-USDT"] = {"bid": Decimal("1"), "ask": Decimal("2"),
                              "events": deque(now - i for i in range(1, 7))}
monitor.CHURN["CALM-USDT"] = {"bid": Decimal("1"), "ask": Decimal("2"),
                              "events": deque([now - 30])}
text = commands.reply("vol")
lines = text.splitlines()
check("vol lists the calmest first", lines[1].startswith("CALM-USDT"), lines[1])
check("vol puts the choppy pair after", lines[2].startswith("CHOP-USDT"), lines[2])
check("vol marks the shortlist", "| shortlist" in lines[1], lines[1])
check("vol names the window", "last 10m" in lines[-1], lines[-1])
monitor.CHURN.clear()

monitor.CHASE_SCORES.clear()
monitor.CHASE_SCORES["ARB-USDT"] = (2.0, time.time())
monitor.CHASE_SCORES["BCH-USDT"] = (0.5, time.time())
text = commands.reply("chase")
lines = text.splitlines()
check("chase names the tracked and parked counts",
      lines[0] == "🎯 CHASE | 2 tracked | 1 parked", lines[0])
check("chase sorts the hottest pair first",
      lines[1].startswith("ARB-USDT 2.00 | parked "), lines[1])
check("a clear pair says clear", "BCH-USDT 0.50 | clear" in text)
monitor.CHASE_SCORES.clear()
check("an empty chase board says so", "no chase events" in commands.reply("chase"))

scores = {"ARB-USDT": (2.0, time.time())}
monitor.CHASE_SCORES = scores
old_score = monitor.chase_score
seen = {"n": 0}


def racing_score(sym, now):
    if seen["n"] == 0:
        scores["LATE-USDT"] = (1.0, now)
    seen["n"] += 1
    return old_score(sym, now)


monitor.chase_score = racing_score
text = commands.reply("chase")
check("a pair added mid-command does not break the list",
      "1 tracked" in text and "LATE-USDT" not in text, text.splitlines()[0])
monitor.chase_score = old_score
monitor.CHASE_SCORES = {}

commands.RUNTIME.clear()
check("status without a tick says so",
      "no loop tick yet" in commands.reply("status"))

old_rest = monitor.rest_open_orders
monitor.rest_open_orders = lambda: {"orders": [
    {"clientOrderId": "gap1-abc"}, {"clientOrderId": "other"}]}
now = time.time()
commands.RUNTIME.update(tick=now - 5, started=now - 3600,
                        state="selling", symbol="BONK-USDT",
                        qty=Decimal("844856342"),
                        last_cycle=now - 120, last_fill=now - 300)
text = commands.reply("status")
lines = text.splitlines()
check("status shows a fresh heartbeat",
      "heartbeat 5s ago | ok" in lines[1], lines[1])
check("status shows uptime", "uptime 1h00m" in lines[1], lines[1])
check("status shows the held pair and qty",
      "state selling BONK-USDT 844,856,342" in lines[2], lines[2])
check("status counts only our open orders", "open orders 1" in lines[2], lines[2])
check("status shows the last cycle and fill",
      "last cycle" in lines[3] and "last fill" in lines[3], lines[3])
commands.RUNTIME["tick"] = now - 400
check("a stale loop reads stuck",
      "| stuck |" in commands.reply("status").splitlines()[1])
monitor.rest_open_orders = old_rest
commands.RUNTIME.clear()


class Level:
    def __init__(self, price):
        self.price = price


class Book:
    def __init__(self, bid, ask):
        self.bids = [Level(bid)]
        self.asks = [Level(ask)]


old_rest = monitor.rest_balances
old_book = monitor.ws_book
monitor.rest_balances = lambda: [
    {"symbol": "USDT", "trading": "2198.23"},
    {"symbol": "BONK", "trading": "844856342"},
    {"symbol": "XRP", "trading": "10"}]
monitor.ws_book = lambda sym, max_age=15.0: (
    Book(Decimal("0.0000025"), Decimal("0.0000027"))
    if sym == "BONK-USDT" else None)
text = commands.reply("balance")
lines = text.splitlines()
check("balance shows usdt", "USDT 2,198.23" in lines[1], lines[1])
check("balance marks a held asset at mid",
      "BONK 844,856,342 @ 0.0000026 = 2,196.63" in text, text)
check("an unmarked asset says so", "XRP 10 | no mark" in text, text)
check("balance totals the marked assets",
      lines[-1] == "total 4,394.86 USDT | 1 unmarked", lines[-1])
monitor.rest_balances = lambda: (_ for _ in ()).throw(RuntimeError("down"))
check("a balance outage answers",
      "balance read failed" in commands.reply("balance"))
monitor.rest_balances = old_rest
monitor.ws_book = old_book

old_fees = monitor.FEES
monitor.FEES = {}
check("fees before the first refresh says so",
      "fees not loaded yet" in commands.reply("fees"))
monitor.FEES = {"BONK-USDT": (Decimal("0.04"), Decimal("0.09"))}
commands.VOLUME.update(tier=4)
text = commands.reply("fees")
lines = text.splitlines()
check("fees shows maker and taker",
      lines[1] == "maker 0.04% | taker 0.09% | tier 4", lines[1])
check("fees shows the gap floor and pair count",
      lines[2] == f"gap floor {monitor.GAP_MIN_PCT}% | 1 pairs", lines[2])
monitor.FEES = old_fees
commands.VOLUME.clear()

today = type("PnL", (), {
    "pnl_usd": Decimal("12.34"), "realized_pnl_usd": Decimal("10"),
    "fees_usd": Decimal("1.5"), "volume_usd": Decimal("500")})()
stats = type("Stats", (), {
    "trade_count": 7, "volume_usd": Decimal("4200"),
    "realized_pnl_usd": Decimal("9.5"), "return_pct": Decimal("1.25"),
    "max_drawdown_pct": Decimal("0.8")})()
old_pnl = dict(monitor.PNL)
monitor.PNL.clear()
monitor.PNL.update(today=today, stats=stats, at=time.time())
text = commands.reply("pnl")
check("pnl shows today's money line",
      "today 12.34 | realised 10.00 | fees 1.50 | vol 500.00" in text, text)
check("pnl shows the 7d stats",
      "7d 7 trades | vol 4,200.00 | realised 9.50" in text, text)
check("pnl shows return and drawdown",
      "return 1.25%" in text and "max dd 0.80%" in text, text)
monitor.PNL.clear()
monitor.PNL["error"] = "Pnl/Get refused"
check("an unread pnl says so", "unavailable: Pnl/Get refused" in commands.reply("pnl"))
monitor.PNL.clear()
monitor.PNL.update(old_pnl)

dust = type("Dust", (), {
    "asset_id": 3, "quantity": Decimal("0.0001"),
    "eligibility": "eligible", "usd_value": Decimal("2.5")})()
old_dust = dict(monitor.DUST)
old_assets = dict(monitor.ASSETS)
monitor.ASSETS.update({1: "USDT", 3: "BTC"})
monitor.DUST.clear()
monitor.DUST.update(rows=[dust], fee_bps=200, target=1, at=time.time(), denied=False)
text = commands.reply("dust")
check("dust lists the balance with its value and eligibility",
      "BTC 0.0001 | 2.50 | eligible" in text, text)
check("dust shows the eligibility count and fee",
      "1 balances | 1 eligible | fee 2.00% | target USDT" in text, text)
check("dust shows the sweep is on", "sweep on" in text, text)
monitor.DUST["denied"] = True
check("a missing scope is named", "CONVERT_DUST missing" in commands.reply("dust"))
monitor.DUST["rows"] = []
monitor.DUST["error"] = "Dust/ListBalances refused"
check("an unread dust list says so",
      "unavailable: Dust/ListBalances refused" in commands.reply("dust"))
monitor.DUST.clear()
monitor.DUST.update(old_dust)
monitor.ASSETS.clear()
monitor.ASSETS.update(old_assets)

alert = type("Alert", (), {
    "symbol": "BTC-USDT", "direction": "above", "price": Decimal("90000"),
    "armed": True, "status": "active", "alert_id": "al-1"})()
old_alerts = {k: v for k, v in monitor.ALERTS.items()}
monitor.ALERTS["rows"] = [alert]
monitor.ALERTS.pop("error", None)
text = commands.reply("alerts")
check("alerts lists the armed condition and id",
      "BTC-USDT above 90,000 | armed | al-1" in text, text)
monitor.ALERTS["rows"] = []
check("an empty alert list says so", "no active alerts" in commands.reply("alerts"))
monitor.ALERTS.clear()
monitor.ALERTS.update(old_alerts)
monitor.ALERTS.setdefault("seen", set())

commands.PENDING.clear()
check("alert queues for the loop thread",
      "ALERT QUEUED" in commands.reply("alert", "BTC above 90000")
      and commands.PENDING[-1] == ("alert", "BTC above 90000"))
check("unalert queues for the loop thread",
      "CANCEL QUEUED" in commands.reply("unalert", "al-1")
      and commands.PENDING[-1] == ("unalert", "al-1"))
check("unalert needs an id", commands.reply("unalert", "").startswith("usage:"))
commands.PENDING.clear()
check("alert commands are in the menu",
      {c["command"] for c in commands.command_menu()} >=
      {"alert", "unalert", "alerts", "pnl", "dust"})

text = commands.reply("help")
check("help lists every command",
      all(f"/{name}" in text for name in
          ("volume", "vol", "chase", "status", "balance", "fees", "help")), text)
check("help replies in header plus one line per command",
      len(text.splitlines()) == 1 + len(commands.COMMANDS),
      str(len(text.splitlines())))

menu = commands.command_menu()
check("the command menu lists every command",
      [c["command"] for c in menu] == sorted(commands.COMMANDS),
      "%d commands" % len(menu))
check("menu names are valid telegram commands",
      all(c["command"].replace("_", "").isalnum() and c["command"].islower()
          for c in menu), "names ok")
check("menu descriptions fit telegram's limits",
      all(3 <= len(c["description"]) <= 256 for c in menu), "lengths ok")

calls = []
old_api = commands._api
commands._api = lambda method, data=None: calls.append((method, data)) or {}
commands._publish_commands()
check("the menu is published with setMyCommands",
      calls and calls[0][0] == "setMyCommands", "%d call" % len(calls))
sent = json.loads(calls[0][1]["commands"])
check("the published menu carries every command",
      [c["command"] for c in sent] == [c["command"] for c in menu],
      "%d commands" % len(sent))
commands._api = old_api

print()
print("PASS: telegram commands answer on demand" if ok else "FAIL")
sys.exit(0 if ok else 1)

