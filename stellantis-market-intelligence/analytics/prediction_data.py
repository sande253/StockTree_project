"""Build point-in-time features and five-session outcomes for event research."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


class ResearchDataError(ValueError):
    """The stored data cannot support a defensible research run."""


FEATURE_DESCRIPTIONS = {
    "event_return": "Adjusted close-to-close return on the event day.",
    "absolute_event_return": "Absolute adjusted event-day return.",
    "negative_event": "One if the adjusted event-day return is negative.",
    "event_price_zscore": "Stored trailing price z-score at the event close.",
    "event_volume_zscore": "Stored trailing volume z-score at the event close.",
    "event_volatility": "Stored trailing daily-return volatility at the event close.",
    "event_combined_score": "Fraction of the four event-detection rules triggered.",
    "trigger_absolute_return": "Absolute-return event rule triggered.",
    "trigger_zscore": "Price z-score event rule triggered.",
    "trigger_volatility_adjusted": "Volatility-adjusted event rule triggered.",
    "trigger_abnormal_volume": "Abnormal-volume event rule triggered.",
    "intraday_return": "Event-day close divided by open minus one.",
    "overnight_gap": "Adjusted event-day open divided by previous adjusted close minus one.",
    "intraday_range": "Event-day high minus low, divided by close.",
    "close_position": "Close position within the event-day high/low range.",
    "return_5": "Adjusted return over the previous five trading sessions.",
    "return_20": "Adjusted return over the previous 20 trading sessions.",
    "volatility_5": "Standard deviation of the last five adjusted daily returns.",
    "volatility_20": "Standard deviation of the last 20 adjusted daily returns.",
    "price_vs_mean_20": "Adjusted close relative to its trailing 20-session mean.",
    "drawdown_20": "Adjusted close relative to its trailing 20-session peak.",
    "volume_change": "Event-day volume relative to the previous session.",
    "relative_volume_20": "Event-day volume relative to its trailing 20-session mean.",
    "volume_trend_5_20": "Five-session mean volume relative to the 20-session mean.",
    "market_return": "Same-day adjusted market benchmark return.",
    "market_return_5": "Trailing five-session adjusted market benchmark return.",
    "sector_return": "Same-day adjusted sector benchmark return.",
    "sector_return_5": "Trailing five-session adjusted sector benchmark return.",
    "relative_market_return": "Event-day adjusted return minus market return.",
    "month_sin": "Sine encoding of the event calendar month.",
    "month_cos": "Cosine encoding of the event calendar month.",
}
FEATURE_COLUMNS = list(FEATURE_DESCRIPTIONS)
TO_PREDICT = "target"


def load_research_inputs(
    db_path: Path | str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """Read events, daily prices and source coverage from the existing warehouse."""
    from analytics.benchmark import load_benchmarks
    from storage.duckdb import get_connection

    benchmarks = load_benchmarks()
    if "market" not in benchmarks or "sector" not in benchmarks:
        raise ResearchDataError("Configure both market and sector benchmarks before running research")
    market_ticker = benchmarks["market"]["ticker"]
    sector_ticker = benchmarks["sector"]["ticker"]
    if len({"STLA", market_ticker, sector_ticker}) != 3:
        raise ResearchDataError("STLA, market and sector tickers must be different")

    conn = get_connection(db_path)
    try:
        events = conn.execute(
            """
            SELECT event_id, event_date, z_score, volume_z_score, volatility,
                   combined_score, detection_method
            FROM market_events WHERE ticker = 'STLA' ORDER BY event_date
            """
        ).fetchdf()
        prices = conn.execute(
            """
            SELECT ticker, date, open, high, low, close, adj_close, volume, source
            FROM price_data
            WHERE interval = '1d' AND ticker IN (?, ?, ?)
            ORDER BY ticker, date
            """,
            ["STLA", market_ticker, sector_ticker],
        ).fetchdf()
        total_price_rows = conn.execute("SELECT COUNT(*) FROM price_data").fetchone()[0]
        filings = conn.execute(
            "SELECT COUNT(*) FROM news WHERE source_kind = 'filing'"
        ).fetchone()[0]
    finally:
        conn.close()
    return events, prices, {
        "market_ticker": market_ticker,
        "market_label": benchmarks["market"].get("label", market_ticker),
        "sector_ticker": sector_ticker,
        "warehouse_price_rows": int(total_price_rows),
        "stored_filing_count": int(filings),
    }


def _price_series(prices: pd.DataFrame, ticker: str) -> pd.DataFrame:
    rows = prices.loc[prices["ticker"] == ticker].copy()
    if rows.empty:
        raise ResearchDataError(f"No daily price data for {ticker}; ingest the configured ticker first")
    rows["date"] = pd.to_datetime(rows["date"])
    rows = rows.sort_values("date").set_index("date")
    if rows.index.hasnans or rows.index.has_duplicates:
        raise ResearchDataError(f"{ticker} prices contain missing or duplicate dates")
    numeric = ["open", "high", "low", "close", "adj_close", "volume"]
    rows[numeric] = rows[numeric].apply(pd.to_numeric, errors="coerce")
    if (
        not np.isfinite(rows[numeric].to_numpy()).all()
        or (rows[["open", "high", "low", "close", "adj_close"]] <= 0).any().any()
        or (rows["volume"] < 0).any()
        or (rows["high"] < rows["low"]).any()
        or (rows["open"] > rows["high"]).any()
        or (rows["open"] < rows["low"]).any()
        or (rows["close"] > rows["high"]).any()
        or (rows["close"] < rows["low"]).any()
    ):
        raise ResearchDataError(f"{ticker} has invalid OHLCV or adjusted prices")
    rows["adjusted_open"] = rows["open"] * rows["adj_close"] / rows["close"]
    return rows


def build_research_dataset(
    events: pd.DataFrame,
    prices: pd.DataFrame,
    market_ticker: str,
    sector_ticker: str,
    horizon: int = 5,
) -> tuple[pd.DataFrame, dict[str, pd.DataFrame], dict[str, int]]:
    """Create one row per event, using only event-close or earlier inputs.

    The label is positive when the adjusted close on session T+horizon exceeds
    the adjusted open on T+1. Rows without a completed outcome remain unlabeled.
    """
    if horizon < 1:
        raise ResearchDataError("The holding horizon must be at least one trading session")
    if events.empty:
        raise ResearchDataError("No STLA events found; run event detection first")
    stock = _price_series(prices, "STLA")
    market = _price_series(prices, market_ticker)
    sector = _price_series(prices, sector_ticker)
    by_ticker = {"STLA": stock, market_ticker: market, sector_ticker: sector}

    event_rows = events.copy()
    event_rows["event_date"] = pd.to_datetime(event_rows["event_date"])
    event_rows = event_rows.sort_values("event_date")
    if event_rows["event_date"].isna().any() or event_rows["event_date"].duplicated().any():
        raise ResearchDataError("STLA events contain missing or duplicate event dates")
    if not event_rows["event_date"].isin(stock.index).all():
        raise ResearchDataError("At least one STLA event has no corresponding daily price")

    close = stock["adj_close"]
    volume = stock["volume"].astype(float)
    daily_return = close.pct_change(fill_method=None)
    volume_mean_20 = volume.rolling(20, min_periods=20).mean().replace(0, np.nan)
    daily = pd.DataFrame(index=stock.index)
    daily["event_return"] = daily_return
    daily["absolute_event_return"] = daily_return.abs()
    daily["negative_event"] = (daily_return < 0).astype(float).where(daily_return.notna())
    daily["intraday_return"] = stock["close"] / stock["open"] - 1
    daily["overnight_gap"] = stock["adjusted_open"] / close.shift(1) - 1
    daily["intraday_range"] = (stock["high"] - stock["low"]) / stock["close"]
    daily["close_position"] = (stock["close"] - stock["low"]) / (
        stock["high"] - stock["low"]
    ).replace(0, np.nan)
    for window in (5, 20):
        daily[f"return_{window}"] = close.pct_change(window, fill_method=None)
        daily[f"volatility_{window}"] = daily_return.rolling(window, min_periods=window).std()
    daily["price_vs_mean_20"] = close / close.rolling(20, min_periods=20).mean() - 1
    daily["drawdown_20"] = close / close.rolling(20, min_periods=20).max() - 1
    daily["volume_change"] = volume.pct_change(fill_method=None)
    daily["relative_volume_20"] = volume / volume_mean_20 - 1
    daily["volume_trend_5_20"] = volume.rolling(5, min_periods=5).mean() / volume_mean_20 - 1
    for prefix, benchmark in (("market", market), ("sector", sector)):
        benchmark_close = benchmark["adj_close"]
        daily[f"{prefix}_return"] = benchmark_close.pct_change(fill_method=None).reindex(stock.index)
        daily[f"{prefix}_return_5"] = benchmark_close.pct_change(5, fill_method=None).reindex(stock.index)
    daily["relative_market_return"] = daily_return - daily["market_return"]
    daily["month_sin"] = np.sin(2 * np.pi * (stock.index.month - 1) / 12)
    daily["month_cos"] = np.cos(2 * np.pi * (stock.index.month - 1) / 12)

    dates = pd.Series(stock.index, index=stock.index)
    daily["entry_date"] = dates.shift(-1)
    daily["exit_date"] = dates.shift(-horizon)
    daily["entry_adjusted_open"] = stock["adjusted_open"].shift(-1)
    daily["exit_adjusted_close"] = close.shift(-horizon)
    daily["future_return"] = daily["exit_adjusted_close"] / daily["entry_adjusted_open"] - 1
    daily[TO_PREDICT] = (daily["future_return"] > 0).astype(float).where(daily["future_return"].notna())

    event_rows = event_rows.rename(columns={
        "z_score": "event_price_zscore",
        "volume_z_score": "event_volume_zscore",
        "volatility": "event_volatility",
        "combined_score": "event_combined_score",
    })
    methods = event_rows["detection_method"].str.split(",")
    for method in ("absolute_return", "zscore", "volatility_adjusted", "abnormal_volume"):
        event_rows[f"trigger_{method}"] = methods.map(
            lambda values: float(method in values) if isinstance(values, list) else np.nan
        )
    dataset = event_rows.merge(daily, left_on="event_date", right_index=True, validate="one_to_one")
    dataset[FEATURE_COLUMNS] = dataset[FEATURE_COLUMNS].replace([np.inf, -np.inf], np.nan)

    # A benchmark cannot certify exchange holidays, but it can expose known missing
    # sessions in an outcome window where both series have coverage.
    invalid_windows = 0
    unverified_windows = 0
    for idx, row in dataset.loc[dataset[TO_PREDICT].notna()].iterrows():
        if row["event_date"] < market.index.min() or row["exit_date"] > market.index.max():
            unverified_windows += 1
            continue
        stock_dates = stock.loc[row["event_date"]:row["exit_date"]].index
        market_dates = market.loc[row["event_date"]:row["exit_date"]].index
        if not stock_dates.equals(market_dates):
            dataset.loc[idx, [TO_PREDICT, "future_return"]] = np.nan
            invalid_windows += 1
    return dataset.reset_index(drop=True), by_ticker, {
        "invalid_outcome_windows": invalid_windows,
        "unverified_outcome_windows": unverified_windows,
    }
