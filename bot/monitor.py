"""Gap hunter + executor.

Scans every USDT-quoted pair for bid-ask gaps that beat the 0.2% maker
round-trip fee, strikes fast (buy at bid, ask just under the offer), manages
the ask with the bail-out rule, and Telegram-alerts every step.

Bail-out rule (user spec): while our ask rests, if more than 2 better
(lower) ask levels sit above... i.e. below our price for >60s, cancel and
re-ask one tick under the current best ask (maker exit, even at a loss).

Adopted at startup: any asset with a Trading balance that has a USDT pair
(e.g. the BTC from the filled manual order, plus XRP).
"""

import asyncio
import hashlib
import json
import math
import os
from collections import deque
import sys
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP

import nacl.signing
from polyester import POLYESTER_TESTNET_ENVIRONMENT, AsyncPolyester
from polyester.models import ClientOrderId

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

if __package__:
    from . import commands as tg
    from .paths import HERE, env_files, state_file
else:
    import commands as tg
    from paths import HERE, env_files, state_file


def load_env():
    for path in env_files():
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, _, v = line.partition("=")
                        os.environ.setdefault(k.strip(), v.strip())
        except OSError:
            pass


load_env()

API = "https://api.testnet.polyester.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
KEY = os.environ.get("POLYESTER_API_KEY_ID", "")
_SK = nacl.signing.SigningKey(bytes.fromhex(os.environ.get("POLYESTER_ED25519_SEED", "0" * 64)))
ACCOUNT = os.environ.get("POLYESTER_ACCOUNT_ID", "")
if ACCOUNT and not ACCOUNT.startswith("acc_"):
    ACCOUNT = "acc_" + ACCOUNT

QUOTE = "USDT"
# Real per-pair fees, read from the exchange every 30 min (observed VIP3:
# maker 0.05 / taker 0.105). An explicit GAP_MIN_PCT env still pins the floor.
DEFAULT_MAKER_PCT = Decimal("0.05")
DEFAULT_TAKER_PCT = Decimal("0.105")
GAP_MARGIN_PCT = Decimal(os.environ.get("GAP_MARGIN_PCT", "0.01"))
GAP_MIN_FIXED = (Decimal(os.environ["GAP_MIN_PCT"])
                 if os.environ.get("GAP_MIN_PCT") else None)
FEES = {}
USDC_MODE = False
FEES_REFRESH_SECONDS = float(os.environ.get("FEES_REFRESH_SECONDS", "1800"))
DEPTH_MIN_USD = Decimal(os.environ.get("DEPTH_MIN_USD", "50"))
ADOPT_MIN_USD = Decimal(os.environ.get("ADOPT_MIN_USD", "5"))
FALLBACK_SYMBOL = os.environ.get("FALLBACK_SYMBOL", "").strip()
FALLBACK_MIN_GAP_PCT = Decimal(os.environ.get("FALLBACK_MIN_GAP_PCT", "0.05"))
FALLBACK_DEPTH_MIN_USD = Decimal(os.environ.get("FALLBACK_DEPTH_MIN_USD", "1000"))
CHASE_HALF_LIFE = 3600
CHASE_ASK_WEIGHT = 1.0
CHASE_BAIL_WEIGHT = 2.0
CHASE_PARK_SCORE = 0.75
CHASE_RELEASE_SECONDS = float(os.environ.get("CHASE_RELEASE_SECONDS", "300"))
BAIL_TAKER = {s.strip().upper() for s in
              os.environ.get("BAIL_TAKER", "SHIB,DOGE,BONK").split(",") if s.strip()}
CHURN_WINDOW = float(os.environ.get("CHURN_WINDOW_SECONDS", "600"))
CHURN_SHORTLIST = int(os.environ.get("CHURN_SHORTLIST", "3"))
CHASE_MIN_CYCLE_SECONDS = float(os.environ.get("CHASE_MIN_CYCLE_SECONDS", "180"))
MID_EMA = {}
EMERGENCY = {}
PNL = {}
ALERTS = {"rows": [], "at": 0.0, "seen": set()}
DUST = {"rows": [], "at": 0.0, "denied": False, "gross": Decimal(0),
        "fee_bps": 0}
ASSETS = {}
EMERGENCY_MIN_MOVE_PCT = float(os.environ.get("EMERGENCY_MIN_MOVE_PCT", "20"))
EMERGENCY_COOLDOWN = float(os.environ.get("EMERGENCY_COOLDOWN_SECONDS", "300"))
FALLBACK_COOLDOWN = float(os.environ.get("FALLBACK_COOLDOWN", "60"))
FALLBACK_PENNY = os.environ.get("FALLBACK_PENNY", "0") == "1"
SAT_PENNY_AFTER = int(os.environ.get("SAT_PENNY_AFTER", "2"))
SAT_TAKER_AFTER = int(os.environ.get("SAT_TAKER_AFTER", "4"))
FALLBACK_BUY_TIMEOUT = float(os.environ.get("FALLBACK_BUY_TIMEOUT", "60"))
TP_TRIGGER_PCT = Decimal(os.environ.get("TP_TRIGGER_PCT", "0"))
STOP_TRIGGER_PCT = Decimal(os.environ.get("STOP_TRIGGER_PCT", "0"))
DUST_SWEEP = os.environ.get("DUST_SWEEP", "1") == "1"
DUST_TARGET_ID = int(os.environ.get("DUST_TARGET_ID", "1"))
DUST_REFRESH_SECONDS = float(os.environ.get("DUST_REFRESH_SECONDS", "3600"))
PNL_REFRESH_SECONDS = float(os.environ.get("PNL_REFRESH_SECONDS", "900"))
ALERTS_REFRESH_SECONDS = float(os.environ.get("ALERTS_REFRESH_SECONDS", "300"))
SCAN_SECONDS = float(os.environ.get("SCAN_SECONDS", "10"))
POLL_SECONDS = float(os.environ.get("POLL_SECONDS", "2"))
PERSIST_SECONDS = float(os.environ.get("PERSIST_SECONDS", "60"))
BETTER_ASKS_LIMIT = int(os.environ.get("BETTER_ASKS_LIMIT", "1"))
BETTER_BIDS_LIMIT = int(os.environ.get("BETTER_BIDS_LIMIT", "1"))
BUY_TIMEOUT_SECONDS = float(os.environ.get("BUY_TIMEOUT_SECONDS", "180"))
FAIR_MAX_DRIFT_PCT = Decimal(os.environ.get("FAIR_MAX_DRIFT_PCT", "2"))
FAIR_DEADBAND_PCT = Decimal(os.environ.get("FAIR_DEADBAND_PCT", "1"))
DEPTH_MIN_RATIO = Decimal(os.environ.get("DEPTH_MIN_RATIO", "2"))
DEPTH_MAX_SKEW = Decimal(os.environ.get("DEPTH_MAX_SKEW", "5"))
GAP_TIMEOUT_MULT = float(os.environ.get("GAP_TIMEOUT_MULT", "3"))
DEADMAN_TIMEOUT = int(os.environ.get("DEADMAN_TIMEOUT", "120"))
DEADMAN_REFRESH = 60
FEE_BUFFER = Decimal("1.0015")
FREEZE_SECONDS = float(os.environ.get("FREEZE_SECONDS", "300"))
STALL_SECONDS = float(os.environ.get("STALL_SECONDS", "900"))
BALANCE_GRACE = float(os.environ.get("BALANCE_GRACE_SECONDS", "120"))
HEARTBEAT = "/var/tmp/polyester.heartbeat"


def maker_fee_pct(fees, sym):
    """Maker fee % for one pair, falling back to the observed VIP3 rate."""
    return (fees.get(sym) or (DEFAULT_MAKER_PCT, DEFAULT_TAKER_PCT))[0]


def taker_fee_pct(fees, sym):
    return (fees.get(sym) or (DEFAULT_MAKER_PCT, DEFAULT_TAKER_PCT))[1]


def rt_fee_pct(fees, sym):
    """Round-trip % for two maker legs."""
    return 2 * maker_fee_pct(fees, sym)


def gap_min_pct(fixed, fees=None, sym=None):
    """Profitable-gap floor: an explicit GAP_MIN_PCT wins, else 2 x maker + margin."""
    if fixed is not None:
        return fixed
    return 2 * maker_fee_pct(fees or FEES, sym) + GAP_MARGIN_PCT


def round_trip_fees(buy_usd, sell_usd, maker_pct):
    """USDT fees for a maker round trip at maker_pct percent per leg."""
    return (buy_usd + sell_usd) * maker_pct / 100


def entry_price(tag, bid, ask, m, penny, taker):
    """Where the BUY rests: gap buys always penny, a calm fallback joins the
    bid, and the saturation ladder pennies then crosses the spread."""
    if taker:
        return ask
    if tag == "GAP" or penny:
        return min(bid + m["tick"], ask - m["tick"])
    return bid


def buy_timeout_for(tag, sat_n):
    """Fallbacks on the saturation ladder stop waiting sooner."""
    if tag != "GAP" and sat_n >= SAT_PENNY_AFTER:
        return FALLBACK_BUY_TIMEOUT
    return BUY_TIMEOUT_SECONDS


async def deadman_rearm(c):
    """Re-arm the exchange-side auto-cancel: if the bot stops re-arming,
    every open order is cancelled once the deadline passes."""
    try:
        await c.orders.cancel_all_after(timeout_sec=DEADMAN_TIMEOUT)
        return True
    except Exception as e:
        print("deadman re-arm failed:", repr(e), flush=True)
        return False


async def refresh_fees(c):
    """Pull the exchange's real per-pair fee rates; keep the gap floor in step."""
    global GAP_MIN_PCT
    try:
        fr = await c.fees.get_spot_fee_rates()
        for r in fr.fee_rates:
            FEES[r.symbol] = (pdec(r.maker_fee_rate_percent),
                              pdec(r.taker_fee_rate_percent))
        GAP_MIN_PCT = gap_min_pct(GAP_MIN_FIXED)
        if FEES:
            s0 = next(iter(FEES))
            print(f"fees refreshed: {len(FEES)} pairs | maker {FEES[s0][0]}% "
                  f"taker {FEES[s0][1]}% | gap floor {GAP_MIN_PCT}%", flush=True)
    except Exception as e:
        print("fee refresh failed:", repr(e), flush=True)


GAP_MIN_PCT = gap_min_pct(GAP_MIN_FIXED)


