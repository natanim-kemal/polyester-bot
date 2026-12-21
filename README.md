<div align="center">

<img src="https://raw.githubusercontent.com/natanim-kemal/polyester-bot/main/polyester-bot.webp" alt="Polyester" width="90" height="90" style="border-radius:50%;" />

# Polyester Gap Hunter

**Testnet market-making bot. One position at a time. Telegram alerts.**

</div>

Scans every USDT pair for spreads ≥ `GAP_MIN_PCT`, buys the bid, asks one tick under the
best offer - or falls back to market-making churn when spreads are below the fee bar, to
keep season volume up. Fees are live - read from the exchange (your VIP tier) every 30
minutes - so the gap floor and every cost line use the real rates, not a baked-in 0.20%.

## Install

```bash
npm install -g polyester-bot     # builds its own Python env on first run
polyester-bot setup              # wizard: key, Telegram, writes ~/.polyester-bot/.env
polyester-bot                    # trades testnet
```

Or from source:

```bash
git clone https://github.com/natanim-kemal/polyester-bot.git
cd polyester-bot
pip install -e .
polyester-bot setup
```

or straight from the release tag:

```bash
pip install "polyester-bot @ git+https://github.com/natanim-kemal/polyester-bot.git@v1.4.0"
```

The wizard asks for your API key id + Ed25519 seed, derives the account id itself, and
verifies the exchange and Telegram before writing anything.

## How it works

- **Fees are live** - read from the exchange every 30 min; the gap floor follows them
  (`2 x maker + 0.01` margin, `0.11%` at VIP3). Set `GAP_MIN_PCT` to pin it.
- **Gap mode** - buys the bid, asks under the offer, bot chasing every 2s:
  two contiguous lines per action, Telegram alerts on fills, skips, milestones.
- **Chase (both sides)** - orders are **amended** one tick past a competing ask/bid
  (atomic, order id kept), cancel only when the amend cannot. Chase score halves hourly;
  pairs above 0.75 are parked. A cycle must live 3 minutes before it can add any chase score.
  Bail-out re-asks rest one tick under the best ask, except `BAIL_TAKER` pairs
  (default SHIB, DOGE, BONK) which take the bid for a guaranteed fill. A parked pair
  that sits in the calm top-3 for five straight minutes is released and its score resets.
- **Volatility index** - per-asset top-of-book churn from the WS feed (changes/min
  over a 10-minute window); candidates rank calmest-first, ties by gap, shortlist of 3.
- **Volume fallback** - if no gap beats the fee bar, a volume cycle at the fee bar (expected to lose a few basis points per round-trip); always taker on both sides, so it fills and counts toward VIP with no resting orders.
- **Dead-man switch** - `cancel_all_after` re-arms every 60s; if the VM freezes/dies,
  the exchange cancels everything itself.
- **Freeze-resilient** - sandbox pause stops the guest clock; wall-vs-monotonic skew
  >`FREEZE_SECONDS` triggers a full re-sync (cancel own orders, adopt balances).
- **Server-side exits** - `TP_TRIGGER_PCT` / `STOP_TRIGGER_PCT` arm the exchange itself
  (one leg, or an OCO with both), so the position is sold even when the bot is frozen.
- **Dust sweep** - balances worth less than `ADOPT_MIN_USD` at boot are converted to
  `DUST_TARGET_ID`; anything adoptable is left for the bot to trade.

## Configuration

Everything tunable lives in `bot/.env` (created by `setup`) and documented there.
The ones that matter most:

