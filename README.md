# Simple Avellaneda–Stoikov Market Maker

A learning project for understanding market microstructure on QuantConnect (LEAN, Python). The algorithm keeps a buy order (bid) and a sell order (ask) around the current price. It tries to earn the gap between them while limiting how much stock it gets stuck holding.

> **Status:** research only. Every result below is a backtest. The backtest leaves out queue position, partial fills and cancel latency, all of which make results look better than live trading would. Paper trade before going anywhere near real money.

Files:
- `main.py`: the whole algorithm, to paste into a QuantConnect cloud project
- `config.json`: parameter defaults (set the same names in the QC cloud **Parameters** panel)

---

## 1. Running it

1. Create a Python project in the QuantConnect cloud IDE and paste `main.py` over the default file.
2. In **Parameters**, set at least `asset_type`, `ticker`, `start_date`, `end_date` and `cash` (see the [recommended equity config](#7-recommended-equity-config)).
3. Run a backtest. At the end, open the **Logs** tab and look for the `RESULT |`, `MARKOUT |` and `DAY |` lines (see [Reading the output](#6-reading-the-output)).

Start with a short window (one week) when trying a new ticker. Tick-resolution runs are slow, and a long run with lots of requotes can hit QuantConnect's order limit.

---

## 2. How it works, in plain steps

Every time new market data arrives (throttled by `quote_interval_ms`), the algorithm does the following.

### Step 1: Find the center price
```
mid = (best bid + best ask) / 2
```
With `price_reference: micro`, it uses the size-weighted **micro-price** instead, which leans toward the side with fewer shares waiting:
```
micro = (bid × ask_size + ask × bid_size) / (bid_size + ask_size)
```

### Step 2: Measure volatility (sigma)
Every `vol_sample_seconds` (60 s) the mid is recorded. **sigma** is the standard deviation of the change in mid between samples, in dollars, over the last `vol_window` (60) samples. With the defaults, that's "how much the price typically moves per minute, measured over the last hour."

For equities, samples restart each morning so the overnight gap isn't counted as a one-minute move. Until the new window fills, the previous day's sigma is used.

### Step 3: Nudge the center for inventory (the reservation price)
```
q           = shares held − target_qty          (how far you are from your neutral position)
reservation = center − q × gamma × sigma² × horizon_samples
```
- **Long (q > 0):** the reservation moves **down**, so your ask gets closer to the market (sells sooner) and your bid moves away (buys less).
- **Short (q < 0):** it moves **up**.
- **`gamma`** sets how strongly you lean. Low means patient (more profit per trade, longer holds); high means impatient (quick exits, less profit).
- **`horizon_samples`** multiplies `gamma`. Leave it at 60 and tune `gamma` instead.

### Step 4: Choose how far apart to quote (the half-spread)
```
half = max(min_half_spread_bps × mid,  spread_vol_mult × sigma)
```
Quotes widen when the market is jumpy, but never get closer than the floor. The floor must cover the fee per fill; the algorithm checks this at startup and stops with an error if it doesn't.

### Step 5: Place the quotes
```
bid = reservation − half     (rounded down to the price tick)
ask = reservation + half     (rounded up to the price tick)
```
Then these safety rules are applied:
- **Never cross the market:** bid < best ask, ask > best bid.
- **`stay_outside_spread: true`:** bid ≤ best bid and ask ≥ best ask, so you never jump ahead of existing orders.
- **Inventory cap:** if |q| ≥ cap, don't quote the side that would grow the position.
- **`fill_cooldown_seconds`:** after a bid (ask) fill, don't bid (offer) again for that long.
- **`max_hold_minutes`:** once a position has been open this long (timed from the fill that opened it; adding to it doesn't reset the clock), stop normal quoting and only work the reducing side at the best bid/ask, the same as the 3:30 unwind, until flat. These fills are counted as "Max hold fills".
- **Crypto only (cash account):** a bid needs enough USD and an ask needs enough coins.

### Step 6: Requote only when needed
The broker can't modify an order, so a requote is cancel plus a new order. It only happens when the ideal price has moved more than `requote_bps` from the resting order, or the size changed.

### Worked example (V)
Mid $345.00, sigma $0.20 per minute, holding 42 extra shares (q = +42), `gamma` 0.001, `horizon_samples` 60, `spread_vol_mult` 2.0, `min_half_spread_bps` 10:

| Step | Calculation | Result |
|---|---|---|
| Skew | 42 × 0.001 × 0.20² × 60 | $0.10 |
| Reservation | 345.00 − 0.10 | $344.90 |
| Half-spread | max(0.0010 × 345 = $0.345, 2.0 × 0.20 = $0.40) | $0.40 |
| Bid | 344.90 − 0.40, rounded down | **$344.49** |
| Ask | 344.90 + 0.40, rounded up | **$345.30** |

Because you're long, both quotes moved down 10 cents: the ask is 30 cents above the mid instead of 40, so the excess shares sell sooner.

### Daily schedule (equities only)
| Time (ET) | What happens |
|---|---|
| 9:30 + `open_delay_minutes` | Quoting starts (volatility samples restart) |
| close − `unwind_minutes` (3:30) | **Unwind:** only the side that reduces inventory is quoted, at the best bid/ask (as a maker), following it tick by tick |
| close − `close_minutes` (3:50) | All quotes cancelled; anything still held is closed with a market order |

Crypto trades 24/7 with no schedule.

### Setup (first valid quote)
- Buys `target_split` of capital as the neutral holding (`target_qty`) with a market order. Crypto needs this, because a cash account can't sell coins it doesn't hold. Equities default to 0 and start flat.
- Converts `order_frac` and `inventory_cap` (fractions of capital) into shares or coins at the starting price. They stay fixed for the run.
- Asks the broker's fee model what one quote fill costs and checks that against `min_half_spread_bps`.

---

## 3. Fill model: how backtest fills are decided

QuantConnect has no order-book depth or queue position, so a custom fill model decides when a resting quote counts as filled. It checks trades and quotes that arrived **after** the order was placed (plus `latency_ms`):

| `fill_mode` | A buy at price P fills when… | Meaning |
|---|---|---|
| `touch` | a trade prints **at or below** P, or the ask reaches P | Optimistic upper bound: assumes you're first in the queue |
| `trade_through` | a trade prints **strictly below** P, or the ask drops below P | Conservative: the whole queue at P must have been used up |

Sells mirror this. Every fill is assumed to be the **full order at the limit price**.

**Realism settings:**
- **`resolution: tick`:** checks individual trades and quote updates (timestamps are microsecond-precise) instead of one-second bars. Strongly recommended for equities.
- **`lit_trades_only: true` (equities, tick only):** ignores trades reported by FINRA (exchange code `D`), i.e. off-exchange trades from dark pools and wholesalers. These never touch an order resting on an exchange, and without the filter they create fake fills.
- **`confirm_with_quotes` (default false):** a trade print alone no longer fills a quote; the real market must back it. A buy counts only if the market ask came down to our limit, or our limit was at or above the market bid (we were the best bid, so a seller would have hit us first). Sells are mirrored. **Why:** UNH Apr–May (`FILL |` log, 71 fills): 28 fills came from negotiated block prints on NYSE Chicago (exchange `M`, condition `28000000`, 1,000 to 2.5 million shares) priced away from the market, while our quote was never the best price. Those averaged +19.7 bps "edge" at 0s, against +6 to +9 bps for the other 43, which were normal small prints while our quote was the best bid/ask. Results before this option existed include such fake fills. Each quote fill logs a `FILL |` line (trigger print, exchange, sale condition, market bid/ask, whether the market backed it), and `MARKOUT SPLIT |` lines compare backed fills with print-only fills.
- **`use_nbbo` (default true; equities, tick only):** rebuilds the national best bid/offer from each exchange's latest quote tick (highest bid, lowest ask across exchanges) and uses it for the mid, sigma, quotes, markouts and fill checks. Quote ticks arrive one exchange at a time, and the security's own bid/ask is just the latest tick's, so it mixes exchanges: in the UNH Apr–May fill log its spread had a median of 16 bps and was sometimes crossed. A crossed book drops the older crossing quote as stale. The run log prints the average market spread while quoting, as a check. Not covered: end-of-day flatten market orders still fill at LEAN's own bid/ask, and `price_reference: micro` still uses the security's sizes.
- **`latency_ms`:** an order can only fill on data arriving at least this long after it was sent. 100 ms didn't hurt V, because quotes rest far away for minutes.

**Not modelled (all make results look better than live):**
- Queue position and partial fills
- Cancel latency: a stale quote can't be hit while its cancel is in flight
- Exchange rebates: these would *help* live, since IB tiered pricing passes on maker rebates

---

## 4. Parameters

All parameters are strings in `config.json` or the QC Parameters panel. bps = basis points (1 bp = 0.01%).

### Market and data
| Parameter | Default | What it does |
|---|---|---|
| `asset_type` | `crypto` | `crypto` = Kraken, cash account, post-only orders, 0.16% maker fee. `equity` = US stock, Interactive Brokers fees, margin account (can short), flat at the close |
| `ticker` | `XMRUSD` / `SPY` | Symbol to trade |
| `start_date`, `end_date` | `2017-01-01`, today | Backtest window (`YYYY-MM-DD`) |
| `cash` | `10000` | Starting capital in USD. Equities need about $100k so the $1 minimum commission stays small per fill |
| `resolution` | `second` | `second` or `tick`. Use `tick` for equities |
| `quote_interval_ms` | `0` | Minimum time between repricings. 250 keeps tick runs fast; fills are still checked on every tick |

### Sizing and inventory
| Parameter | Default | What it does |
|---|---|---|
| `order_frac` | `0.025` | Size of each quote as a fraction of capital. Bigger orders make the fixed $1 fee smaller in bps, but each bad day costs more |
| `inventory_cap` | `0.25` | Maximum position away from neutral, as a fraction of capital. At the cap, the side that would grow it isn't quoted (see [The inventory cap](#the-inventory-cap-how-many-orders-can-stack)) |
| `target_split` | `0.5` crypto / `0` equity | Fraction of capital held as the neutral position |

### Quoting
| Parameter | Default | What it does |
|---|---|---|
| `price_reference` | `mid` | `mid` or `micro` (size-weighted center). Micro hurt on V; keep `mid` |
| `spread_vol_mult` | `2.0` | Quote distance from center, as a multiple of sigma. Higher means fewer, better fills but longer holds |
| `min_half_spread_bps` | `20` | Closest a quote may ever be to the center. Must be ≥ the fee per fill |
| `gamma` | `0.02` | How strongly quotes lean to get rid of inventory. Set it so the setup log's "skew at inventory cap" reads about 4–8 bps (see [Setting `gamma`](#setting-gamma)). 0.0005 did this for V and CSCO at the recommended size |
| `horizon_samples` | `60` | Multiplies `gamma`; leave as is |
| `vol_sample_seconds` | `60` | How often the mid is recorded for sigma |
| `vol_window` | `60` | How many samples sigma uses |
| `requote_bps` | `5` | How far the ideal price must move before an order is replaced |
| `stay_outside_spread` | `false` | Never quote inside the market's best bid/ask |
| `fill_cooldown_seconds` | `0` | Pause before re-quoting a side that just filled |
| `max_hold_minutes` | `0` | Exit any position held this long at the best bid/ask (0 = off). 30 cut profit on V; leave off |

### Session (equities)
| Parameter | Default | What it does |
|---|---|---|
| `open_delay_minutes` | `5` | Minutes after the open before quoting. The opening hour had the weakest fills on V; 30 worked best |
| `unwind_minutes` | `30` | Minutes before the close to start the limit-order unwind (0 = off) |
| `close_minutes` | `10` | Minutes before the close to cancel quotes and close any remainder with a market order |
| `flatten_at_close` | `true` | Close the position every day (no overnight holding) |

### Fill realism and diagnostics
| Parameter | Default | What it does |
|---|---|---|
| `fill_mode` | `touch` | `touch` (optimistic) or `trade_through` (conservative). Use `trade_through` |
| `lit_trades_only` | `true` | Ignore off-exchange (FINRA `D`) trades. Equities, tick only |
| `confirm_with_quotes` | `false` | Only fill when the real market backs it (quote reached us, or we were the best bid/ask). Ignores off-market block prints. Use `true` |
| `use_nbbo` | `true` | Use the best bid/ask across exchanges instead of the latest single-exchange quote. Equities, tick only |
| `latency_ms` | `0` | Simulated order latency. Use 100 for realism |
| `markout_seconds` | `10,60` | Horizons for markout scoring. `10,60,300,1800` shows whether the edge lasts 5 and 30 minutes |

---

## 5. How profit is calculated

All numbers are in USD, measured from the moment setup finishes.

### The four pieces
```
total = spread + inventory + hold − fees
```

| Piece | Formula | Plain meaning |
|---|---|---|
| **spread** | Σ over quote and unwind fills of (mid at fill − fill price) × signed qty | Paper profit at the instant of each fill: did you buy below / sell above the market at that moment? |
| **inventory** | total − spread − hold + fees | What the price did to you while you held shares, including the cost of market-order close-outs |
| **hold** | target_qty × (mid now − mid at setup) | Gain or loss on the neutral holding (0 for equities, which start flat) |
| **fees** | sum of all fees after setup | Equities: IB $0.005/share, **$1 minimum**, 0.5% maximum per order. Crypto: Kraken 0.16% maker, 0.26% taker |

Signed qty is + for buys and − for sells, so buying below the mid and selling above it both count as positive spread.

### Why spread alone is not profit
Spread is profit **if the price froze at the moment of the fill**. It doesn't freeze. Example round trip, 37 shares:

| Time | Event | Spread booked |
|---|---|---|
| 10:00:00 | Bid fills at $124.95, mid $125.00 | +$0.05 × 37 = +$1.85 |
| 10:00:10 | Price drops; mid now $124.80 | |
| 10:02:00 | Ask fills at $124.85, mid $124.80 | +$0.05 × 37 = +$1.85 |

```
spread    = +$3.70
inventory = (124.80 − 125.00) × 37 = −$7.40   ← the price fell while you held
fees      = −$2.00
total     = −$5.70   (= actually bought at 124.95, sold at 124.85, minus fees)
```
Only **spread + inventory − fees** is real profit.

### Markouts: real edge per fill
A **markout** scores each quote fill against the mid **h seconds later**:
```
markout_h = (mid at fill time + h − fill price) × signed qty
```
reported as average **bps per fill** (markout ÷ order value × 10,000).

| Horizon | What it tells you |
|---|---|
| 0 s | Same as spread: paper edge |
| 10 s / 60 s | Edge left after the market reacts, i.e. what a fill is really worth |

**The key test:** 60 s markout per fill vs fee per fill.
- **60 s markout well above the fee:** real edge (V: +7.5 bps vs 0.7 bps fee).
- **Markout falls to about 0 or below within seconds:** you're being **picked off** (adverse selection): fills happen because someone knows the price is about to move through you (IHG, DOCU).

Add longer horizons with `markout_seconds: 10,60,300,1800`. They matter here because positions are typically held 1–2 hours: if the 5- and 30-minute markouts fall towards 0, holding is a coin flip and losses show up in **inventory** (V, Oct–Nov 2025). If they stay up or grow, prices are bouncing back after your fills and holding pays (V Jul–Aug, CSCO Oct–Nov).

### Converting dollars to bps
```
bps per fill = (USD ÷ number of fills) ÷ order value × 10,000
fee per fill = $1 ÷ order value × 10,000          (equities, small orders)
```
For example, $1 on a $14,500 order is 0.7 bps.

### Ignore QuantConnect's Sharpe ratio
QC compares returns with the risk-free rate. A market maker earning +0.4% a quarter on $100k shows a hugely negative Sharpe even when the market making is working. Judge runs with the breakdown and markouts above.

---

## 6. Reading the output

At the end of each run, the Logs tab shows:
```
setup: target_qty=0.0 order_qty=42.0 cap=72.3 fee_per_fill=0.7bps setup_cost=0.00
skew at inventory cap = 11.3 bps of mid (scale gamma to tune)
Off-exchange trades skipped by the fill model: 13293470 (all-ticks cache read ok)
RESULT | symbol | fill_mode | total | spread | inventory | hold | fees | bid fills | ask fills | unwind fills | flatten fills | setup cost |
RESULT | V | trade_through | 738.08 | 708.12 | 99.96 | -0.00 | 70.00 | 27 | 19 | 24 | 0 | 0.00 |
MARKOUT | horizon | fills scored | avg bps per fill | total USD |  (fee per fill 0.7 bps, 46 quote fills)
MARKOUT | 0s | 46 | +10.06 | ... |
MARKOUT | 10s | ... | +7.03 | ... |
MARKOUT | 60s | ... | +7.51 | ... |
```
The setup and skew values in the first two lines are illustrative; the rest are from the V run.

- **unwind fills:** positions closed passively before the close (good).
- **flatten fills:** positions closed with a market order at 3:50 (costs the spread plus a fee).
- **Off-exchange trades skipped:** a count of times off-exchange trades were ignored. It counts the same trade more than once, so it isn't the number of distinct trades. It just confirms the filter is working.

For equities there's also one line per trading day (and a **Daily** chart with the same values), to check whether winning days are the volatile ones:
```
DAY | 2025-10-01 | sigma avg 2.85 | sigma first 3.10 | range 92 | fills 2 | pnl -141.74 |
```
(Illustrative numbers.)
- **sigma avg:** the day's average volatility, in bps of the price per minute. It uses the whole day, so you can't know it in advance.
- **sigma first:** the first volatility reading of the day, about an hour after quoting starts. A live filter could use this.
- **range:** the day's high minus low, in bps.
- **pnl:** the change in equity that day, after fees.

Charts: **PnL** (running totals of each piece), **Markouts** (running USD at each horizon), **Inventory** (position vs cap), **Fills**, **Daily** (per-day sigma, range, fills and PnL).

---

## 7. Recommended equity config

The best-supported settings so far. They were tuned on V (Jul–Sep 2025) and checked on V for Apr–May and Oct–Nov 2025, and on CSCO and KO.

```
asset_type: equity          cash: 100000
resolution: tick            fill_mode: trade_through
lit_trades_only: true       quote_interval_ms: 250       latency_ms: 100
price_reference: mid        spread_vol_mult: 2.0         min_half_spread_bps: 10
open_delay_minutes: 30      unwind_minutes: 30           close_minutes: 10
order_frac: 0.35 (V, ~100 shares) / 0.20 (CSCO)
inventory_cap: 1.5 × order_frac   (max 2 orders one way: 0.525 / 0.30)
gamma: 0.0005               (check the log: skew at inventory cap ≈ 4–8 bps)
max_hold_minutes: 0         markout_seconds: 10,60,300,1800
```

### Why each choice
| Setting | What the runs showed | Choice |
|---|---|---|
| `price_reference` | micro added poor opening-hour fills (60 s markout +3.1 bps vs +5.3 for mid) | `mid` |
| `spread_vol_mult` | 1.5: total and markouts dropped. 2.5: better fills but 141-min holds and worse inventory | `2.0` |
| `min_half_spread_bps` | On V the floor sets the distance on most days (2σ ≈ 7 bps < 10). KO at 5 bps doubled fills but halved the edge per fill. CSCO with a 3 bp floor: +$910 in Oct–Nov (2σ ≈ 10 bps, so the floor didn't bind) but −$164 in Jul–Aug (calmer, quotes came in to 2–4¢, 60 s markout +0.75) | `10` for every stock |
| `open_delay_minutes` | 5: many weak opening fills. 60: best fills but too few. 30: best total | `30` |
| `unwind_minutes` | limit close-out at the best bid/ask. On V it closes most positions; on CSCO (thick 1¢ book) it rarely fills and the 3:50 market flatten does the work | `30` |
| `order_frac` | about $30–35k per order keeps the fee under 1 bp; 100+ shares is a round lot | 0.35 V / 0.20 CSCO |
| `inventory_cap` | 2 orders max was the shape of the best runs; 3 orders (cap 0.95) was only tested with a bad `gamma` | 1.5 × `order_frac` |
| `gamma` | 0.001 at 98 V shares: 12-min holds, −$786 inventory. 0.0005: 2-hour holds, inventory ≈ 0, +$1,470 | `0.0005` |
| `max_hold_minutes` | 30: V Jul–Aug +$1,024 vs +$1,792 without; Oct–Nov −$6 vs +$9 | off |
| `latency_ms` | 100 ms: V Jul–Aug +$1,818 vs +$1,792 at 0 ms (it lost only weak back-to-back fills) | `100` |

### Setting `gamma`
The lean in bps works out as:
```
skew (bps) = inventory_cap × capital × gamma × (volatility in %)² × horizon_samples
```
The **share price cancels out**. A higher price means fewer shares, and the two effects offset, so the same `gamma` works whatever the stock costs that quarter. What changes the skew is the stock's **% volatility**: it's stronger in jumpy markets and gentler in calm ones. That's the intended Avellaneda–Stoikov behaviour, so **don't re-tune `gamma` each quarter**.

Recipe for a new stock:
1. Start with `gamma` 0.0005 and run once.
2. Read `skew at inventory cap = X bps` near the top of the log.
3. If X is outside 4–8: `new gamma = old gamma × 5 ÷ X`.
4. Lock that value for the stock across all periods. Re-check only if `order_frac`, `inventory_cap` or `cash` changes.

The log line is a single reading from the first hour of the run: V showed 4.6 on Jul 1 and 7.9 on Oct 1 with the same `gamma`, because Oct 1 was more volatile. Don't chase decimals.

V and CSCO have similar % volatility (~4–5 bps per minute), so 0.0005 gives both about 5 bps. A much calmer stock (KO) would need a higher `gamma` for the same lean.

### Scaling `order_frac` on the same stock
Order size is a **risk dial, not an edge**: profit and bad days scale together, and the edge per fill in bps stays the same. When changing size by a factor k on the same stock:

| Parameter | Change |
|---|---|
| `order_frac` | × k |
| `gamma` | ÷ k (keeps shares per order × `gamma` constant) |
| `inventory_cap` | × k (keeps the number of orders under the cap constant) |

V, Jul–Sep 2025, rescaled this way: 0.10 / 0.002 → +$436; 0.15 / 0.0013 → +$669; 0.20 / 0.001 → +$904 (holds, markouts and winning days nearly identical). Changing size without rescaling `gamma` (0.35 / 0.001) turned the strategy impatient: 12-min holds and −$786 inventory.

Fee check: IB charges $0.005/share with a **$1 minimum**. Below 200 shares you pay the minimum, so on an expensive stock smaller orders cost more in bps (V: 98 shares = 0.3 bps, 28 shares = 1.0 bps). Keep `fee_per_fill` in the setup log under about 1 bp.

### The inventory cap: how many orders can stack
At most one bid and one ask rest at any time. The cap limits how many **fills in a row in one direction** are allowed. Before posting a bid the algorithm checks "position < cap"; once that's false it stops bidding and only offers to sell (mirrored when short).
```
inventory_cap = order_frac × (max orders − 0.5)
```
| Max orders one way | Cap with `order_frac` 0.35 |
|---|---|
| 1 | 0.175 |
| 2 | 0.525 |
| 3 | 0.875 |

The −0.5 keeps the limit between two order counts, so price drift during the run can't add or remove an order. The cap is converted to shares once at the start.

### Limits on scaling up
In this backtest every order is assumed to fill completely at its price, so bigger orders always look better. Live, large orders fill less often and at worse times, losses scale with profit, and the fee benefit stops at about 200 shares. More capital is better spent on **more stocks** than on bigger orders on one.

---

## 8. Results so far

All runs: tick resolution, trade_through, exchange trades only. Fills are quote fills (bid + ask). Markouts are 60 s, per fill.

### Crypto (Kraken)
| Run | Total | Notes |
|---|---|---|
| ETH, 1 month, second resolution, $100k | +$252 | Market making alone −$668; spread −1.3 bps/fill vs 16 bps fee; profit was just ETH rising |
| ETH, 7 days, tick, $10k | −$15 | Spread +0.6 bps/fill vs 16 bps fee; −$71 inventory in a trending week |
| XMR | loss | Fees larger than the edge |

**Conclusion:** at retail fees (0.16%) crypto market making can't work. Parked.

### Equities: early tuning (V, Jul–Sep 2025 unless noted)
| Ticker / period | Key settings | Fills | 60 s | Total |
|---|---|---|---|---|
| IHG, Feb–Mar 2025 | mult 1.5, min 5 bps | 2,594 | ≈ +0.2* | −$3,817 |
| DOCU, period ending Oct 1, 2025 | | 2,723 | −1.7 | −$5,250 |
| CSCO, Jul–Sep 2025 | order 0.05, `gamma` 0.003 | 47 | ≈ +6* | +$73 |
| V | micro, open +5 | 115 | +3.1 | +$302 |
| V | mid, open +5 | 78 | +5.3 | +$393 |
| V | mid, open +60 | 42 | +8.6 | +$333 |
| V | mid, mult 2.5, open +30 | 47 | +8.9 | +$334 |
| V | mid, mult 2.0, open +30, order 0.10, `gamma` 0.002 | 52 | +7.2 | +$436 |
| V | order 0.15, `gamma` 0.0013 | 50 | +7.0 | +$669 |
| V | order 0.20, `gamma` 0.001 | 50 | +7.1 | +$904 |

\* Estimated from order snapshots (before built-in markouts existed).

### Equities: ~100-share orders and out-of-sample tests
Base: mid, mult 2.0, min 10 bps, open +30, order 0.35, `gamma` 0.0005, cap 0.525 ("Lion" config).

| Ticker | Period | Change from base | Fills | 60 s | Total | Worst day |
|---|---|---|---|---|---|---|
| V | Jul–Sep | `gamma` 0.001, cap 0.95 | 71 | +5.3 | +$970 | −$273 |
| **V** | **Jul–Sep** | **base** | **44** | **+7.5** | **+$1,470** | −$475 |
| V | Jul 1–Sep 1 | base | 36 | +7.5 | +$1,792 | −$174 |
| V | Jul 1–Sep 1 | `max_hold` 30 | 39 | +8.0 | +$1,024 | −$100 |
| **V** | **Jul 1–Sep 1** | **`latency_ms` 100** | **27** | **+8.7** | **+$1,818** | −$174 |
| V | Apr 1–Jun 1 | base | 33 | +7.9 | +$1,313 | −$71 |
| V | Oct 1–Dec 2 | base | 32 | +2.7 | +$9 | −$285 |
| V | Oct 1–Dec 1 | `gamma` 0.000777 | 35 | +5.9 | +$42 | −$285 |
| V | Oct 1–Dec 1 | `max_hold` 30 | 29 | +4.1 | −$6 | −$206 |
| CSCO | Jul 1–Sep 1 | 504 sh, `gamma` 0.001, 100 ms | 17 | +8.0 | +$565 | −$176 |
| **CSCO** | **Oct 1–Dec 1** | **0.20 (294 sh), min 3, cap 0.625, 100 ms** | **39** | **+10.0** | **+$910** | −$159 |
| CSCO | Jul 1–Sep 1 | same as above | 69 | +0.75 | −$164 | −$184 |
| CSCO | Jul 1–Sep 1 | same, **min 10** | 15 | +8.6 | +$359 | −$101 |
| MA | Jul 1–Sep 1 | 0.20 (35 sh), min 10, cap 0.625, 100 ms | 55 | +3.9 | +$458 | −$312 |
| MA | Oct 1–Dec 1 | 0.35 (61 sh), min 10, cap 0.525, 100 ms | 38 | +1.7 | −$176 | −$440 |
| **JPM** | **Oct 1–Dec 1** | **0.35 (111 sh), min 10, cap 0.525, 100 ms** | **31** | **+11.2** | **+$894** | −$252 |
| **HD** | **Oct 1–Dec 1** | **0.25 (61 sh), min 10, cap 0.75, 100 ms** | **20** | **+10.5** | **+$532** | −$169 |
| **UNH** | **Oct 1–Dec 1** | **0.25 (72 sh), min 10, cap 0.75, 100 ms** | **88** | **+10.8** | **+$3,147** | −$290 |
| **UNH** | **Jul 1–Sep 1** | **same** | **110** | **+11.3** | **+$2,324** | −$268 |
| **UNH** | **Apr 1–Jun 1** | **same (47 sh at $525)** | **71** | **+10.7** | **+$1,509** | −$200 |
| BA | Jul 1–Sep 1 | 0.25 (119 sh), min 10, cap 0.75, 100 ms | 40 | +11.5 | +$878 | −$211 |
| BA | Oct 1–Dec 1 | same (116 sh) | 36 | +11.6 | +$957 | −$265 |
| MRK | Jul 1–Sep 1 | 0.25 (316 sh), min 10, cap 0.75, 100 ms, skew 15 bps | 35 | +11.4 | +$211 | −$284 |
| MRK | Oct 1–Dec 1 | 0.25 (292 sh), min 10, cap 0.75, 100 ms, skew 32 bps | 63 | +12.6 | +$1,752 | −$295 |
| **UNH, `confirm_with_quotes: true`** | Apr 1–Jun 1 | 47 sh, min 10, cap 0.525, gamma 0.00175 (skew 23) | 32 | −0.3 | **+$2** | −$44 |
| **UNH, confirm + `use_nbbo`, touch** | Apr 1–May 1 | 47 sh, min 10, cap 0.525, skew 5.4 | 50 | −3.2 | **−$774** | −$228 |
| KO | Jul 1–Sep 1 | 493 sh, `gamma` 0.00075, 100 ms | 9 | +9.2 | +$423 | −$207 |
| KO | Jul 1–Sep 1 | 0.30, min 5 bps | 21 | +3.3 | +$960 | −$177 |
| KO | Oct 1–Dec 1 | 0.30, min 5 bps | 17 | +2.8 | +$153 | −$113 |
| KO | Oct 1–Dec 1 | 0.20, min 10 bps | 5 | +10.0 | +$230 | −$14 |

### How long the edge lasts (markouts in bps per fill)
| Run | 0 s | 10 s | 60 s | 5 min | 30 min | Total |
|---|---|---|---|---|---|---|
| V Apr–May | +10.7 | +5.7 | +7.9 | +12.1 | +11.5 | +$1,313 |
| V Jul–Aug | +9.8 | +7.8 | +7.5 | +6.5 | +5.7 | +$1,792 |
| V Oct–Nov | +9.9 | +4.8 | +2.7 | +0.2 | −0.4 | +$9 |
| CSCO Jul–Aug | +9.3 | +7.9 | +8.0 | +4.8 | +4.6 | +$565 |
| CSCO Oct–Nov (min 3) | +10.0 | +10.0 | +10.0 | +11.8 | +14.1 | +$910 |
| CSCO Jul–Aug (min 3) | +1.9 | +1.1 | +0.75 | +0.6 | +0.1 | −$164 |
| CSCO Jul–Aug (min 10) | +10.8 | +9.5 | +8.6 | +8.1 | +8.3 | +$359 |
| MA Jul–Aug | +7.5 | +4.6 | +3.9 | +2.3 | +4.6 | +$458 |
| MA Oct–Nov | +7.2 | +3.2 | +1.7 | +3.3 | +1.6 | −$176 |
| JPM Oct–Nov | +11.4 | +12.0 | +11.2 | +11.8 | +5.1 | +$894 |
| HD Oct–Nov | +10.9 | +10.0 | +10.5 | +6.8 | +7.6 | +$532 |
| UNH Oct–Nov | +12.7 | +11.3 | +10.8 | +12.1 | +17.7 | +$3,147 |
| UNH Jul–Aug | +12.9 | +11.1 | +11.3 | +11.9 | +11.6 | +$2,324 |
| UNH Apr–May | +12.1 | +9.9 | +10.7 | +11.3 | +13.1 | +$1,509 |
| BA Jul–Aug | +11.4 | +10.8 | +11.5 | +10.7 | +10.7 | +$878 |
| BA Oct–Nov | +13.9 | +12.3 | +11.6 | +16.6 | +13.7 | +$957 |
| MRK Jul–Aug | +11.8 | +8.1 | +11.4 | +12.6 | +3.0 | +$211 |
| MRK Oct–Nov | +14.0 | +12.9 | +12.6 | +12.9 | +9.4 | +$1,752 |

Every period has about +10 bps at fill. **What separates good from bad periods is whether the edge is still there 5–30 minutes later**, i.e. whether the price bounces back after the move that filled you.

### Volatility filter test (`DAY |` log)
Idea: only trade when volatility is high. Result: **no**.
- V Jul–Aug: winning and losing days had the same sigma (3.61 vs 3.59 bps). Calm mornings (low "sigma first") made **more** money (+$1,203 vs +$589).
- V Oct–Nov, the losing period, was **more** volatile than Jul–Aug (avg sigma 4.1–4.6 vs 3.3–3.6).
- CSCO, both periods: losing days had slightly *higher* sigma than winners.

The wide quotes already act as a filter: the algorithm doesn't trade at all on 50–60% of days.

### Splitting capital across stocks
Averaging each stock's daily PnL (= ⅓ or ½ of $100k each):

| Period | V | CSCO | KO | Split |
|---|---|---|---|---|
| Jul–Aug | +$1,822 | +$565 | +$423 | ⅓ each ≈ +$937; worst day −$81 (V alone −$174) |
| Oct–Nov | +$9 | +$910 | +$230 | ½ V + ½ CSCO ≈ +$460 |

Oct–Nov, the quarter V failed: V +$9, MA −$176, CSCO +$910, JPM +$894, HD +$532. ¼ each of V, CSCO, JPM and HD ≈ **+$586** on $100k.

The stocks mostly trade on different days (in Jul–Aug only 8 of 28 trading days had fills in 2+ stocks), and CSCO made money in the quarter where V made nothing. CSCO's runs used different settings in each period, so this isn't one locked config yet.

### Lessons
1. **Wide-spread, jumpy stocks (IHG, DOCU) get picked off.** Spread looks great at fill and is gone within 10 seconds. Calm, liquid names (V, CSCO) keep their edge.
2. **Fees decide crypto; adverse selection decides equities.**
3. **The first hour after the open has the worst fills.** Starting at about 10:00 helps.
4. **Micro-price hurt on V:** it added poor opening-hour fills.
5. **This isn't pro-style spread capture.** Quotes sit about 10 bps away and only fill on sharp moves; profit comes from the price bouncing back over the next 1–2 hours. It's really **"buy the overshoot, sell the bounce" with limit orders**. True spread capture needs exchange rebates, microsecond speed and queue position, none of which retail has or this backtest can model.
6. **Results depend on the period.** V: +$1,313 (Apr–May), +$1,792 (Jul–Aug), +$9 (Oct–Nov). The bad quarter had the same edge at fill; the price just kept drifting instead of bouncing.
7. **`gamma` matters more than any other setting after size.** Too high: quick exits at a loss. Use the skew log, not guesswork.
8. **Max hold doesn't help.** It cut big winners as much as losers; after 30 minutes the outcome is a coin flip either way.
9. **Volatility doesn't predict good days or good quarters.** Four tests, same answer.
10. **Quoting closer doesn't help, and the 10 bp floor is what protects you.** V at mult 1.5, KO at 5 bps and CSCO at 3 bps (Jul–Aug: 69 fills, +0.75 bps, −$164) all traded more with less edge per fill. A low floor only looks fine in periods that happen to be volatile.
11. **100 ms latency didn't hurt.** The quotes are far away and rest for minutes; latency only matters when racing for the front of the queue.
12. **Different stocks have different bad quarters, but similar businesses don't.** CSCO made +$910 in the quarter V made $9; MA (same business as V) lost −$176 in it. Split across sectors, not lookalikes.
14. **The best stock is liquid AND volatile.** UNH (sigma ≈ 6.5–7 bps/min, 1–2% daily range, very liquid) made +$2,324 and +$3,147 in two different quarters, with ~100 fills and a steady +11 bps edge each time. Volatility puts the quotes further out (2σ ≈ 13–14 bps) *and* brings more overshoots to them, so it trades almost every day. IHG and DOCU were volatile but thin, and got picked off. Liquidity is what separates the two. Apr–May 2025 (UNH fell from ~$590 to ~$260 with huge gap-down days) still made +$1,509: the biggest drops happened overnight, when the algorithm is flat, and on the wildest days the quotes were so wide that it barely traded.
13. **Closing out with a limit order works on V** (most positions close at 3:30) but rarely fills on CSCO's thick 1¢ book, where the 3:50 market flatten does the work.

---

## 9. Next steps

1. **Lock one CSCO config:** run Jul 1–Sep 1 and Oct 1–Dec 1 with 0.20, `gamma` 0.0005, **min 10**, cap 0.30, 100 ms. (Min 3 failed in Jul–Aug.)
2. **V Oct 1–Dec 1 with `latency_ms` 100**, so every V period has the same realistic settings.
3. **Third period:** Apr 1–Jun 1 for CSCO.
4. **A V-like stock** (MA, then JPM, HD) on all periods, to widen the split. Check that its `sigma avg` in the `DAY |` log is similar to V's (about 3.5–4.5 bps).
5. **Multi-stock version:** if split results stay smoother across all periods, rewrite the algorithm to trade several stocks in one account for paper trading. Until then, run one backtest per stock and average.
6. **Paper trade** before considering live. The backtest still assumes full fills and instant cancels.

Always download the `_logs.txt` with each report: custom charts come through empty in the downloaded JSON, and the setup, skew and `DAY |` lines only appear in the logs.