def frozen_seconds(wall, mono, last_wall, last_mono):
    """Seconds the VM spent frozen: wall clock advanced but the guest did not run.

    A paused sandbox stops the guest kernel, so CLOCK_MONOTONIC freezes while
    the wall clock keeps going. The difference is the freeze duration.
    """
    return (wall - last_wall) - (mono - last_mono)

TERMINAL = {"filled", "canceled", "rejected", "expired"}

COST_BASIS = {"BTC-USDT": Decimal("76227.38"), "ARB-USDT": Decimal("0.1684")}


def pdec(v):
    if v is None or v == "":
        return Decimal(0)
    return v.as_decimal() if hasattr(v, "as_decimal") else Decimal(str(v))


def qdec(v, scale):
    if v is None or v == "":
        return Decimal(0)
    return v.as_decimal(scale) if hasattr(v, "as_decimal") else Decimal(str(v))


def floor_step(x, step):
    step = Decimal(str(step))
    if step <= 0:
        return x
    return (x / step).to_integral_value(rounding=ROUND_FLOOR) * step


def alert(text):
    print(text, flush=True)
    import threading

    def send():
        tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if tok and chat:
            try:
                req = urllib.request.Request(
                    "https://api.telegram.org/bot" + tok + "/sendMessage",
                    data=urllib.parse.urlencode({"chat_id": chat, "text": text}).encode())
                urllib.request.urlopen(req, timeout=5)
            except Exception as e:
                print("telegram failed:", repr(e), flush=True)
        hook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
        if hook:
            try:
                req = urllib.request.Request(
                    hook, data=json.dumps({"content": text}).encode(),
                    headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=10)
            except Exception as e:
                print("discord failed:", repr(e), flush=True)

    threading.Thread(target=send, daemon=True).start()


def money(x):
    return f"{Decimal(x):,.2f}"


def num(x):
    s = f"{Decimal(x):,.8f}".rstrip("0").rstrip(".")
    return s or "0"


def vol_round(x):
    return Decimal(x).quantize(Decimal("1E4"), rounding=ROUND_HALF_UP)


def vol_money(x):
    return money(vol_round(x))


def vol_next(vol, next_10k):
    shown = int(vol_round(vol))
    return max(next_10k or shown + 10000, shown + 10000)


def crossed_milestones(vol, next_10k):
    if next_10k is None:
        next_10k = (int(vol // 10000) + 1) * 10000
    crossed = []
    while vol >= next_10k:
        crossed.append(next_10k)
        next_10k += 10000
    return crossed, next_10k


def wallet(base=None):
    """The balances that matter right now: 'USDT 3,094.10 | ARB 8,946.35'."""
    try:
        rows = {r.get("symbol"): r for r in rest_balances()}
    except Exception as e:
        print("wallet read failed:", repr(e), flush=True)
        return "balances unavailable"
    parts = [f"{QUOTE} {money(rows.get(QUOTE, {}).get('trading') or 0)}"]
    if base and base in rows:
        parts.append(f"{base} {num(rows[base].get('trading') or 0)}")
    return " | ".join(parts)


def notify(emoji, action, *lines):
    """Telegram layout: emoji + action, then one line per fact."""
    alert("\n".join([f"{emoji} {action}"] + [l for l in lines if l]))


def rest_open_orders():
    """All open orders via signed REST (carries clientOrderId + symbol)."""
    ts = str(int(time.time() * 1000))
    path = "/v1/orders/open"
    canon = "\n".join([ts, "GET", path, "", hashlib.sha256(b"").hexdigest()])
    req = urllib.request.Request(API + path, method="GET")
    req.add_header("User-Agent", UA)
    req.add_header("Accept", "application/json")
    req.add_header("Origin", "https://testnet.polyester.com")
    req.add_header("X-API-KEY-ID", KEY)
    req.add_header("X-API-TIMESTAMP", ts)
    req.add_header("X-API-SIGNATURE", _SK.sign(canon.encode()).signature.hex())
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b'{"orders": []}')


def rest_balances():
    """GET /v1/balances via signed REST (rows carry asset symbols)."""
    ts = str(int(time.time() * 1000))
    path = "/v1/balances"
    canon = "\n".join([ts, "GET", path, "", hashlib.sha256(b"").hexdigest()])
    req = urllib.request.Request(API + path, method="GET")
    req.add_header("User-Agent", UA)
    req.add_header("Accept", "application/json")
    req.add_header("Origin", "https://testnet.polyester.com")
    req.add_header("X-API-KEY-ID", KEY)
    req.add_header("X-API-TIMESTAMP", ts)
    req.add_header("X-API-SIGNATURE", _SK.sign(canon.encode()).signature.hex())
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["balances"]


def rest_me():
    """GET /v1/auth/me via signed REST (the account this key belongs to)."""
    ts = str(int(time.time() * 1000))
    path = "/v1/auth/me"
    canon = "\n".join([ts, "GET", path, "", hashlib.sha256(b"").hexdigest()])
    req = urllib.request.Request(API + path, method="GET")
    req.add_header("User-Agent", UA)
    req.add_header("Accept", "application/json")
    req.add_header("Origin", "https://testnet.polyester.com")
    req.add_header("X-API-KEY-ID", KEY)
    req.add_header("X-API-TIMESTAMP", ts)
    req.add_header("X-API-SIGNATURE", _SK.sign(canon.encode()).signature.hex())
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"{}")


async def place(c, sym, side, qty, price, post_only=False):
    cid = "gap1-" + side[0] + "-" + uuid.uuid4().hex[:12]
    item = {"symbol": sym, "side": side, "order_type": "limit", "tif": "gtc",
            "qty": format(qty, "f"), "price": format(price, "f"),
            "client_order_id": cid}
    if post_only:
        item["post_only"] = True
    res = await c.orders.batch_create(symbol=sym, items=[item],
                                      request_id="gap1-" + uuid.uuid4().hex[:12])
    r = res.results[0]
    if r.status == "rejected":
        return None, str(getattr(r, "code", "") or "REJECTED")
    return cid, None


async def order_state(c, sym, cid, scale):
    """(status_lower, cum_qty, avg_px) for one of our orders."""
    res = await c.orders.get(key=ClientOrderId(cid))
    o = getattr(res, "order", None)
    if o is None:
        return "pending", Decimal(0), Decimal(0)
    return (str(o.status).lower(), qdec(o.cum_qty, scale), pdec(o.avg_px))


async def chase_buy(c, pos, m, now):
    """Mirror of the ask bail-out: when competitors outbid our resting BUY
    for too long, cancel and rebid one tick above the best bid, never into
    the ask. Resets the timeout clock on every chase."""
    sym = pos["symbol"]
    bk = await book(c, sym, depth=10)
    better = {pdec(b.price) for b in (bk.bids or [])
              if pdec(b.price) > pos["buy_px"]}
    track = pos["better"]
    for p in list(track):
        if p not in better:
            del track[p]
    for p in better:
        track.setdefault(p, now)
    aged = sum(1 for p, t0 in track.items() if now - t0 >= PERSIST_SECONDS * pos.get("time_mult", 1.0))
    if aged < BETTER_BIDS_LIMIT:
        return
    if now - pos.get("chase_retry_after", 0.0) < PERSIST_SECONDS * pos.get("time_mult", 1.0):
        return
    best = max(better)
    new_px = best + m["tick"]
    top = min((pdec(a.price) for a in (bk.asks or []) if pdec(a.price) > 0),
              default=None)
    if top is not None:
        new_px = min(new_px, top - m["tick"])
    if new_px <= pos["buy_px"]:
        return
    st, cum, avg = await order_state(c, sym, pos["buy_cid"], m["scale"])
    left = floor_step((pos.get("qty_target") or Decimal(0))
                      - floor_step(cum, m["step"]), m["step"])
    if st not in TERMINAL:
        try:
            await c.orders.modify(key=ClientOrderId(pos["buy_cid"]),
                                  symbol=sym, new_price=new_px,
                                  behavior="amend_or_replace")
            pos["buy_px"] = new_px
            pos["buy_at"] = now
            pos["better"] = {}
            notify("🔄", "BID CHASE",
                   f"{sym} | outbid by {aged} bid(s) held {PERSIST_SECONDS:.0f}s "
                   f"| amending to {num(new_px)}",
                   wallet(sym.split("-")[0]))
            return
        except Exception as e:
            pos["chase_retry_after"] = now
            print("amend fell back to cancel:", repr(e), flush=True)
            st, cum, avg = await order_state(c, sym, pos["buy_cid"], m["scale"])
            left = floor_step((pos.get("qty_target") or Decimal(0))
                              - floor_step(cum, m["step"]), m["step"])
    if left <= 0 or left < m["min_qty"] or left * new_px < m["min_notional"]:
        pos["chase_retry_after"] = now
        print("buy chase: nothing left to re-place", flush=True)
        return
    try:
        usdt_available = next((Decimal(r.get("available") or 0) for r in rest_balances()
                               if r.get("symbol") == QUOTE), Decimal(0))
    except Exception as e:
        pos["chase_retry_after"] = now
        print("buy chase: balance unreadable, keeping the resting bid", repr(e), flush=True)
        return
    if usdt_available < left * new_px * FEE_BUFFER:
        pos["chase_retry_after"] = now
        print("buy chase: cannot afford the higher bid, keeping the resting one", flush=True)
        return
    try:
        await c.orders.cancel(key=ClientOrderId(pos["buy_cid"]), symbol=sym)
    except Exception:
        pass
    cid, _ = await place(c, sym, "buy", left, new_px)
    if cid:
        pos["buy_cid"] = cid
        pos["buy_px"] = new_px
        pos["buy_at"] = now
        pos["better"] = {}
        notify("🔄", "BID CHASE",
               f"{sym} | outbid by {aged} bid(s) held {PERSIST_SECONDS:.0f}s "
               f"| re-bidding {num(left)} @ {num(new_px)}",
               wallet(sym.split("-")[0]))
    # a failed or unneeded re-place is reconciled by the terminal/timeout paths


