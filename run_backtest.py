"""
Backtest the Avellaneda-Stoikov market maker on NautilusTrader.

    python run_backtest.py                     # synthetic random-walk quotes (smoke test)
    python run_backtest.py --csv quotes.csv    # your own quote data

CSV columns: timestamp (ISO 8601 or epoch ms), bid_price, ask_price,
bid_size, ask_size. One row per top-of-book update.

The synthetic data only proves the strategy runs end to end. It has no real
order flow, so its PnL means nothing.
"""

from __future__ import annotations

import argparse
from decimal import Decimal

import numpy as np
import pandas as pd

from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.backtest.engine import BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import ETH
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import AccountType
from nautilus_trader.model.enums import OmsType
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money
from nautilus_trader.persistence.wranglers import QuoteTickDataWrangler
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from avellaneda_stoikov import AvellanedaStoikov
from avellaneda_stoikov import AvellanedaStoikovConfig


def synthetic_quotes(hours: float, seed: int) -> pd.DataFrame:
    """One quote per second: random-walk mid with a ~2 bps spread, plus rare
    one-second spikes (liquidity sweeps) that revert, which is what fills a
    maker's resting quotes."""
    rng = np.random.default_rng(seed)
    n = int(hours * 3600)
    mid = 3000 * np.exp(np.cumsum(rng.normal(0, 0.0003, n)))
    spikes = rng.random(n) < 0.003
    mid = mid * np.exp(np.where(spikes, rng.choice([-1, 1], n) * rng.uniform(0.003, 0.01, n), 0.0))
    half = mid * 0.0001
    index = pd.date_range("2024-01-01", periods=n, freq="1s", tz="UTC")
    return pd.DataFrame(
        {
            "bid_price": np.round(mid - half, 2),
            "ask_price": np.round(mid + half, 2),
            "bid_size": rng.uniform(1, 20, n).round(4),
            "ask_size": rng.uniform(1, 20, n).round(4),
        },
        index=index,
    )


def load_csv(path: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    ts = df.pop("timestamp")
    unit = "ms" if np.issubdtype(ts.dtype, np.number) else None
    df.index = pd.to_datetime(ts, unit=unit, utc=True)
    return df[["bid_price", "ask_price", "bid_size", "ask_size"]].sort_index()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", help="quote CSV (see module docstring)")
    parser.add_argument("--hours", type=float, default=24, help="synthetic data length")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--cash", type=float, default=10_000)
    args = parser.parse_args()

    engine = BacktestEngine(
        config=BacktestEngineConfig(
            trader_id=TraderId("BACKTESTER-001"),
            logging=LoggingConfig(log_level="INFO"),
        ),
    )
    venue = Venue("BINANCE")
    engine.add_venue(
        venue=venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=None,
        starting_balances=[Money(args.cash, USDT), Money(0, ETH)],
    )

    instrument = TestInstrumentProvider.ethusdt_binance()
    engine.add_instrument(instrument)

    quotes = load_csv(args.csv) if args.csv else synthetic_quotes(args.hours, args.seed)
    ticks = QuoteTickDataWrangler(instrument=instrument).process(quotes)
    engine.add_data(ticks)

    engine.add_strategy(AvellanedaStoikov(AvellanedaStoikovConfig(instrument_id=instrument.id)))
    engine.run()

    with pd.option_context("display.max_rows", 50, "display.width", 200):
        print(engine.trader.generate_account_report(venue))
    engine.dispose()


if __name__ == "__main__":
    main()
