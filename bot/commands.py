"""Telegram slash commands, answered on demand from cached bot state.

The listener runs in its own thread so it still replies when the trading loop
is busy or wedged. It answers only TELEGRAM_CHAT_ID; silence means the bot
process or host is gone. Commands never place orders.
"""

import inspect
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from decimal import Decimal

VOLUME = {}
RUNTIME = {}
SRC = None
COMMANDS = {}
PENDING = []
STOP_REQUESTED = False
STOP_EXPIRE_HOURS = float(os.environ.get("STOP_EXPIRE_HOURS", "24"))


def clear_stop():
    global STOP_REQUESTED
    STOP_REQUESTED = False
    try:
        os.remove(SRC.state_file("STOP"))
    except (OSError, AttributeError):
        pass


def stop_expired():
    try:
        with open(SRC.state_file("STOP"), encoding="utf-8") as f:
            stamp = float(f.read().strip())
        return time.time() - stamp > STOP_EXPIRE_HOURS * 3600
    except (OSError, ValueError, TypeError, AttributeError):
        return False

_started = False
_offset = None


def command(name, usage):
    """Register a handler; each handler returns the reply text."""
    def register(fn):
        COMMANDS[name] = (usage, fn)
        return fn
    return register


def age_text(seconds):
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def health(age):
    """Loop freshness for /status: a minute late is slow, five is stuck."""
    if age < 60:
        return "ok"
    if age < 300:
        return "slow"
    return "stuck"


def parse(text):
    """'/volume@Bot now' -> ('volume', 'now'); anything else -> (None, '')."""
    if not text or not text.startswith("/"):
        return None, ""
    head, _, rest = text.partition(" ")
    name = head[1:].split("@", 1)[0].lower()
    if name == "usdc-mode":
        name = "usdcmode"
    if not name:
        return None, ""
    return name, rest.strip()


def reply(name, arg=""):
    item = COMMANDS.get(name)
    if item is None:
        return "unknown command" + (" | /help" if "help" in COMMANDS else "")
    try:
        fn = item[1]
        return fn(arg) if inspect.signature(fn).parameters else fn()
    except Exception as e:
        print("command failed:", name, repr(e), flush=True)
        return f"command failed: {e}"


@command("volume", "/volume - VIP 30d volume, next milestone, reading age")
def volume():
    v = VOLUME
    quality = v.get("quality")
    want_quality = (quality is not None
                    and getattr(quality, "status", "") != "complete")
    if not v.get("vol"):
        age = age_text(time.time() - v["checked_at"]) if v.get("checked_at") else "?"
        return "📊 VIP VOLUME\n" + (
            f"quality {quality.status} ({getattr(quality, 'incomplete_hours', '?')}h "
            f"missing) | checked {age} ago"
            if want_quality else "no volume reading yet")
    age = age_text(time.time() - v["checked_at"]) if v.get("checked_at") else "?"
    as_of = v.get("as_of")
    stamp = as_of.strftime("%H:%M UTC") if hasattr(as_of, "strftime") else "?"
    tail = f"API {stamp} | checked {age} ago"
    if v.get("tier") is not None:
        tail += f" | tier {v['tier']}"
    lines = [
        "📊 VIP VOLUME",
        f"30d settled {SRC.vol_money(v['vol'])} USDT | "
        f"next {SRC.vol_next(v['vol'], v.get('next')):,}",
        tail,
    ]
    if want_quality:
        hours = getattr(quality, "incomplete_hours", None)
        tail2 = f"quality: {quality.status}"
        if hours:
            tail2 += f" ({hours}h missing)"
        lines.append(tail2)
    return "\n".join(lines)


@command("vol", "/vol - volatility index per pair, calmest first")
def vol():
    now = time.time()
    rows = []
    for sym in list(SRC.CHURN):
        rows.append((SRC.churn(sym, now), sym))
    if not rows:
        return "🌬️ INDEX\nno book data yet"
    rows.sort()
    calm = set(sym for _, sym in rows[:SRC.CHURN_SHORTLIST])
    lines = ["🌬️ INDEX | calmest first"]
    lines.extend(f"{sym} {c:.1f}/min" + (" | shortlist" if sym in calm else "")
                 for c, sym in rows)
    lines.append(f"{len(rows)} tracked | last {SRC.CHURN_WINDOW / 60:.0f}m")
    return "\n".join(lines)