| Key | Default | Meaning |
|---|---|---|
| `GAP_MIN_PCT` | fee-driven (`0.11`) | spread to take in gap mode |
| `DEPTH_MIN_USD` | `50` | min depth each side to enter |
| `ADOPT_MIN_USD` | `5` | min balance value to adopt at startup |
| `BETTER_ASKS_LIMIT` / `BIDS_LIMIT` | `1` | better prices beating ours to trigger a chase |
| `PERSIST_SECONDS` | `60` | how long those must hold |
| `SAT_PENNY_AFTER` / `SAT_TAKER_AFTER` | `2` / `4` | fallback-ladder triggers |
| `FALLBACK_BUY_TIMEOUT` | `60` | fallback buy timeout on the ladder |
| `DEADMAN_TIMEOUT` | `120` | silent deadline before the exchange cancels everything |
| `FREEZE_SECONDS` | `300` | wall-vs-monotonic skew that counts as a paused sandbox |
| `TP_TRIGGER_PCT` | `0` | optional server-side take-profit, alone or as the OCO take-profit leg |
| `STOP_TRIGGER_PCT` | `0` | optional server-side stop-loss, alone or as the OCO stop leg |
| `DUST_SWEEP` | `1` | convert sub-$5 balances the bot cannot adopt when it boots |
| `DUST_TARGET_ID` | `1` | asset id the dust converts to (`1` = USDT) |
| `FAIR_MAX_DRIFT_PCT` | `2` | index-vs-candle drift above which the index sets the fair price |

## Alerts

Every alert is 1 header + 1 fact line + 1 money line (`🟢 BUY` / `🔵 ASK` / `✅ CYCLE DONE` /
`🏆 MILESTONE`). Telegram gets everything; journal keeps a copy too. The VIP volume reading
is on demand via `/volume`; only the boot reading and milestone crossings still alert.

## Telegram commands

The bot answers these in `TELEGRAM_CHAT_ID` only. Ask whenever you want a reading; no
automatic volume heartbeat floods the chat.

| Command | Reply |
|---|---|
| `/volume` | VIP 30d settled volume, next milestone, API snapshot time, reading age |
| `/vol` | volatility index per pair, calmest first, shortlist marked |
| `/chase` | every tracked pair's chase score and remaining park time |
| `/status` | loop heartbeat (`ok` / `slow` / `stuck`), state, position, open orders, uptime, last cycle and fill |
| `/balance` | USDT plus every held asset marked at mid |
| `/fees` | maker/taker, gap floor, pair count, VIP tier |
| `/pnl` | today and 7d realised P&L, fees, volume, return, drawdown |
| `/dust` | balances too small to adopt, eligibility, sweep target and fee |
| `/alerts` | armed and triggered server-side price alerts |
| `/alert` | `/alert SYMBOL above\|below PRICE` arm a server-side price alert |
| `/unalert` | `/unalert ALERT_ID` cancel one |
| `/help` | the list |

No reply means the process or host is down; nothing runs outside the bot. The bot
registers this list with Telegram at boot, so typing `/` opens the same menu.

## Verify

```bash
for t in tests/test_*.py; do python "$t" || exit 1; done
```

## Release history

- **v1.4.0** - polyester-sdk 0.35.0 (0.34 feature set plus continued API access): emergency dump on 20%
  dislocation, `/stop` and `/start` with 24h persisted halt, fair-price and whole-book depth guards for gap
  trades, USDC-only `/usdc-mode` with fee-buffered sizing and live toggle, spike setups from whole-book
  liquidity, 5 USDT adopt floor, OCO take-profit/stop-loss exits, index-price fair price guard, dust sweep at
  boot, `/pnl` from the exchange's P&L and trading statistics, server-side price alerts (`/alert`, `/unalert`,
  `/alerts`), trigger sweeps on stop/freeze, stale `gap1-` triggers cleaned on re-sync, and simplified
  scheduled keepalive.
- **v1.3.0** - on-demand Telegram commands (/volume /vol /chase /status /balance /fees /help, slash-menu registered),
  volume fallback trades taker both sides, least-lossy (narrowest-spread) volume picks, chase park released after
  five calm minutes with score reset, buy chase backs off a persist window on failure, VIP quality
  reported on /volume, trailing-zero pairs (SHIB/DOGE/BONK) bail out at the bid for a guaranteed fill.
- **v1.2.0** - live VIP fee rates, buy-side chase with atomic amend, websocket orderbook,
  liquidity-aware fallback, dead-man switch, daily equity line, opt-in TP triggers,
  orphan/cycle fixes (found on the live book: 500M SHIB stuck).
- v1.1.0 - guided setup wizard; test suites; scanner + re-sync.

## License

MIT