async def place_tp_trigger(c, pos, m):
    """Arm server-side exits: an OCO when take-profit and stop are both set,
    else whichever one is. The exchange closes the position itself, bot
    frozen or not, and reserves the qty, so the bot stops posting its ask."""
    tp_on = TP_TRIGGER_PCT > 0
    sl_on = STOP_TRIGGER_PCT > 0
    if not tp_on and not sl_on:
        return None
    sym = pos["symbol"]
    qty = floor_step(pos.get("qty") or Decimal(0), m["step"])
    if qty <= 0 or qty < m["min_qty"]:
        return None
    basis = pos.get("buy_px") or Decimal(0)
    ref = basis
    if ref <= 0:
        try:
            bk = await book(c, sym, depth=1)
            ref = pdec(bk.asks[0].price) if bk.asks else Decimal(0)
        except Exception as e:
            print("tp trigger skipped: book unreadable:", repr(e), flush=True)
            return None
    if ref <= 0:
        return None
    tp = ref * (1 + TP_TRIGGER_PCT / 100) if tp_on else None
    sl = ref * (1 - STOP_TRIGGER_PCT / 100) if sl_on else None
    exit_px = tp if tp is not None else sl
    if qty * exit_px < m["min_notional"]:
        return None
    cid = "gap1-tp-" + uuid.uuid4().hex[:12]
    try:
        if tp_on and sl_on:
            res = await c.triggers.create_oco(
                symbol=sym, side="sell", qty=format(qty, "f"),
                take_profit={"trigger_price": format(tp, "f"),
                             "order_type": "market"},
                stop_loss={"trigger_price": format(sl, "f"),
                           "order_type": "market"},
                client_list_id=cid)
            pos["oco_id"] = getattr(res, "order_list_id", None)
            pos["tp_tid"] = None
            notify("🛡️", "OCO ARMED",
                   f"{sym} | TP {num(tp)} | SL {num(sl)} | qty {num(qty)}")
            return res
        kind = "take_profit" if tp_on else "stop_loss"
        res = await c.triggers.create(symbol=sym, trigger_type=kind,
                                      side="sell", qty=format(qty, "f"),
                                      trigger_price=format(exit_px, "f"),
                                      order_type="market",
                                      client_trigger_id=cid)
        pos["tp_tid"] = getattr(res, "trigger_id", None)
        pos["oco_id"] = None
        label = "TP" if tp_on else "SL"
        notify("🎯", f"{label} ARMED",
               f"{sym} | exchange sells {num(qty)} @ {num(exit_px)} "
               f"| entry {num(ref)}")
        return res
    except Exception as e:
        print("protection trigger failed:", repr(e), flush=True)
        return None


async def cancel_stale_symbol_orders(c, sym):
    """Cancel our own gap1- orders resting on this symbol. The TP trigger can
    beat our own ask to the fill; a leftover sell would be unbacked."""
    try:
        stale = [o for o in rest_open_orders().get("orders", [])
                 if str(o.get("clientOrderId", "")).startswith("gap1-")
                 and o.get("symbol") == sym]
        for o in stale:
            try:
                await c.orders.cancel(key=ClientOrderId(o["clientOrderId"]),
                                      symbol=sym)
            except Exception:
                pass
        return len(stale)
    except Exception as e:
        print("stale order sweep failed:", repr(e), flush=True)
        return 0


async def trigger_state(c, pos):
    """Status of the armed exit: completed, canceled, armed, or None when the
    exchange cannot say."""
    try:
        if pos.get("oco_id"):
            page = await c.triggers.list(order_list_id=pos["oco_id"], limit=10)
        else:
            page = await c.triggers.list(limit=200)
    except Exception as e:
        print("trigger status failed:", repr(e), flush=True)
        return None
    rows = [t for t in (page.triggers or [])
            if (pos.get("oco_id") and str(t.order_list_id) == str(pos["oco_id"]))
            or (pos.get("tp_tid") and str(t.trigger_id) == str(pos["tp_tid"]))]
    if not rows:
        return None
    states = {t.status for t in rows}
    if states & {"completed", "running"}:
        return "completed"
    if states <= {"canceled", "failed", "paused"}:
        return "canceled"
    return "armed"


async def cancel_tp_trigger(c, pos):
    """Best-effort disarm once the cycle closes."""
    oid = pos.get("oco_id")
    if oid is not None:
        try:
            await c.triggers.cancel_oco(order_list_id=oid)
        except Exception:
            pass
        pos["oco_id"] = None
    tid = pos.get("tp_tid")
    if tid is not None:
        try:
            await c.triggers.cancel(trigger_id=tid)
        except Exception:
            pass
        pos["tp_tid"] = None


async def cancel_our_triggers(c):
    """Cancel every gap1- trigger the account still has, e.g. a stale TP that
    survived a restart or a freeze; manual triggers stay untouched."""
    try:
        page = await c.triggers.list(limit=200)
    except Exception as e:
        print("trigger list failed:", repr(e), flush=True)
        return 0
    ids = [t.trigger_id for t in (page.triggers or [])
           if str(t.client_trigger_id or "").startswith("gap1-")
           or str(t.client_list_id or "").startswith("gap1-")]
    if not ids:
        return 0
    try:
        if len(ids) == 1:
            await c.triggers.cancel(trigger_id=ids[0])
        else:
            await c.triggers.batch_cancel(trigger_ids=ids)
        return len(ids)
    except Exception as e:
        print("trigger sweep failed:", repr(e), flush=True)
        return 0


CHASE_SCORES = {}


def chase_load():
    try:
        with open(state_file("chase_state.json"), encoding="utf-8") as f:
            raw = json.load(f)
        return {str(s): (float(v["score"]), float(v["ts"]))
                for s, v in raw.items()}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def chase_save():
    try:
        with open(state_file("chase_state.json"), "w", encoding="utf-8") as f:
            json.dump({s: {"score": v[0], "ts": v[1]}
                       for s, v in CHASE_SCORES.items()}, f)
    except OSError:
        pass


def chase_score(sym, now):
    rec = CHASE_SCORES.get(sym)
    if not rec:
        return 0.0
    return rec[0] * 0.5 ** ((now - rec[1]) / CHASE_HALF_LIFE)


def chase_note(sym, weight, now):
    CHASE_SCORES[sym] = (chase_score(sym, now) + weight, now)
    chase_save()


def chase_parked(sym, now):
    return chase_score(sym, now) >= CHASE_PARK_SCORE


def chase_cooldown(sym, now):
    """Seconds until the score decays under the park threshold; 0 if clear."""
    score = chase_score(sym, now)
    if score < CHASE_PARK_SCORE:
        return 0.0
    return math.log2(score / CHASE_PARK_SCORE) * CHASE_HALF_LIFE


CHURN = {}


def churn_note(sym, bid, ask, now=None):
    """Record a top-of-book change for sym; keep CHURN_WINDOW seconds of them."""
    now = now if now is not None else time.time()
    rec = CHURN.get(sym)
    if rec is None:
        CHURN[sym] = {"bid": bid, "ask": ask, "events": deque()}
        return
    if rec["bid"] != bid or rec["ask"] != ask:
        rec["events"].append(now)
        rec["bid"], rec["ask"] = bid, ask
    while rec["events"] and now - rec["events"][0] > CHURN_WINDOW:
        rec["events"].popleft()


def churn(sym, now=None):
    """Top-of-book changes per minute over the window; high = choppy."""
    now = now if now is not None else time.time()
    rec = CHURN.get(sym)
    if not rec:
        return 0.0
    while rec["events"] and now - rec["events"][0] > CHURN_WINDOW:
        rec["events"].popleft()
    return len(rec["events"]) / (CHURN_WINDOW / 60.0)


def emergency_track(sym, bid, ask, now=None):
    """Update the per-pair EMA; flag the pair when its mid is 20%+ off its EMA."""
    now = now if now is not None else time.time()
    if not bid or not ask or bid <= 0 or ask <= 0:
        return False
    mid = (bid + ask) / 2
    prev = MID_EMA.get(sym)
    if prev is None:
        MID_EMA[sym] = mid
        return False
    ema = mid * Decimal("0.02") + prev * Decimal("0.98")
    MID_EMA[sym] = ema
    move = (mid - ema) / ema * 100
    if abs(move) >= EMERGENCY_MIN_MOVE_PCT:
        EMERGENCY[sym] = (move, now)
        return True
    return False


def emergency_biggest(now):
    """Largest pending flagged symbol; drops entries that aged out."""
    now = now if now is not None else time.time()
    for sym, (_, ts) in list(EMERGENCY.items()):
        if now - ts > EMERGENCY_COOLDOWN:
            del EMERGENCY[sym]
    if not EMERGENCY:
        return None
    return max(EMERGENCY, key=lambda s: abs(EMERGENCY[s][0]))


def calmest(rows, now, limit=CHURN_SHORTLIST):
    """Calmest first; ties broken by gap, preserving the gap sort."""
    return sorted(rows, key=lambda r: (churn(r[1], now), -r[0]))[:limit]


def least_lossy(rows, now, limit=CHURN_SHORTLIST):
    """For taker volume trades: lowest spread first, then calmest book."""
    return sorted(rows, key=lambda r: (r[0], churn(r[1], now)))[:limit]


def chase_allowed(pos, now):
    """A chase or bail-out only scores onto a cycle that already lived 3 minutes."""
    start = pos.get("buy_at") or pos.get("since") or 0.0
    return now - start >= CHASE_MIN_CYCLE_SECONDS


CALM_STREAK = {}


def calm_streak_update(rows, now, limit=CHURN_SHORTLIST):
    """Sitting in the calm top-3 for CHASE_RELEASE_SECONDS releases the park
    and resets the pair's chase score to zero."""
    top = {r[1] for r in calmest(rows, now, limit)}
    for sym in list(CALM_STREAK):
        if sym not in top:
            del CALM_STREAK[sym]
    for sym in top:
        first = CALM_STREAK.setdefault(sym, now)
        if now - first >= CHASE_RELEASE_SECONDS and \
                chase_score(sym, now) >= CHASE_PARK_SCORE:
            CHASE_SCORES[sym] = (0.0, now)
            chase_save()
            print("chase park cleared", sym, flush=True)


async def preflight_buy(c, sym, side, qty, price):
    """Ask the exchange whether the buy would be admissible. Fail-open: only
    a clear rejection blocks; an outage proceeds."""
    try:
        res = await c.orders.preview(symbol=sym, side=side,
                                           order_type="limit", tif="gtc",
                                           qty=format(qty, "f"),
                                           price=format(price, "f"))
        adm = getattr(res, "admissible", None)
        if adm is None or adm:
            return True, None
        rej = getattr(res, "rejection", None)
        code = getattr(rej, "code", None) or getattr(rej, "message", None) or "rejected"
        return False, str(code)
    except Exception as e:
        print("pre-flight failed (proceeding):", repr(e), flush=True)
        return True, None


WS_BOOKS = {}


def ws_book(sym, max_age=15.0):
    """The last WS book snapshot for sym, if fresh enough to trust."""
    rec = WS_BOOKS.get(sym)
    if rec and (time.monotonic() - rec[1]) <= max_age:
        return rec[0]
    return None