@command("chase", "/chase - every tracked chase score and park cooldown")
def chase():
    now = time.time()
    rows = []
    for sym in list(SRC.CHASE_SCORES):
        score = SRC.chase_score(sym, now)
        if score <= 0:
            continue
        left = SRC.chase_cooldown(sym, now)
        rows.append((score, sym, f"parked {age_text(left)}" if left > 0 else "clear"))
    rows.sort(reverse=True)
    parked = sum(1 for _, _, label in rows if label.startswith("parked"))
    head = f"🎯 CHASE | {len(rows)} tracked | {parked} parked"
    if not rows:
        return head + "\nno chase events"
    return "\n".join([head] + [f"{sym} {score:.2f} | {label}"
                               for score, sym, label in rows])


@command("status", "/status - heartbeat, state, open orders, last cycle")
def status():
    now = time.time()
    tick = RUNTIME.get("tick")
    if not tick:
        return "💓 STATUS\nno loop tick yet"
    age = max(0.0, now - tick)
    lines = [
        "💓 STATUS",
        f"heartbeat {age_text(age)} ago | {health(age)} | "
        f"uptime {age_text(now - RUNTIME.get('started', now))}",
    ]
    state = RUNTIME.get("state") or "?"
    sym = RUNTIME.get("symbol")
    qty = RUNTIME.get("qty")
    where = state + (f" {sym}" if sym else "")
    if qty:
        where += f" {SRC.num(qty)}"
    try:
        orders = len([o for o in SRC.rest_open_orders().get("orders", [])
                      if str(o.get("clientOrderId", "")).startswith("gap1-")])
        open_txt = str(orders)
    except Exception as e:
        print("status order read failed:", repr(e), flush=True)
        open_txt = "?"
    lines.append(f"state {where} | open orders {open_txt}")

    def stamp(t):
        if not t:
            return "none"
        return (f"{time.strftime('%H:%M UTC', time.gmtime(t))} "
                f"({age_text(now - t)} ago)")

    lines.append(f"last cycle {stamp(RUNTIME.get('last_cycle'))} | "
                 f"last fill {stamp(RUNTIME.get('last_fill'))}")
    return "\n".join(lines)


@command("balance", "/balance - USDT and every held asset marked at mid")
def balance():
    try:
        rows = SRC.rest_balances()
    except Exception as e:
        return f"💰 BALANCE\nbalance read failed: {e}"
    quote = SRC.QUOTE
    usdt = Decimal(0)
    held = []
    for row in rows:
        sym = row.get("symbol")
        amt = Decimal(row.get("trading") or 0)
        if amt <= 0:
            continue
        if sym == quote:
            usdt = amt
            continue
        pair = sym + "-" + quote
        bk = SRC.ws_book(pair, 15.0)
        mid = None
        if bk is not None and bk.bids and bk.asks:
            mid = (SRC.pdec(bk.bids[0].price) + SRC.pdec(bk.asks[0].price)) / 2
        held.append((sym, amt, mid))
    lines = ["💰 BALANCE", f"{quote} {SRC.money(usdt)}"]
    total, unmarked = usdt, 0
    for sym, amt, mid in held:
        if mid is None:
            lines.append(f"{sym} {SRC.num(amt)} | no mark")
            unmarked += 1
        else:
            value = amt * mid
            total += value
            lines.append(f"{sym} {SRC.num(amt)} @ {SRC.num(mid)} = "
                         f"{SRC.money(value)}")
    tail = f"total {SRC.money(total)} {quote}"
    if unmarked:
        tail += f" | {unmarked} unmarked"
    lines.append(tail)
    return "\n".join(lines)


@command("fees", "/fees - maker/taker, gap floor, pair count, VIP tier")
def fees():
    if not SRC.FEES:
        return "💱 FEES\nfees not loaded yet"
    maker, taker = next(iter(SRC.FEES.values()))
    head = f"maker {maker}% | taker {taker}%"
    if VOLUME.get("tier") is not None:
        head += f" | tier {VOLUME['tier']}"
    return "\n".join([
        "💱 FEES",
        head,
        f"gap floor {SRC.GAP_MIN_PCT}% | {len(SRC.FEES)} pairs",
    ])


