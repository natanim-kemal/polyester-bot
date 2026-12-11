"""Dust sweep: only balances the bot can never adopt get converted.

The exchange quotes and converts every eligible balance at once, so the sweep
is safe only when all of them sit under ADOPT_MIN_USD. Covers:

  1. all eligible balances under the floor -> one quote, one convert,
  2. any eligible balance at or above the floor -> nothing converted, said once,
  3. an unpriceable balance -> no conversion (fail closed),
  4. DUST_SWEEP=0 -> read only, never convert,
  5. a key without CONVERT_DUST -> sweeps stay off for the session,
  6. an unreadable dust list -> error cached, no exception,
  7. the read-only refresh never quotes.

Usage:  python tests/test_dust.py
Exit 0 = pass, Exit 1 = fail
"""

import asyncio
import os
import sys
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "bot"))

ok = True


def check(label, good, detail=""):
    global ok
    ok = ok and good
    print("%-6s %s%s" % ("PASS" if good else "FAIL", label,
                         (" -> " + detail) if detail else ""))


try:
    import monitor
except Exception as e:
    print("FAIL cannot import monitor:", repr(e))
    sys.exit(1)

NOTES = []
monitor.notify = lambda emoji, action, *lines: NOTES.append((action, lines))
monitor.ADOPT_MIN_USD = Decimal("5")
monitor.DUST_SWEEP = True
monitor.DUST_TARGET_ID = 1
monitor.ASSETS.clear()
monitor.ASSETS.update({1: "USDT", 3: "BTC"})


def bal(asset_id, value, eligibility="eligible"):
    return type("B", (), {"asset_id": asset_id, "quantity": Decimal("1"),
                          "eligibility": eligibility, "usd_value": value})()


class DustAPI:
    def __init__(self, balances, quote_error=None, list_error=None):
        self.balances = balances
        self.quote_error = quote_error
        self.list_error = list_error
        self.quotes = 0
        self.converts = []

    async def list_balances(self, target_asset_id=0):
        if self.list_error:
            raise RuntimeError(self.list_error)
        gross = sum(b.usd_value or Decimal(0) for b in self.balances)
        return type("D", (), {
            "balances": self.balances, "target_asset_id": 1, "targets": [1],
            "fee_bps": 200, "gross_usd": gross, "payout": None,
            "target_available": True})()

    async def quote(self, target_asset_id):
        if self.quote_error:
            raise RuntimeError(self.quote_error)
        self.quotes += 1
        return type("Q", (), {
            "quote_id": "q1", "expires_at": None, "target_asset_id": 1,
            "fee_bps": 200, "gross_usd": Decimal("2.5"),
            "payout": Decimal("2.45"), "balances": self.balances,
            "prices": []})()

    async def convert(self, quote_id=None, idempotency_key=None):
        self.converts.append((quote_id, idempotency_key))
        return type("C", (), {"state": "processing"})()


class C:
    def __init__(self, dust):
        self.dust_conversions = dust


def fresh():
    monitor.DUST.clear()
    monitor.DUST.update(rows=[], at=0.0, denied=False, gross=Decimal(0),
                        fee_bps=0)
    NOTES.clear()


fresh()
api = DustAPI([bal(3, Decimal("2.5"))])
asyncio.run(monitor.refresh_dust(C(api), sweep=True))
check("sub-floor dust gets one quote and one convert",
      api.quotes == 1 and len(api.converts) == 1
      and api.converts[0][0] == "q1", str(api.converts))
check("the conversion is reported",
      any(action == "DUST CONVERTED" for action, _ in NOTES), str(NOTES))
check("the render cache carries the balance",
      len(monitor.DUST["rows"]) == 1
      and monitor.DUST["fee_bps"] == 200)

fresh()
api = DustAPI([bal(3, Decimal("0.5")), bal(6, Decimal("6"))])
asyncio.run(monitor.refresh_dust(C(api), sweep=True))
check("an adoptable balance blocks the sweep",
      api.quotes == 0 and not api.converts)
check("the blocking balance is named once",
      [a for a, _ in NOTES].count("DUST HELD") == 1, str(NOTES))
asyncio.run(monitor.refresh_dust(C(api), sweep=True))
check("the held notice is not repeated",
      [a for a, _ in NOTES].count("DUST HELD") == 1, str(NOTES))

fresh()
api = DustAPI([bal(3, None)])
asyncio.run(monitor.refresh_dust(C(api), sweep=True))
check("an unpriceable dust balance fails closed",
      api.quotes == 0 and not api.converts)

fresh()
monitor.DUST_SWEEP = False
api = DustAPI([bal(3, Decimal("2.5"))])
asyncio.run(monitor.refresh_dust(C(api), sweep=True))
check("DUST_SWEEP=0 reads without converting",
      api.quotes == 0 and not api.converts
      and len(monitor.DUST["rows"]) == 1)
monitor.DUST_SWEEP = True

fresh()
api = DustAPI([bal(3, Decimal("2.5"))],
              quote_error="missing scope CONVERT_DUST")
asyncio.run(monitor.refresh_dust(C(api), sweep=True))
check("a denied scope turns the sweep off",
      monitor.DUST["denied"] and any(a == "DUST SWEEP OFF" for a, _ in NOTES))
asyncio.run(monitor.refresh_dust(C(api), sweep=True))
check("a denied scope is not retried", api.quotes == 0)

fresh()
api = DustAPI([], list_error="Dust/ListBalances refused")
asyncio.run(monitor.refresh_dust(C(api), sweep=True))
check("an unreadable dust list is cached, not raised",
      "refused" in (monitor.DUST.get("error") or ""))

fresh()
api = DustAPI([bal(3, Decimal("2.5"))])
asyncio.run(monitor.refresh_dust(C(api), sweep=False))
check("a read-only refresh never quotes",
      api.quotes == 0 and not api.converts
      and len(monitor.DUST["rows"]) == 1)

print()
print("PASS: the dust sweep only converts what the bot cannot adopt"
      if ok else "FAIL")
sys.exit(0 if ok else 1)
