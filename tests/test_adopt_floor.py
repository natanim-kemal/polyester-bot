"""The adoption floor skips balances too small to be worth selling.

Residual dust from past cycles used to be re-adopted at startup and sold
again, spamming ADOPT for amounts worth cents. Only balances worth at least
ADOPT_MIN_USD at the live bid are adopted; everything smaller is ignored.

Usage:  python tests/test_adopt_floor.py
Exit 0 = pass, Exit 1 = fail
"""

import os
import sys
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
    import monitor
except Exception as e:
    print("FAIL cannot import monitor:", repr(e))
    sys.exit(1)

D = Decimal
worth = monitor.worth_adopting

check("a balance worth $4.99 is left alone", not worth(D("4.99"), D("1")),
      "4.99")
check("a balance worth exactly $5 is adopted", worth(D("5"), D("1")), "5")
check("0.07 WLD at $0.75 is dust", not worth(D("0.07"), D("0.75")),
      str(D("0.07") * D("0.75")))
check("an unpriceable balance waits", not worth(D("10"), D("0")))
check("the floor is on by default", monitor.ADOPT_MIN_USD == D("5"),
      str(monitor.ADOPT_MIN_USD))

monitor.ADOPT_MIN_USD = D("0")
check("a zero floor adopts everything", worth(D("1"), D("1")))
monitor.ADOPT_MIN_USD = D("5")

print()
print("PASS: adoption floor skips dust" if ok else "FAIL")
sys.exit(0 if ok else 1)