@command("stop", "/stop - halt trading, cancel orders, trade manually")
def stop():
    global STOP_REQUESTED
    STOP_REQUESTED = True
    try:
        with open(SRC.state_file("STOP"), "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    except (OSError, AttributeError) as e:
        print("stop state write failed:", repr(e), flush=True)
    return "🛑 STOP REQUESTED | trading halts within 2s, orders cancelled"


@command("start", "/start - resume trading after /stop")
def start():
    clear_stop()
    return "▶️ RESUME REQUESTED | trading resumes within 2s"


@command("usdcmode", "/usdc-mode - toggle USDC-only join bid/ask mode")
def usdc_mode_cmd():
    global USDC_MODE
    if USDC_MODE:
        clear_usdc_mode()
        SRC.USDC_MODE = False
        RUNTIME.update(state="idle")
        return "🟢 USDC MODE OFF | all pairs available again"
    USDC_MODE = True
    SRC.USDC_MODE = True
    RUNTIME.update(state="idle")
    try:
        with open(SRC.state_file("USDC_MODE"), "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    except (OSError, AttributeError) as e:
        print("usdc mode state write failed:", repr(e), flush=True)
    return "🟢 USDC MODE ON | full balance | buy at best bid, sell at best ask | x3 timeout"


@command("pnl", "/pnl - today and 7d realised P&L, fees and drawdown")
def pnl():
    p = SRC.PNL
    if p.get("error") and not p.get("today"):
        return f"📈 P&L\nunavailable: {p['error']}"
    today, stats = p.get("today"), p.get("stats")
    lines = ["📈 P&L"]
    if today is not None:
        value = today.pnl_usd if today.pnl_usd is not None else today.realized_pnl_usd
        lines.append(f"today {SRC.money(value)} | realised "
                     f"{SRC.money(today.realized_pnl_usd)} | fees "
                     f"{SRC.money(today.fees_usd)} | vol "
                     f"{SRC.money(today.volume_usd)}")
    if stats is not None:
        line = (f"7d {stats.trade_count} trades | vol "
                f"{SRC.money(stats.volume_usd)} | realised "
                f"{SRC.money(stats.realized_pnl_usd)}")
        if stats.return_pct is not None:
            line += f" | return {stats.return_pct:.2f}%"
        if stats.max_drawdown_pct is not None:
            line += f" | max dd {stats.max_drawdown_pct:.2f}%"
        lines.append(line)
    if p.get("at"):
        lines.append(f"read {age_text(time.time() - p['at'])} ago")
    return "\n".join(lines)


@command("dust", "/dust - balances too small to adopt, and the sweep target")
def dust():
    d = SRC.DUST
    if d.get("error") and not d.get("rows"):
        return f"🧹 DUST\nunavailable: {d['error']}"
    lines = ["🧹 DUST"]
    eligible = 0
    for b in d.get("rows") or []:
        name = SRC.ASSETS.get(b.asset_id, str(b.asset_id))
        value = SRC.money(b.usd_value) if b.usd_value is not None else "?"
        lines.append(f"{name} {SRC.num(SRC.pdec(b.quantity))} | {value} | "
                     f"{b.eligibility}")
        if b.eligibility == "eligible":
            eligible += 1
    if len(lines) == 1:
        lines.append("no dust")
    target = SRC.ASSETS.get(d.get("target"), d.get("target") or "?")
    lines.append(f"{len(d.get('rows') or [])} balances | {eligible} eligible | "
                 f"fee {(d.get('fee_bps') or 0) / 100:.2f}% | target {target}")
    state = "sweep on" if SRC.DUST_SWEEP else "sweep off"
    if d.get("denied"):
        state += " | CONVERT_DUST missing"
    lines.append(state)
    return "\n".join(lines)


@command("alerts", "/alerts - armed and triggered price alerts")
def alerts():
    a = SRC.ALERTS
    if a.get("error") and not a.get("rows"):
        return f"🔔 ALERTS\nunavailable: {a['error']}"
    rows = a.get("rows") or []
    if not rows:
        return "🔔 ALERTS\nno active alerts"
    lines = ["🔔 ALERTS"]
    for al in rows:
        px = SRC.pdec(al.price) if al.price is not None else Decimal(0)
        armed = "armed" if al.armed else al.status
        lines.append(f"{al.symbol} {al.direction} {SRC.num(px)} | {armed} | "
                     f"{al.alert_id}")
    return "\n".join(lines)


@command("alert", "/alert SYMBOL above|below PRICE - arm a server-side price alert")
def alert_cmd(arg=""):
    PENDING.append(("alert", arg))
    return f"🔔 ALERT QUEUED | {arg}".rstrip()


@command("unalert", "/unalert ALERT_ID - cancel a price alert")
def unalert_cmd(arg=""):
    if not arg.strip():
        return "usage: /unalert ALERT_ID"
    PENDING.append(("unalert", arg))
    return f"🔕 CANCEL QUEUED | {arg.strip()}"


@command("help", "/help - this list")
def help_():
    rows = ["🧭 COMMANDS"]
    for _, (usage, _) in sorted(COMMANDS.items()):
        rows.append(usage)
    return "\n".join(rows)


USDC_MODE = False
USDC_MODE_EXPIRE_HOURS = float(os.environ.get("USDC_MODE_EXPIRE_HOURS", "24"))


def clear_usdc_mode():
    global USDC_MODE
    USDC_MODE = False
    try:
        os.remove(SRC.state_file("USDC_MODE"))
    except (OSError, AttributeError):
        pass


def usdc_mode_expired():
    try:
        with open(SRC.state_file("USDC_MODE"), encoding="utf-8") as f:
            stamp = float(f.read().strip())
        return time.time() - stamp > USDC_MODE_EXPIRE_HOURS * 3600
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def command_menu():
    """Telegram's / autocomplete payload, built from the same registry."""
    menu = []
    for name, (usage, _) in sorted(COMMANDS.items()):
        _, sep, desc = usage.partition(" - ")
        menu.append({"command": name, "description": desc if sep else usage})
    return menu


def _publish_commands():
    """Register the / menu with Telegram; it persists between restarts."""
    try:
        _api("setMyCommands", {"commands": json.dumps(command_menu())})
        print("telegram command menu updated", flush=True)
    except Exception as e:
        print("telegram command menu failed:", repr(e), flush=True)


def _token_chat():
    return (os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            os.environ.get("TELEGRAM_CHAT_ID", "").strip())


def _api(method, data=None):
    tok, _ = _token_chat()
    req = urllib.request.Request(
        "https://api.telegram.org/bot" + tok + "/" + method,
        data=urllib.parse.urlencode(data).encode() if data else None)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"{}")


def _send(text):
    tok, chat = _token_chat()
    if not tok or not chat:
        return
    try:
        _api("sendMessage", {"chat_id": chat, "text": text})
    except Exception as e:
        print("telegram command reply failed:", repr(e), flush=True)


def _allowed(msg):
    return str((msg.get("chat") or {}).get("id", "")) == _token_chat()[1]


def _handle(update):
    msg = update.get("message") or {}
    if not _allowed(msg):
        return
    name, rest = parse(msg.get("text") or "")
    if name:
        _send(reply(name, rest))


def _drain(offset):
    """Skip commands sent while the bot was down; start from now."""
    while True:
        data = _api("getUpdates", {"offset": offset, "timeout": 0, "limit": 100})
        updates = data.get("result") or []
        if not updates:
            return offset
        offset = updates[-1]["update_id"] + 1


def _poll():
    global _offset
    _publish_commands()
    try:
        _offset = _drain(-1 if _offset is None else _offset)
    except Exception as e:
        print("telegram command drain failed:", repr(e), flush=True)
        _offset = _offset or 0
    while True:
        try:
            data = _api("getUpdates", {"offset": _offset, "timeout": 25,
                                       "limit": 100})
            for update in data.get("result") or []:
                _offset = update["update_id"] + 1
                _handle(update)
        except Exception as e:
            print("telegram command poll failed:", repr(e), flush=True)
            time.sleep(5)


def start(src):
    """Start the listener thread once; no-op without token and chat id."""
    global SRC, _started, STOP_REQUESTED, USDC_MODE
    if _started:
        return
    tok, chat = _token_chat()
    if not tok or not chat:
        print("telegram commands off: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID unset",
              flush=True)
        return
    SRC = src
    try:
        if os.path.isfile(src.state_file("STOP")) and stop_expired():
            clear_stop()
        STOP_REQUESTED = os.path.isfile(src.state_file("STOP"))
        if STOP_REQUESTED:
            print("persisted /stop: staying halted", flush=True)
    except Exception as e:
        print("stop state read failed:", repr(e), flush=True)
    try:
        if os.path.isfile(src.state_file("USDC_MODE")) and usdc_mode_expired():
            clear_usdc_mode()
        USDC_MODE = os.path.isfile(src.state_file("USDC_MODE"))
        if USDC_MODE:
            print("persisted /usdc-mode: USDC only", flush=True)
    except Exception as e:
        print("usdc mode state read failed:", repr(e), flush=True)
    _started = True
    threading.Thread(target=_poll, name="telegram-commands", daemon=True).start()
    print("telegram commands on", flush=True)
