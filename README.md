# Avellaneda–Stoikov Market Maker (NautilusTrader)

A learning project in market microstructure, built on [NautilusTrader](https://nautilustrader.io) (Python). The strategy keeps a buy order (bid) and a sell order (ask) around a reservation price on one spot crypto pair. It tries to earn the gap between them while limiting how much inventory it gets stuck holding.

> **Status:** research only. It has been run end to end in a NautilusTrader backtest on synthetic quote data, which proves the mechanics work but says nothing about profitability. It has not been run on real market data or traded live.

## Files

| File | Purpose |
|---|---|
| `avellaneda_stoikov.py` | The strategy (`AvellanedaStoikov`) and its config (`AvellanedaStoikovConfig`) |
| `run_backtest.py` | Backtest runner: synthetic data by default, or your own quote CSV |
| `requirements.txt` | Python dependencies |

## Running it

```bash
pip install -r requirements.txt
python run_backtest.py                     # 24 hours of synthetic quotes
python run_backtest.py --csv quotes.csv    # your own top-of-book data
```

The CSV needs columns `timestamp` (ISO 8601 or epoch milliseconds), `bid_price`, `ask_price`, `bid_size`, `ask_size`, with one row per top-of-book update. The runner uses NautilusTrader's ETHUSDT (Binance) test instrument with a cash account starting at 10,000 USDT.

## How it works

**Setup (first valid quote).** Market-buy `target_split` (50%) of capital in the base asset. That holding is the neutral inventory, because a cash account can't sell what it doesn't hold. Order size is `order_frac` of capital and the inventory cap is `inventory_cap` of capital. If the minimum half-spread doesn't cover the maker fee, the strategy stops.

**Quoting (every quote tick).**

```
mid   = (best bid + best ask) / 2
sigma = std dev of mid changes, sampled every vol_sample_secs over vol_window samples
q     = base balance - neutral inventory
r     = mid - q * gamma * sigma^2 * horizon_samples      (reservation price)
half  = max(min_half_spread_bps * mid, spread_vol_mult * sigma)
bid   = r - half,  ask = r + half
```

- Long inventory lowers `r`, so the ask gets more aggressive and the bid backs off. Short inventory does the opposite.
- Prices round away from mid to the tick and are clamped so they never cross the book.
- All quotes are post-only GTC limit orders. They're replaced only when the target moves more than `requote_bps`.
- At the inventory cap, the side that would grow the position isn't quoted.
- Cash-account checks: a bid needs free quote currency, an ask needs free base currency.
- Optional: `price_reference="micro"` centers on the size-weighted micro-price, and `fill_cooldown_secs` pauses a side after it fills.

## Reading the output

At the end, the strategy logs:

- **`RESULT`**: total PnL after setup, split into
  - **spread**: edge captured vs the last mid seen before each fill
  - **hold**: the passive neutral holding's price change
  - **inventory**: mark-to-market on deviations from neutral
  - **fees**
- **`MARKOUT`**: average edge per fill in bps at the fill, 10s later and 60s later. If edge disappears by 10s/60s, the counterparty knew where price was going (adverse selection).

## Parameters

Set on `AvellanedaStoikovConfig`:

| Parameter | Default | Meaning |
|---|---|---|
| `target_split` | 0.5 | Share of capital held as neutral inventory |
| `gamma` | 0.02 | Risk aversion: how hard inventory skews the quotes |
| `vol_sample_secs` / `vol_window` | 60 / 60 | Volatility sampling interval and window |
| `horizon_samples` | 60 | Stand-in for A-S's (T − t) |
| `spread_vol_mult` | 2.0 | Half-spread in multiples of sigma |
| `min_half_spread_bps` | 20 | Half-spread floor |
| `requote_bps` | 5 | Drift before an order is replaced |
| `inventory_cap` | 0.25 | Max deviation from neutral, as a share of capital |
| `order_frac` | 0.025 | Order size as a share of capital |
| `quote_interval_ms` | 0 | Minimum time between quote updates |
| `fill_cooldown_secs` | 0 | Pause a side after it fills |
| `price_reference` | `"mid"` | `"mid"` or `"micro"` |
| `markout_secs` | (10, 60) | Markout horizons |

## Limitations

- The backtest fills from top-of-book quotes only: no queue position, partial-fill realism or cancel latency. Results will look better than live trading.
- The synthetic data is a random walk with rare one-second spikes. It exists to exercise the code, not to estimate returns.
- Tested with nautilus_trader 1.231.0 on Python 3.13.