async def book(c, sym, depth=10, max_age=15.0):
    """Orderbook for one pair: the WS-fed snapshot when fresh, REST otherwise."""
    cached = ws_book(sym, max_age)
    if cached is not None:
        bk = cached
    else:
        bk = await c.orderbook.get(symbol=sym, depth=depth)
        WS_BOOKS[sym] = (bk, time.monotonic())
    try:
        if bk.bids and bk.asks:
            churn_note(sym, pdec(bk.bids[0].price), pdec(bk.asks[0].price),
                       time.time())
    except Exception:
        pass
    return bk


async def equity_report(c):
    """Daily equity line from real balances x fresh mids; keeps its own snapshot."""
    try:
        total = Decimal(0)
        parts = []
        for row in rest_balances():
            sym0 = row.get("symbol")
            amt = Decimal(row.get("trading") or 0)
            if amt <= 0:
                continue
            if sym0 == QUOTE:
                total += amt
                continue
            psym = sym0 + "-" + QUOTE
            try:
                bk = await book(c, psym, depth=1)
                if bk.bids and bk.asks:
                    mid = (pdec(bk.bids[0].price) + pdec(bk.asks[0].price)) / 2
                    total += amt * mid
                    parts.append(f"{sym0} {money(amt * mid)}")
            except Exception:
                print("equity skip", sym0, flush=True)
        prev = None
        try:
            with open(state_file("equity_state.json"), encoding="utf-8") as f:
                prev = Decimal(json.load(f)["equity"])
        except (OSError, ValueError, KeyError):
            pass
        delta = f" | 24h {total - prev:+.2f} USDT" if prev is not None else " | no prior snapshot"
        await refresh_pnl(c)
        today = PNL.get("today")
        pnl_line = ""
        if today is not None:
            pnl = today.pnl_usd if today.pnl_usd is not None else today.realized_pnl_usd
            pnl_line = (f"today P&L {money(pnl)} | realized "
                        f"{money(today.realized_pnl_usd)} | fees "
                        f"{money(today.fees_usd)}")
        notify("📈", "EQUITY",
               f"total {money(total)} USDT{delta}",
               " | ".join(parts) or "all in USDT",
               pnl_line)
        try:
            with open(state_file("equity_state.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"equity": str(total)}, f)
        except OSError:
            pass
    except Exception as e:
        print("equity report failed:", repr(e), flush=True)


async def run_books_ws(c, ids, stop):
    """Feed WS_BOOKS continuously, one subscription per pair; REST stays the
    fallback when a stream goes quiet. ids maps symbol -> symbolId."""
    async def keep_one(sym, symbol_id):
        while not stop.is_set():
            try:
                sub = await c.orderbook.subscribe(symbol=sym,
                                                  symbol_id=symbol_id, depth=10)
                async for data in sub:
                    if getattr(data, "available", True):
                        WS_BOOKS[sym] = (data, time.monotonic())
                        try:
                            if data.bids and data.asks:
                                emergency_track(sym, pdec(data.bids[0].price),
                                                pdec(data.asks[0].price), time.time())
                        except Exception:
                            pass
                    if stop.is_set():
                        break
            except Exception as e:
                print("ws book feed", sym, "down:", repr(e), flush=True)
            try:
                await asyncio.wait_for(stop.wait(), 5.0)
            except asyncio.TimeoutError:
                pass
    await asyncio.gather(*(keep_one(s, i) for s, i in ids.items()))


async def scan_books(c, pairs):
    """Every USDT pair with a two-sided book: (gap_pct, sym, bid, ask, bid$, ask$)."""
    rows = []
    for sym in pairs:
        try:
            bk = await book(c, sym, depth=1)
            if not bk.bids or not bk.asks:
                continue
            bid, ask = pdec(bk.bids[0].price), pdec(bk.asks[0].price)
            if bid <= 0 or ask <= bid:
                continue
            gap = (ask - bid) / ((ask + bid) / 2) * 100
            bid_usd = pdec(bk.bids[0].qty) * bid
            ask_usd = pdec(bk.asks[0].qty) * ask
            rows.append((gap, sym, bid, ask, bid_usd, ask_usd))
        except Exception as e:
            print("scan skip", sym, repr(e), flush=True)
    rows.sort(key=lambda r: r[0], reverse=True)
    return rows


def last_closed(candles):
    for cd in sorted(list(candles or []), key=lambda x: x.ts_sec, reverse=True):
        if getattr(cd, "is_closed", True):
            px = Decimal(cd.close)
            if px > 0:
                return px
    return None


async def fair_close(c, sym):
    """Fair price from the pair's last closed 1h candle. When the exchange's
    index price disagrees beyond FAIR_MAX_DRIFT_PCT the pair is trading away
    from its reference, so the index wins."""
    pair = None
    try:
        cr = await c.market_data.get_candles(symbol=sym, timeframe="1h", limit=3)
        pair = last_closed(cr.candles)
    except Exception as e:
        print("fair price failed:", sym, repr(e), flush=True)
    index = None
    try:
        cr = await c.market_data.get_index_price_candles(
            symbol=sym, timeframe="1h", limit=3)
        index = last_closed(cr.candles)
    except AttributeError:
        pass
    except Exception as e:
        print("index price failed:", sym, repr(e), flush=True)
    if pair is None:
        return index
    if index is not None and abs(pair / index - 1) * 100 > FAIR_MAX_DRIFT_PCT:
        return index
    return pair


async def refresh_pnl(c):
    """Cache today and 7d P&L for /pnl and the daily equity line."""
    try:
        today = await c.pnl.get(window="today")
        stats = await c.pnl.get_trading_statistics(window="7d")
        PNL.update(at=time.time(), today=today, stats=stats, error=None)
    except Exception as e:
        PNL["error"] = str(e)
        print("pnl refresh failed:", repr(e), flush=True)


async def refresh_dust(c, sweep=False):
    """Cache dust balances for /dust and, on boot/resync, convert the ones the
    bot will never adopt. One quote covers every eligible balance, so the
    sweep only runs when all of them sit under ADOPT_MIN_USD; a balance above
    it is left untouched and reported. Quote and convert need the CONVERT_DUST
    scope, so a denied key is remembered for the session."""
    try:
        d = await c.dust_conversions.list_balances(target_asset_id=DUST_TARGET_ID)
    except Exception as e:
        DUST["error"] = str(e)
        print("dust read failed:", repr(e), flush=True)
        return
    DUST.update(at=time.time(), rows=list(d.balances), gross=d.gross_usd,
                fee_bps=d.fee_bps, error=None,
                target=d.target_asset_id, available=d.target_available)
    if not sweep or not DUST_SWEEP or DUST.get("denied"):
        return
    eligible = [b for b in d.balances if b.eligibility == "eligible"]
    if not eligible or not d.target_available:
        return
    if any(b.usd_value is None for b in eligible):
        return
    above = [b for b in eligible if b.usd_value >= ADOPT_MIN_USD]
    if above:
        if not DUST.get("held_noted"):
            DUST["held_noted"] = True
            notify("🧹", "DUST HELD",
                   ", ".join(f"{ASSETS.get(b.asset_id, b.asset_id)} "
                             f"{money(b.usd_value)}" for b in above),
                   f"at or above the {money(ADOPT_MIN_USD)} adopt floor | "
                   f"nothing converted")
        return
    try:
        q = await c.dust_conversions.quote(target_asset_id=DUST_TARGET_ID)
    except Exception as e:
        print("dust quote failed:", repr(e), flush=True)
        if "CONVERT_DUST" in str(e):
            DUST["denied"] = True
            notify("🧹", "DUST SWEEP OFF",
                   "API key lacks CONVERT_DUST | add it on the exchange")
        return
    if not q.quote_id:
        return
    try:
        conv = await c.dust_conversions.convert(
            quote_id=q.quote_id,
            idempotency_key="gap1-dust-" + uuid.uuid4().hex[:12])
    except Exception as e:
        print("dust convert failed:", repr(e), flush=True)
        return
    payout = pdec(q.payout) if q.payout is not None else Decimal(0)
    notify("🧹", "DUST CONVERTED",
           f"{len(q.balances)} balance(s) | {money(q.gross_usd)} USD gross | "
           f"fee {q.fee_bps / 100:.2f}%",
           f"payout {num(payout)} (asset {q.target_asset_id}) | "
           f"{conv.state}")


async def refresh_alerts(c):
    """Cache alerts for /alerts and relay newly triggered ones to Telegram."""
    try:
        page = await c.alerts.list(statuses=["active", "triggered"], limit=100)
    except Exception as e:
        ALERTS["error"] = str(e)
        print("alerts refresh failed:", repr(e), flush=True)
        return
    rows = list(page.alerts or [])
    ALERTS.update(at=time.time(), rows=rows, error=None)
    now = datetime.now(timezone.utc)
    for a in rows:
        if a.status != "triggered" or a.alert_id in ALERTS["seen"]:
            continue
        stamp = getattr(a, "triggered_at", None)
        try:
            if stamp is not None and (now - stamp).total_seconds() > 86400:
                ALERTS["seen"].add(a.alert_id)
                continue
        except TypeError:
            pass
        ALERTS["seen"].add(a.alert_id)
        px = pdec(a.triggered_price or a.price)
        notify("🔔", "ALERT TRIGGERED",
               f"{a.symbol} {a.direction} {num(px)}",
               f"alert {a.alert_id}")


async def handle_pending(c):
    """Run Telegram commands that need the async client (alert create/cancel)."""
    while True:
        try:
            action, arg = tg.PENDING.pop(0)
        except IndexError:
            return
        try:
            if action == "alert":
                await arm_alert(c, arg)
            elif action == "unalert":
                await c.alerts.cancel(alert_id=arg.strip())
                tg._send(f"🔕 ALERT CANCELLED | {arg.strip()}")
        except Exception as e:
            tg._send(f"⚠️ {action} failed: {e}")


async def arm_alert(c, arg):
    parts = (arg or "").split()
    if len(parts) != 3:
        tg._send("usage: /alert SYMBOL above|below PRICE")
        return
    sym, direction, price = parts[0].upper(), parts[1].lower(), parts[2]
    if "-" not in sym:
        sym += "-" + QUOTE
    if direction not in ("above", "below"):
        tg._send("direction must be above or below")
        return
    Decimal(price)
    a = await c.alerts.create(
        direction=direction, price=price, channels=["in_app"], symbol=sym,
        idempotency_key="gap1-alert-" + uuid.uuid4().hex[:12])
    tg._send(f"🔔 ALERT ARMED | {a.symbol} {a.direction} "
             f"{num(pdec(a.price))} | {a.alert_id}")


async def spike_setup(c, sym, mid, trade_usdt, tick):
    """Find a bid wall + hollow asks + enough exit liquidity above: a spike setup."""
    try:
        bk = await book(c, sym, depth=50)
    except Exception as e:
        print("spike book failed:", sym, repr(e), flush=True)
        return None
    bids = [(pdec(l.price), pdec(l.qty)) for l in (bk.bids or [])]
    asks = [(pdec(l.price), pdec(l.qty)) for l in (bk.asks or [])]
    if not bids or not asks or mid <= 0 or trade_usdt <= 0:
        return None
    wall = max(((px, q, px * q) for px, q in bids
                if 0 < px <= mid * Decimal("0.9")),
               key=lambda t: t[2], default=None)
    if wall is None or wall[2] < trade_usdt * 3:
        return None
    cap = mid * Decimal("1.05")
    near = sum(px * q for px, q in asks if 0 < px <= cap)
    if near <= 0 or wall[2] < near * 10:
        return None
    far = sorted(((px, q, px * q) for px, q in asks if px > cap),
                 key=lambda t: t[0])
    group, target = [], None
    for level in far + [None]:
        if group and (level is None or level[0] > group[0][0] * Decimal("1.01")):
            if len(group) >= 2 and sum(g[2] for g in group) >= trade_usdt * Decimal("1.5"):
                target = group[0][0] - tick
                break
            group = []
        if level is not None:
            group.append(level)
    if target is None:
        return None
    return {"wall_px": wall[0], "wall_usd": wall[2], "near_usd": near,
            "target": target,
            "power": float(min(wall[2] / max(near, Decimal(1)), Decimal(100)))}


def gap_guards(bid, ask, bid_usd, ask_usd, fair, usdt, setup=None):
    """(ok, kind, why, sell_at_fair) for one gap candidate."""
    if fair is None or fair <= 0:
        return False, None, "fair price unavailable", None
    mid = (bid + ask) / 2
    dev = (mid - fair) / fair * 100
    kind = ("pump" if dev > FAIR_DEADBAND_PCT else
            "dump" if dev < -FAIR_DEADBAND_PCT else "flat")
    if min(bid_usd, ask_usd) <= 0:
        return False, kind, "empty book side", None
    if setup is None:
        if max(bid_usd, ask_usd) > min(bid_usd, ask_usd) * DEPTH_MAX_SKEW:
            return False, kind, f"skewed depth {money(bid_usd)}/{money(ask_usd)}", None
        if usdt > 0 and min(bid_usd, ask_usd) < usdt * DEPTH_MIN_RATIO:
            return False, kind, f"thin depth {money(bid_usd)}/{money(ask_usd)}", None
    if kind == "pump" and bid > fair * (1 + FAIR_MAX_DRIFT_PCT / 100):
        return False, kind, f"inflated bid {num(bid)} vs fair {num(fair)}", None
    return True, kind, "", (setup["target"] if setup else
                            fair if kind == "dump" else None)


def bail_target(sym, best_bid, best_ask, tick):
    """Bail-out re-ask: take the bid on trailing-zero pairs, else one tick under."""
    if sym.split("-")[0] in BAIL_TAKER and best_bid > 0:
        return best_bid, True
    return best_ask - tick, False


async def place_sell(c, pos, meta):
    sym = pos["symbol"]
    base = sym.split("-")[0]
    tick, step, min_not = meta[sym]["tick"], meta[sym]["step"], meta[sym]["min_notional"]
    bk = await book(c, sym, depth=10)
    if not bk.asks:
        return False
    best_ask = pdec(bk.asks[0].price)
    best_bid = pdec(bk.bids[0].price) if bk.bids else Decimal(0)
    spread = ((best_ask - best_bid) / ((best_ask + best_bid) / 2) * 100
              if best_bid else Decimal(0))
    basis = pos.get("buy_px") or Decimal(0)
    taker = False
    if pos.get("usdc_mode"):
        target = best_ask
    elif pos.get("bail"):
        target, taker = bail_target(sym, best_bid, best_ask, tick)
    elif pos.get("join_ask"):
        target = best_bid if best_bid > 0 else best_ask - tick
        taker = True
    elif pos.get("sell_at_fair") is not None:
        target = max(floor_step(pos["sell_at_fair"], tick), best_bid + tick)
    elif basis > 0:
        target = max(best_ask - tick, basis)
    else:
        target = best_ask - tick
    q = floor_step(pos["qty"], step)
    held = None
    try:
        for row in rest_balances():
            if row.get("symbol") == base:
                held = floor_step(Decimal(row.get("trading") or 0), step)
                q = min(q, floor_step(Decimal(row.get("available") or 0), step))
                break
    except Exception:
        held = None
    if q <= 0 or q * best_ask < min_not:
        if held and held * best_ask >= min_not:
            last = pos.get("orphan_noted")
            if last is not None and time.time() - last < 3600:
                return False
            pos["orphan_noted"] = time.time()
            try:
                await c.orders.cancel_all(symbol=sym,
                                          request_id="gap1-ca-" + uuid.uuid4().hex[:10])
                pos["skip_noted"] = False
                notify("⚠️", "ORPHAN CLEARED",
                       f"{sym} | {num(held)} reserved by an orphan order | retrying")
            except Exception as e:
                print("orphan clear failed:", repr(e), flush=True)
        elif not pos.get("skip_noted"):
            pos["too_small"] = True
            pos["skip_noted"] = True
            notify("⚠️", "SELL SKIPPED",
                   f"{sym} | below pair minimums | qty {num(q)}")
        return False
    po = not pos.get("no_postonly") and not taker
    for price, post in ((target, po), (best_ask, False)):
        if price <= 0:
            continue
        cid, err = await place(c, sym, "sell", q, price, post_only=post)
        if cid:
            pos["sell_cid"], pos["ask_px"] = cid, price
            pos["better"], pos["ask_at"] = {}, time.time()
            pnl_txt = (f"expected {(price - basis) * q * Decimal('0.998'):+.2f} USDT"
                       if basis > 0 else "expected P&L unknown (no basis)")
            state = (price, q, basis)
            if pos.get("last_ask_alert") != state:
                notify("🔵", "ASK",
                       f"{sym} | gap {spread:.3f}% | {num(q)} @ {num(price)} | "
                       f"bought @ {num(basis) if basis else '?'}",
                       f"{pnl_txt} | {wallet(base)}")
                pos["last_ask_alert"] = state
            return True
    if err and "insufficient" in err.lower():
        try:
            await c.orders.cancel_all(symbol=sym,
                                      request_id="gap1-ca-" + uuid.uuid4().hex[:10])
            pos["skip_noted"] = False
            notify("⚠️", "INSUFFICIENT FUNDS",
                   f"{sym} | orphaned orders cleared | retrying")
        except Exception as e:
            print("orphan clear failed:", repr(e), flush=True)
    elif pos.get("last_err") != err:
        pos["last_err"] = err
        notify("⚠️", "ASK REJECTED", f"{sym} | {err}")
    return False


def rest_asset_balance(base):
    """(trading, available) for one asset via signed REST. Raises on failure."""
    for row in rest_balances():
        if row.get("symbol") == base:
            return (Decimal(row.get("trading") or 0),
                    Decimal(row.get("available") or 0))
    return Decimal(0), Decimal(0)


def worth_adopting(qty, price):
    """Only adopt balances worth at least ADOPT_MIN_USD at the live bid."""
    return ADOPT_MIN_USD <= 0 or (price > 0 and qty * price >= ADOPT_MIN_USD)


async def base_balance(c, sym, m):
    """Total base held (trading) via REST. Raises on failure."""
    base = sym.split("-")[0]
    held, _ = rest_asset_balance(base)
    return held


async def main():
    global ACCOUNT
    last_wall, last_mono = time.time(), time.monotonic()
    c = None
    for attempt in range(12):
        try:
            if not ACCOUNT:
                ACCOUNT = str((rest_me() or {}).get("accountId") or "")
                if not ACCOUNT:
                    raise RuntimeError("the exchange returned no account id")
                print("account:", ACCOUNT, flush=True)
            c = AsyncPolyester(environment=POLYESTER_TESTNET_ENVIRONMENT,
                               api_key_id=KEY,
                               api_private_key=os.environ["POLYESTER_ED25519_SEED"],
                               default_account_id=ACCOUNT)
            await c.wait_for_catalogs()
            break
        except Exception as e:
            print(f"startup retry {attempt + 1}/12: {repr(e)}", flush=True)
            if c is not None:
                try:
                    await c.aclose()
                except Exception:
                    pass
                c = None
            await asyncio.sleep(5)
    if c is None:
        raise SystemExit("API unreachable after 12 retries; supervisor will restart us")
    try:
        await c.wait_for_catalogs()
        spot = (await c.market_data.get_spot_config()).raw
        pairs = {p["symbol"]: p for p in spot["pairs"]
                 if p.get("quoteAsset") == QUOTE
                 and p.get("status") in ("PAIR_STATUS_ENABLED", "PAIR_STATUS_POST_ONLY")}
        ASSETS.clear()
        ASSETS.update({int(a["ledgerId"]): a["asset"]
                       for a in spot.get("assets", []) if "ledgerId" in a})
        meta = {s: {"tick": Decimal(p["tickSize"]), "step": Decimal(p["stepSize"]),
                    "min_notional": Decimal(p.get("minNotionalQuote") or "0"),
                    "min_qty": Decimal(p.get("minQtyBase") or "0"),
                    "scale": int(p.get("baseQuantityScale") or 8)}
                for s, p in pairs.items()}
        CHASE_SCORES.update(chase_load())
        ws_stop = asyncio.Event()
        ws_ids = {s: p["symbolId"] for s, p in pairs.items() if "symbolId" in p}
        ws_task = asyncio.create_task(run_books_ws(c, ws_ids, ws_stop))

        async def resync(tag):
            """Cancel our stale orders, re-read balances.

            Returns (held, ok). ok=False means the exchange was unreachable, so
            the caller must keep its position instead of forgetting it.
            """
            held, ok = [], False
            for attempt in range(24):
                try:
                    held = []
                    for row in rest_balances():
                        sym = row.get("symbol", "")
                        if sym != QUOTE and Decimal(row.get("trading") or 0) > 0 \
                                and (sym + "-" + QUOTE) in pairs:
                            held.append((sym + "-" + QUOTE, Decimal(row["trading"])))
                    ok = True
                    break
                except Exception as e:
                    print(f"balances read retry {attempt + 1}/24: {repr(e)}", flush=True)
                    await asyncio.sleep(5)
            if not ok:
                notify("⚠️", "RESYNC FAILED",
                       "balances unreadable | keeping the position")
                return [], False

            kept = []
            for sym, qty in held:
                try:
                    bk = await book(c, sym, depth=1)
                    price = pdec(bk.bids[0].price) if bk.bids else Decimal(0)
                except Exception as e:
                    print("adopt price failed:", sym, repr(e), flush=True)
                    price = Decimal(0)
                if worth_adopting(qty, price):
                    kept.append((sym, qty))
            held = kept

            left = []
            for attempt in range(4):
                try:
                    ours = [o for o in rest_open_orders().get("orders", [])
                            if str(o.get("clientOrderId", "")).startswith("gap1-")]
                    for o in ours:
                        await c.orders.cancel(key=ClientOrderId(o["clientOrderId"]),
                                              symbol=o.get("symbol"))
                    await asyncio.sleep(3)
                    left = [o for o in rest_open_orders().get("orders", [])
                            if str(o.get("clientOrderId", "")).startswith("gap1-")]
                    if not left:
                        break
                except Exception as e:
                    print(f"sweep retry {attempt + 1}/4:", repr(e), flush=True)
                    await asyncio.sleep(3)
            if left:
                notify("⚠️", "ORDERS STILL OPEN",
                       f"{len(left)} of our orders survived the sweep")
            cancelled = await cancel_our_triggers(c)
            if cancelled:
                print(f"stale triggers cancelled: {cancelled}", flush=True)
            return held, True

        adopt, boot_ok = await resync("gap1-boot")
        await refresh_fees(c)
        await refresh_dust(c, sweep=True)
        await refresh_pnl(c)
        await refresh_alerts(c)

        notify("🤖", "GAP HUNTER ONLINE",
               f"gap ≥ {GAP_MIN_PCT}% | depth ≥ {money(DEPTH_MIN_USD)} USDT | "
               + (", ".join(f"{s} {num(q)}" for s, q in adopt) or "nothing to adopt"),
               wallet())

        state = "idle"
        adopt_q = list(adopt)
        pos = {}
        carry = {}
        dust = {}
        pending_resync = not boot_ok
        next_scan = 0.0
        next_fallback = 0.0
        next_block_alert = 0.0
        sat = {"n": 0}
        next_fees = 0.0
        next_dust = time.time() + DUST_REFRESH_SECONDS
        next_pnl = time.time() + PNL_REFRESH_SECONDS
        next_alerts = time.time() + ALERTS_REFRESH_SECONDS
        fees_seen = False
        last_deadman = 0.0
        last_equity_day = ""

        async def refresh_volume():
            """Pull the canonical 30d VIP volume the site shows."""
            try:
                st = await c.vip.get_vip_status()
                quality = getattr(st, "settled_volume_quality", None)
                as_of = getattr(st, "metrics_as_of", None)
                tier = getattr(st, "tier", None)
                raw = st.settled_volume_30d_usd
                if raw is not None:
                    vol = Decimal(str(raw))
                    tg.VOLUME.update(
                        vol=vol, tier=tier, as_of=as_of, checked_at=time.time(),
                        quality=quality)
                    return tg.VOLUME
                tg.VOLUME.update(tier=tier, as_of=as_of, checked_at=time.time(),
                                 quality=quality)
                return None
            except Exception as e:
                print("volume refresh failed:", repr(e), flush=True)
                return None

        vol, next_10k = None, None
        first = await refresh_volume()
        if first is not None:
            vol = first["vol"]
            next_10k = (int(vol // 10000) + 1) * 10000
            notify("📊", "VIP VOLUME",
                   f"30d settled volume {vol_money(vol)} USDT | "
                   f"next milestone {vol_next(vol, next_10k):,}",
                   wallet())
        tg.RUNTIME.update(started=time.time(), tick=time.time(), state="idle",
                          symbol=None, qty=None,
                          last_cycle=None, last_fill=None)
        tg.start(sys.modules[__name__])

        def beat(now):
            """Heartbeat for the external keepalive: a stale file means we are wedged."""
            try:
                with open(HEARTBEAT, "w", encoding="utf-8") as f:
                    f.write(str(int(now)))
            except OSError:
                pass

        async def cycle_done(sym, sell_px):
            """Close a cycle from balance truth; alert with balances + volume."""
            nonlocal vol, next_10k, pos, state
            await cancel_tp_trigger(c, pos)
            await cancel_stale_symbol_orders(c, sym)
            base_sym = sym.split("-")[0]
            base_held, _ = rest_asset_balance(base_sym)
            qty0 = pos.get("qty0") or pos.get("qty") or Decimal(0)
            sold = max(Decimal(0), qty0 - base_held)
            sell_px = sell_px or pos.get("last_avg") or pos.get("ask_px") or Decimal(0)
            basis = pos.get("buy_px") or Decimal(0)
            sell_usd = sell_px * sold
            buy_usd = basis * sold
            mk = maker_fee_pct(FEES, sym)
            fees = round_trip_fees(buy_usd, sell_usd, mk)
            if pos.get("buy_fee_pct") and pos["buy_fee_pct"] != mk:
                fees += buy_usd * (pos["buy_fee_pct"] - mk) / 100
            net = sell_usd - buy_usd - fees
            if sell_px > 0:
                net_txt = f"net {net:+.2f} USDT"
            else:
                net_txt = "P&L unknown (fill price not observed)"
            buy_side = basis if basis > 0 else sell_px
            fresh = await refresh_volume()
            if fresh is not None:
                vol = fresh["vol"]
                crossed, next_10k = crossed_milestones(vol, next_10k)
                if crossed:
                    if len(crossed) == 1:
                        body = (f"{crossed[0]:,} USDT VIP 30d volume | "
                                f"{vol_money(vol)} USDT")
                    else:
                        body = (f"{crossed[0]:,} → {crossed[-1]:,} USDT VIP "
                                f"30d volume | {vol_money(vol)} USDT")
                    notify("🏆", "MILESTONE", body,
                           f"{len(crossed)} line{'s' if len(crossed) > 1 else ''} "
                           f"crossed | {money(vol - crossed[-1])} "
                           f"over the line | {wallet()}")
            notify("✅", "CYCLE DONE",
                   f"{sym} | sold {num(sold)} @ "
                   f"{num(sell_px) if sell_px else '?'} | fee {money(fees)} USDT",
                   f"{net_txt} | {wallet(base_sym)}")
            tg.RUNTIME.update(last_cycle=time.time(), last_cycle_sym=sym)
            pos, state = {}, "idle"

        halted = False
        usdc_err_at = 0.0
        while True:
            now = time.time()
            if getattr(tg, "STOP_REQUESTED", False):
                if tg.stop_expired():
                    tg.clear_stop()
                    halted = False
                    continue
                if not halted:
                    halted = True
                    try:
                        await c.orders.cancel_all(
                            request_id="gap1-stop-" + uuid.uuid4().hex[:10],
                            include_triggers=True)
                        await c.orders.cancel_all_after(
                            timeout_sec=0,
                            request_id="gap1-dms-" + uuid.uuid4().hex[:10])
                    except Exception as e:
                        print("stop cleanup failed:", repr(e), flush=True)
                    notify("🛑", "STOPPED",
                           "orders cancelled | dead-man disarmed | trade manually now",
                           wallet())
                tg.RUNTIME.update(tick=now, state="stopped")
                beat(now)
                await handle_pending(c)
                await asyncio.sleep(2)
                continue
            if halted:
                halted = False
                notify("▶️", "RESUMED", "trading again")
            USDC_MODE = getattr(tg, "USDC_MODE", False)
            tg.RUNTIME.update(tick=now, state=state,
                              symbol=pos.get("symbol"),
                              qty=pos.get("qty") or pos.get("qty_target"))
            try:
                mono = time.monotonic()
                gap = frozen_seconds(now, mono, last_wall, last_mono)
                stall = now - last_wall
                last_wall, last_mono = now, mono
                beat(now)
                await handle_pending(c)
                if (gap > FREEZE_SECONDS or stall > STALL_SECONDS) and not pending_resync:
                    pending_resync = True
                    notify("❄️", "FREEZE DETECTED",
                           f"sandbox paused {max(gap, stall) / 60:.1f} min "
                           f"| re-syncing orders and balances",
                           wallet())
                if pending_resync:
                    held, ok = await resync(f"gap1-freeze-{int(now)}")
                    if ok:
                        pending_resync = False
                        adopt_q = list(held)
                        pos, state = {}, "idle"
                        next_scan = 0.0
                        await refresh_dust(c, sweep=True)
                    now = time.time()
                elif state == "idle" and adopt_q:
                    sym, qty = adopt_q.pop(0)
                    basis, qty0 = carry.get(sym, (None, None))
                    pos = {"symbol": sym, "qty": qty, "qty0": qty0 or qty,
                           "buy_px": basis if basis is not None
                           else COST_BASIS.get(sym, Decimal(0)),
                           "sell_cid": None, "better": {}, "since": now}
                    state = "selling"
                    carry[sym] = (pos["buy_px"], pos["qty0"])
                    if sym in meta:
                        await place_tp_trigger(c, pos, meta[sym])
                    notify("♻️", "ADOPT",
                           f"{sym} {num(qty)} | basis "
                           f"{num(pos['buy_px']) if pos['buy_px'] else 'unknown'}",
                           wallet(sym.split("-")[0]))

                elif state == "idle":
                    if USDC_MODE and "USDC-USDT" in meta:
                        usym, um = "USDC-USDT", meta["USDC-USDT"]
                        ubk = await book(c, usym, depth=1)
                        if ubk.bids and ubk.asks:
                            ubid = pdec(ubk.bids[0].price)
                            uusdt = next((Decimal(r["available"])
                                          for r in rest_balances()
                                          if r.get("symbol") == QUOTE), Decimal(0))
                            uq = floor_step(uusdt / (ubid * FEE_BUFFER), um["step"])
                            if uq > 0 and uq >= um["min_qty"] and uq * ubid >= um["min_notional"]:
                                cid, err = await place(c, usym, "buy", uq, ubid,
                                                        post_only=True)
                                if cid:
                                    pos = {"symbol": usym, "buy_cid": cid,
                                           "buy_px": ubid, "buy_at": now,
                                           "qty": None, "qty_target": uq,
                                           "tag": "USDC",
                                           "buy_fee_pct": maker_fee_pct(FEES, usym),
                                           "sell_cid": None, "better": {},
                                           "time_mult": 3.0, "usdc_mode": True}
                                    state = "buying"
                                    notify("🟢", "USDC BUY",
                                           f"{num(uq)} @ {num(ubid)} (best bid) | "
                                           f"full balance {money(uusdt)} USDT")
                                else:
                                    if now - usdc_err_at > 600:
                                        usdc_err_at = now
                                        notify("⚠️", "USDC BUY REJECTED",
                                               f"{usym} | {err}")
                        next_scan = now + SCAN_SECONDS
                    hot = None if USDC_MODE else emergency_biggest(now)
                    if hot is not None:
                        try:
                            for r in rest_balances():
                                base = r.get("symbol")
                                qty = Decimal(r.get("trading") or 0)
                                if base == QUOTE or qty <= 0:
                                    continue
                                H = base + "-" + QUOTE
                                if H not in meta:
                                    continue
                                mH = meta[H]
                                qtyH = floor_step(qty, mH["step"])
                                bkH = await book(c, H, depth=1)
                                if not bkH.bids:
                                    continue
                                bidH = pdec(bkH.bids[0].price)
                                if qtyH > 0 and qtyH * bidH >= mH["min_notional"]:
                                    cid, err = await place(c, H, "sell", qtyH,
                                                            bidH, post_only=False)
                                    if cid:
                                        pos = {"symbol": H, "qty": qtyH, "qty0": qtyH,
                                               "buy_px": COST_BASIS.get(H, Decimal(0)),
                                               "sell_cid": cid, "better": {},
                                               "since": now, "tag": "VOLUME"}
                                        state = "selling"
                                        carry[H] = (pos["buy_px"], qtyH)
                                        notify("🆘", "EMERGENCY SELL",
                                               f"{H} {num(qtyH)} at best bid")
                                        break
                            else:
                                m = meta[hot]
                                bk_hot = await book(c, hot, depth=1)
                                if bk_hot.asks and bk_hot.bids:
                                    ask_hot = pdec(bk_hot.asks[0].price)
                                    usdt_q = next((Decimal(r.get("available") or 0)
                                                   for r in rest_balances()
                                                   if r.get("symbol") == QUOTE),
                                                  Decimal(0))
                                    q = floor_step(usdt_q / ask_hot, m["step"])
                                    if q > 0 and q >= m["min_qty"] and q * ask_hot >= m["min_notional"]:
                                        cid, err = await place(c, hot, "buy", q,
                                                                ask_hot, post_only=False)
                                        if cid:
                                            pos = {"symbol": hot, "buy_cid": cid,
                                                   "buy_px": ask_hot, "buy_at": now,
                                                   "qty": None, "qty_target": q,
                                                   "tag": "VOLUME",
                                                   "buy_fee_pct": taker_fee_pct(FEES, hot),
                                                   "join_ask": True}
                                            state = "buying"
                                            notify("🆘", "EMERGENCY BUY",
                                                   f"{hot} {num(q)} at best ask")
                            del EMERGENCY[hot]
                        except Exception as e:
                            print("emergency failed:", repr(e), flush=True)
                        next_scan = now
                    elif now >= next_scan:
                        next_scan = now + SCAN_SECONDS
                        rows = await scan_books(c, pairs)
                        calm_streak_update(rows, now)
                        ours = [o for o in rest_open_orders().get("orders", [])
                                if str(o.get("clientOrderId", "")).startswith("gap1-")]
                        held = []
                        for r in rest_balances():
                            psym = r.get("symbol", "") + "-" + QUOTE
                            qty = Decimal(r.get("trading") or 0)
                            if r.get("symbol") == QUOTE or qty <= 0:
                                continue
                            if psym not in pairs or dust.get(psym) == qty:
                                continue
                            live = next((x for x in rows if x[1] == psym), None)
                            if live is None or not worth_adopting(qty, live[2]):
                                continue
                            held.append(r)
                        if held and not adopt_q:
                            adopt_q.extend((r["symbol"] + "-" + QUOTE,
                                            Decimal(r["trading"])) for r in held)
                            notify("♻️", "ADOPT QUEUED",
                                   f"{len(held)} position(s) to sell back | "
                                   + ", ".join(f"{r['symbol']} {num(r['trading'])}"
                                               for r in held),
                                   wallet())
                        picked, tag = None, ""
                        gaps = calmest([r for r in rows
                                        if r[0] >= GAP_MIN_PCT
                                        and min(r[4], r[5]) >= DEPTH_MIN_USD
                                        and not chase_parked(r[1], now)], now)
                        gap_kind, sell_fair = None, None
                        if gaps:
                            usdt_now = next((Decimal(r["available"])
                                             for r in rest_balances()
                                             if r.get("symbol") == QUOTE), Decimal(0))
                            for cand in gaps[:3]:
                                cg, cs, cb, ca, cbu, cau = cand
                                fp = await fair_close(c, cs)
                                ok, kind, why, sf = gap_guards(cb, ca, cbu, cau,
                                                                fp, usdt_now)
                                if not ok and ("skewed" in why or "thin" in why):
                                    setup = await spike_setup(
                                        c, cs, (cb + ca) / 2, usdt_now, meta[cs]["tick"])
                                    if setup:
                                        ok, kind, why, sf = gap_guards(
                                            cb, ca, cbu, cau, fp, usdt_now, setup)
                                        notify("🚀", "SPIKE SETUP",
                                               f"{cs} | bid wall "
                                               f"{num(setup['wall_px'])} "
                                               f"({money(setup['wall_usd'])} USDT) | "
                                               f"hollow {money(setup['near_usd'])} | "
                                               f"exit {num(setup['target'])} | "
                                               f"power {setup['power']:.0f}x",
                                               wallet(cs.split("-")[0]))
                                if ok:
                                    picked, tag = cand, "GAP"
                                    gap_kind, sell_fair = kind, sf
                                    break
                                if now >= next_block_alert:
                                    next_block_alert = now + 600
                                    notify("⚠️", "GAP SKIPPED",
                                           f"{cs} | gap {cg:.2f}% | {why}", wallet())
                        if not picked and now >= next_fallback:
                            fb = least_lossy([r for r in rows
                                             if r[0] >= FALLBACK_MIN_GAP_PCT
                                             and min(r[4], r[5]) >= FALLBACK_DEPTH_MIN_USD
                                             and not chase_parked(r[1], now)], now)
                            if FALLBACK_SYMBOL:
                                fb = [r for r in fb if r[1] == FALLBACK_SYMBOL]
                            if fb:
                                if FALLBACK_SYMBOL:
                                    picked, tag = fb[0], "VOLUME"
                                else:
                                    picked, tag = fb[0], "VOLUME"
                                next_fallback = now + FALLBACK_COOLDOWN
                        if picked:
                            gap, sym, bid, ask, bid_usd, ask_usd = picked
                            hot, chg = False, Decimal(0)
                            if ours or held:
                                try:
                                    cr = await c.market_data.get_candles(
                                        symbol=sym, timeframe="1h", limit=25)
                                    cs = list(cr.candles)
                                    if len(cs) >= 2 and Decimal(cs[0].close) > 0:
                                        chg = abs((Decimal(cs[-1].close)
                                                   / Decimal(cs[0].close) - 1) * 100)
                                        hot = chg > 20
                                except Exception as e:
                                    print("hot check failed:", repr(e), flush=True)
                            if (ours or held) and not hot:
                                if now >= next_block_alert:
                                    next_block_alert = now + 600
                                    notify("⚠️", "ONE-POSITION",
                                           f"{sym} | {len(ours)} open order(s) | "
                                           f"{len(held)} held position(s) | 24h {chg:.1f}%",
                                           f"not starting a new trade | {wallet()}")
                                picked = None
                            elif hot and (ours or held):
                                try:
                                    await c.orders.cancel_all(
                                        request_id="gap1-hot-" + uuid.uuid4().hex[:10],
                                        include_triggers=True)
                                except Exception:
                                    pass
                                adopt_q.extend((r["symbol"] + "-" + QUOTE,
                                                Decimal(r["trading"])) for r in held)
                                notify("🔥", "HOT OVERRIDE",
                                       f"{sym} | 24h {chg:.1f}% > 20% | "
                                       f"{len(ours)} order(s) | {len(held)} held",
                                       "starting anyway | queued for adoption")
                                picked = None
                        if picked:
                            gap, sym, bid, ask, bid_usd, ask_usd = picked
                            m = meta[sym]
                            if tag == "GAP":
                                sat["n"] = 0
                                penny, take = False, False
                            else:
                                # volume fallback is taker by design: guaranteed
                                # fill and guaranteed volume; fees are the cost
                                penny, take = False, True
                            price = entry_price(tag, bid, ask, m, penny, take)
                            buy_fee = (taker_fee_pct(FEES, sym) if take
                                       else maker_fee_pct(FEES, sym))
                            rt = maker_fee_pct(FEES, sym) + buy_fee
                            usdt = next((Decimal(r["available"]) for r in rest_balances()
                                         if r.get("symbol") == QUOTE), Decimal(0))
                            q = floor_step(usdt / (price * FEE_BUFFER), m["step"])
                            if q > 0 and q >= m["min_qty"] and q * price >= m["min_notional"]:
                                pv_ok, pv_why = await preflight_buy(c, sym, "buy", q, price)
                                cid = None
                                if not pv_ok:
                                    if now >= next_block_alert:
                                        next_block_alert = now + 600
                                        notify("⚠️", "SKIPPED",
                                               f"{sym} | {tag} | pre-flight: {pv_why}",
                                               wallet(sym.split("-")[0]))
                                else:
                                    cid, err = await place(c, sym, "buy", q, price)
                                if cid:
                                    pos = {"symbol": sym, "buy_cid": cid, "buy_px": price,
                                           "buy_at": now, "qty": None,
                                           "qty_target": q, "tag": tag,
                                           "buy_fee_pct": buy_fee,
                                           "sell_cid": None, "better": {},
                                           "join_ask": tag == "VOLUME",
                                            "time_mult": GAP_TIMEOUT_MULT if tag == "GAP" else 1.0,
                                            "gap_kind": gap_kind,
                                            "sell_at_fair": sell_fair}
                                    state = "buying"
                                    if tag == "GAP":
                                        notify("🟢", "BUY",
                                               f"{sym} | gap {gap:.2f}% "
                                               f"(net +{gap - rt:.2f}%) | "
                                               f"{num(q)} @ {num(price)} | "
                                               f"depth {money(bid_usd)}/{money(ask_usd)}",
                                               f"expected +{q * price * (gap - rt) / 100:.2f}"
                                               f" USDT | {wallet(sym.split('-')[0])}")
                                    else:
                                        loss = q * price * (rt - gap) / 100
                                        stage = ("taker ask" if take else
                                                 "penny bid" if penny else "bid")
                                        notify("🟡", "VOLUME BUY",
                                               f"{sym} | gap {gap:.3f}% "
                                               f"(fee {rt}%) | "
                                               f"{num(q)} @ {num(price)} | "
                                               f"volume {money(q * price * 2)} USDT",
                                               f"{stage} | expected -{loss:.2f} USDT "
                                               f"| {wallet(sym.split('-')[0])}")
                            else:
                                notify("⚠️", "SKIPPED",
                                       f"{sym} | {tag} | below pair minimums")

                elif state == "buying":
                    sym = pos["symbol"]
                    m = meta[sym]
                    st, cum, avg = await order_state(c, sym, pos["buy_cid"],
                                                     m["scale"])
                    if st in TERMINAL:
                        held_qty = floor_step(await base_balance(c, sym, m), m["step"])
                        qty = held_qty or floor_step(cum, m["step"])
                        if st == "filled" or cum > 0:
                            pos["qty"] = qty
                            pos["qty0"] = qty
                            pos["buy_px"] = avg if avg > 0 else pos["buy_px"]
                            pos["since"] = now
                            carry[sym] = (pos["buy_px"], pos["qty0"])
                            sat["n"] = 0
                            notify("✅", "BUY FILLED",
                                   f"{sym} | {num(pos['qty'])} @ {num(pos['buy_px'])}",
                                   wallet(sym.split("-")[0]))
                            tg.RUNTIME.update(last_fill=time.time(),
                                              last_fill_sym=sym)
                            await place_tp_trigger(c, pos, m)
                            state = "selling"
                        else:
                            pos["qty"] = held_qty
                            notify("⚠️", "BUY UNFILLED",
                                   f"{sym} | order ended {st}",
                                   wallet(sym.split("-")[0]))
                            state = "idle"
                    else:
                        await chase_buy(c, pos, m, now)
                        tmo = buy_timeout_for(pos.get("tag", "GAP"), sat["n"]) * pos.get("time_mult", 1.0)
                        if now - pos["buy_at"] > tmo:
                            try:
                                await c.orders.cancel(key=ClientOrderId(pos["buy_cid"]),
                                                      symbol=sym)
                            except Exception:
                                pass
                            st, cum, avg = await order_state(c, sym, pos["buy_cid"],
                                                             m["scale"])
                            notify("⚠️", "BUY TIMEOUT",
                                   f"{sym} | no fill after {tmo:.0f}s "
                                   f"| cancelled",
                                   f"sat {sat['n']} | {wallet(sym.split('-')[0])}")
                            pos["qty"] = floor_step(await base_balance(c, sym, m), m["step"])
                            if pos["qty"] > 0 or cum > 0:
                                pos["qty"] = pos["qty"] or floor_step(cum, m["step"])
                                pos["qty0"] = pos["qty"]
                                pos["buy_px"] = avg if avg > 0 else pos["buy_px"]
                                pos["since"] = now
                                carry[sym] = (pos["buy_px"], pos["qty0"])
                                sat["n"] = 0
                                notify("✅", "BUY FILLED",
                                       f"{sym} | {num(pos['qty'])} @ {num(pos['buy_px'])}",
                                       wallet(sym.split("-")[0]))
                                tg.RUNTIME.update(last_fill=time.time(),
                                                  last_fill_sym=sym)
                                await place_tp_trigger(c, pos, m)
                                state = "selling"
                            else:
                                state = "idle"
                                if pos.get("tag") == "VOLUME":
                                    sat["n"] += 1

                elif state == "selling":
                    sym = pos["symbol"]
                    m = meta[sym]
                    held, avail = rest_asset_balance(sym.split("-")[0])
                    price_est = pos.get("last_avg") or pos.get("ask_px") or Decimal(0)
                    if held > 0:
                        pos["seen"] = True
                    armed = (pos.get("tp_tid") is not None
                             or pos.get("oco_id") is not None)
                    working = armed and held <= 0
                    closed = False
                    if working:
                        tst = await trigger_state(c, pos)
                        if tst == "completed":
                            await cycle_done(sym, price_est)
                            closed = True
                        else:
                            working = tst != "canceled"
                            if not working:
                                pos["tp_tid"] = pos["oco_id"] = None
                    if closed:
                        pass
                    elif working:
                        pass
                    elif held <= 0 and not pos.get("seen"):
                        if now - pos.get("since", 0) < BALANCE_GRACE:
                            pass
                        else:
                            await cycle_done(sym, price_est)
                    elif held < m["min_qty"] or (price_est > 0 and
                                               held * price_est < m["min_notional"]):
                        if held > 0:
                            dust[sym] = held
                        await cycle_done(sym, price_est)
                    elif pos["sell_cid"] is None:
                        if armed:
                            pass
                        else:
                            pos["qty"] = min(pos.get("qty") or held, held)
                            placed = await place_sell(c, pos, meta)
                            if placed:
                                pos["too_small"] = False
                            elif pos.get("too_small"):
                                dust[sym] = held
                                notify("⚠️", "DUST",
                                       f"{sym} | {num(held)} left | too small to sell",
                                       wallet(sym.split("-")[0]))
                                pos, state = {}, "idle"
                    else:
                        st, cum, avg = await order_state(c, sym, pos["sell_cid"], m["scale"])
                        if avg and avg > 0:
                            pos["last_avg"] = avg
                        if st in TERMINAL:
                            if st == "rejected" and cum <= 0:
                                pos["no_postonly"] = True
                            pos["sell_cid"] = None
                            pos["canceling"] = False
                        elif pos.get("canceling"):
                            if any(o.get("clientOrderId") == pos["sell_cid"]
                                   for o in rest_open_orders().get("orders", [])):
                                try:
                                    await c.orders.cancel(key=ClientOrderId(pos["sell_cid"]),
                                                          symbol=sym)
                                except Exception:
                                    pass
                            else:
                                pos["sell_cid"] = None
                                pos["canceling"] = False
                        else:
                            bk = await book(c, sym, depth=10)
                            better = {pdec(a.price) for a in (bk.asks or [])
                                      if pdec(a.price) < pos["ask_px"]}
                            track = pos["better"]
                            for p in list(track):
                                if p not in better:
                                    del track[p]
                            for p in better:
                                track.setdefault(p, now)
                            aged = sum(1 for p, t0 in track.items()
                                       if now - t0 >= PERSIST_SECONDS * pos.get("time_mult", 1.0))
                            if aged >= BETTER_ASKS_LIMIT:
                                asks2 = [pdec(a.price) for a in (bk.asks or [])
                                         if pdec(a.price) > 0]
                                new_px = (min(asks2) if pos.get("usdc_mode") else min(asks2) - m["tick"]) if asks2 else None
                                amended = False
                                if new_px is not None and new_px != pos["ask_px"]:
                                    try:
                                        await c.orders.modify(
                                            key=ClientOrderId(pos["sell_cid"]),
                                            symbol=sym, new_price=new_px,
                                            behavior="amend_or_replace")
                                        pos["ask_px"] = new_px
                                        pos["better"] = {}
                                        pos["bail"] = True
                                        notify("🔄", "ASK CHASE",
                                               f"{sym} | {aged} better ask(s) held "
                                               f"{PERSIST_SECONDS:.0f}s | "
                                               f"amending to {num(new_px)}",
                                               wallet(sym.split("-")[0]))
                                        if chase_allowed(pos, now):
                                            chase_note(sym, CHASE_ASK_WEIGHT, now)
                                        amended = True
                                    except Exception as e:
                                        print("amend fell back to cancel:", repr(e),
                                              flush=True)
                                if not amended and new_px != pos["ask_px"]:
                                    try:
                                        await c.orders.cancel(key=ClientOrderId(pos["sell_cid"]),
                                                              symbol=sym)
                                    except Exception:
                                        pass
                                    notify("⚠️", "ASK BAIL-OUT",
                                           f"{sym} | {aged} better asks held "
                                           f"{PERSIST_SECONDS:.0f}s | re-asking under them",
                                           wallet(sym.split("-")[0]))
                                    if chase_allowed(pos, now):
                                        chase_note(sym, CHASE_BAIL_WEIGHT, now)
                                    pos["canceling"] = True
                                    pos["bail"] = True
                if now >= next_fees:
                    next_fees = now + FEES_REFRESH_SECONDS
                    await refresh_fees(c)
                    if not fees_seen and FEES:
                        fees_seen = True
                        s0 = next(iter(FEES))
                        notify("💱", "FEES LIVE",
                               f"VIP fee {FEES[s0][0]}% maker / "
                               f"{FEES[s0][1]}% taker",
                               f"gap floor {GAP_MIN_PCT}% | {len(FEES)} pairs "
                               f"| {wallet()}")
                if now >= next_dust:
                    next_dust = now + DUST_REFRESH_SECONDS
                    await refresh_dust(c, sweep=bool(dust))
                if now >= next_pnl:
                    next_pnl = now + PNL_REFRESH_SECONDS
                    await refresh_pnl(c)
                if now >= next_alerts:
                    next_alerts = now + ALERTS_REFRESH_SECONDS
                    await refresh_alerts(c)
                if DEADMAN_TIMEOUT > 0 and now - last_deadman >= DEADMAN_REFRESH:
                    last_deadman = now
                    await deadman_rearm(c)
                today = time.strftime("%Y-%m-%d", time.gmtime())
                if today != last_equity_day:
                    last_equity_day = today
                    await equity_report(c)
            except Exception as e:
                print("loop error:", repr(e), flush=True)
            await asyncio.sleep(POLL_SECONDS)
    finally:
        ws_stop.set()
        try:
            await asyncio.wait_for(asyncio.gather(ws_task), 3)
        except Exception:
            ws_task.cancel()
        await c.aclose()


def cli():
    if sys.argv[1:2] == ["setup"]:
        if __package__:
            from .setup import cli as setup_cli
        else:
            from setup import cli as setup_cli
        setup_cli()
        return
    missing = [k for k in ("POLYESTER_API_KEY_ID", "POLYESTER_ED25519_SEED")
               if not os.environ.get(k, "").strip()]
    if missing:
        print("missing credentials: " + ", ".join(missing)
              + " (put them in .env next to the bot or in the environment)")
        sys.exit(1)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
