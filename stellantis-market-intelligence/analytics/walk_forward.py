"""Retrospective walk-forward test of STLA event predictions against SPY.

The settings below were specified locally before the first run, but were not
independently preregistered. Their hash excludes the event rules, code, and data.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

from analytics.prediction_backtest import (
    DEFAULT_FEE_BPS,
    DEFAULT_INITIAL_CAPITAL,
    backtest_predictions,
    performance_metrics,
)
from analytics.prediction_data import (
    ResearchDataError,
    TO_PREDICT,
    _price_series,
    build_research_dataset,
)
from analytics.prediction_models import _probabilities, classification_metrics, fit_models
from storage.artifacts import write_json

logger = logging.getLogger(__name__)
DEFAULT_REPORT = Path("data/reports/walk-forward-latest.json")

PROTOCOL: dict[str, Any] = {
    "version": 1,
    "registered_on": "2026-12-01",  # Locally recorded, not independently preregistered.
    "stock": "STLA",
    "market_feature_ticker": "^GSPC",
    "sector_feature_ticker": "CARZ",
    "investable_benchmark": "SPY",
    # First regular NYSE session of the FCAU listing; earlier Yahoo rows have zero volume.
    "history_start": "2014-10-13",
    "event_rule": "config/event_rules.yaml thresholds applied to adjusted closes, 20-session window",
    "horizon_sessions": 5,
    "entry": "next session adjusted open",
    "exit": "fifth session adjusted close",
    "first_test_year": 2017,
    "refit": "annual; train only on events whose outcome closed before the first test event",
    "model_selection": "lowest purged inner-fold Brier score among decision tree, random forest, logistic regression",
    "overlay_threshold": 0.55,
    "fee_bps_per_side": DEFAULT_FEE_BPS,
    "strategies": {
        "sim1_all_events": "Buy STLA after every event; cash otherwise.",
        "sim2_probability_sized": "0/50/100% STLA by absolute-direction probability; cash otherwise.",
        "sim3_spy_overlay": (
            "Hold SPY; switch fully into STLA for five sessions when the relative-return model "
            "probability is at least the overlay threshold; then return to SPY."
        ),
    },
    "benchmark": "SPY buy-and-hold total return over the same sessions, same per-side cost",
    "success_criterion": (
        "Claim outperformance only if sim3 CAGR exceeds SPY CAGR over the full out-of-sample "
        "period AND the one-sided t-test of mean per-switch excess return versus staying in SPY "
        "has p < 0.05 AND at least 30 switches were executed."
    ),
    "alpha": 0.05,
    "min_switches": 30,
}
PROTOCOL_SHA256 = hashlib.sha256(json.dumps(PROTOCOL, sort_keys=True).encode()).hexdigest()
TICKERS = (
    PROTOCOL["stock"], PROTOCOL["market_feature_ticker"],
    PROTOCOL["sector_feature_ticker"], PROTOCOL["investable_benchmark"],
)


def backfill_history(db_path: Path | str | None = None, end: str | None = None) -> list[dict[str, Any]]:
    """Upsert the full protocol history; existing rows are refreshed, never duplicated."""
    from ingestion.market_data import ingest_price_history

    end = end or date.today().isoformat()
    return [ingest_price_history(ticker, PROTOCOL["history_start"], end, db_path=db_path) for ticker in TICKERS]


def load_prices(db_path: Path | str | None = None) -> pd.DataFrame:
    from storage.duckdb import get_connection

    conn = get_connection(db_path)
    try:
        return conn.execute(
            f"""
            SELECT ticker, date, open, high, low, close, adj_close, volume, source
            FROM price_data
            WHERE interval = '1d' AND date >= ? AND ticker IN ({", ".join("?" * len(TICKERS))})
            ORDER BY ticker, date
            """,
            [PROTOCOL["history_start"], *TICKERS],
        ).fetchdf()
    finally:
        conn.close()


def detect_research_events(stock: pd.DataFrame) -> pd.DataFrame:
    """Apply the project's event rules to adjusted closes so dividends do not create events."""
    from analytics.features import compute_price_features
    from events.detector import detect_events, load_event_rules

    frame = pd.DataFrame({
        "ticker": PROTOCOL["stock"],
        "date": stock.index,
        "close": stock["adj_close"].to_numpy(),
        "volume": stock["volume"].to_numpy(dtype=float),
    })
    events = detect_events(compute_price_features(frame, window=20), PROTOCOL["stock"], load_event_rules())
    if events.empty:
        raise ResearchDataError("The protocol event rule found no STLA events")
    events["event_date"] = pd.to_datetime(events["event_date"])
    events["event_id"] = "STLA-" + events["event_date"].dt.strftime("%Y-%m-%d")
    for column in ("z_score", "volume_z_score", "volatility", "combined_score"):
        events[column] = pd.to_numeric(events[column], errors="coerce")
    return events[[
        "event_id", "event_date", "z_score", "volume_z_score", "volatility",
        "combined_score", "detection_method",
    ]]


def add_relative_target(dataset: pd.DataFrame, spy: pd.DataFrame) -> pd.DataFrame:
    """Label whether the STLA trade beat holding SPY over exactly the same window."""
    data = dataset.copy()
    entry_open = spy["adjusted_open"].reindex(data["entry_date"]).to_numpy()
    exit_close = spy["adj_close"].reindex(data["exit_date"]).to_numpy()
    data["spy_future_return"] = exit_close / entry_open - 1
    data["relative_future_return"] = data["future_return"] - data["spy_future_return"]
    data["relative_target"] = (data["relative_future_return"] > 0).astype(float).where(
        data["relative_future_return"].notna()
    )
    return data


def walk_forward_predict(
    dataset: pd.DataFrame, target_column: str, first_test_year: int
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Refit yearly on outcomes known before each test year; return out-of-sample probabilities."""
    completed = dataset.loc[dataset[target_column].notna()].sort_values("event_date")
    completed = completed.assign(**{TO_PREDICT: completed[target_column]})
    predictions: list[pd.DataFrame] = []
    years: list[dict[str, Any]] = []
    last_year = int(completed["event_date"].dt.year.max())
    for year in range(first_test_year, last_year + 1):
        test = completed.loc[completed["event_date"].dt.year == year].copy()
        if test.empty:
            continue
        train = completed.loc[completed["exit_date"] < test["event_date"].min()]
        fitted, selected, _ = fit_models(train)
        test["probability"] = _probabilities(fitted[selected]["estimator"], test[list(_feature_columns())])
        labels = test[TO_PREDICT].to_numpy(dtype=int)
        base_rate = float(train[TO_PREDICT].mean())
        years.append({
            "year": year,
            "training_events": int(len(train)),
            "test_events": int(len(test)),
            "selected_model": selected,
            "parameters": {k: _plain(v) for k, v in fitted[selected]["parameters"].items()},
            "model": classification_metrics(labels, test["probability"].to_numpy()),
            "base_rate_brier": float(np.mean((base_rate - labels) ** 2)),
        })
        predictions.append(test)
    if not predictions:
        raise ResearchDataError("No walk-forward test year contains completed events")
    return pd.concat(predictions).sort_values("event_date").reset_index(drop=True), years


def _feature_columns() -> list[str]:
    from analytics.prediction_data import FEATURE_COLUMNS

    return FEATURE_COLUMNS


def _plain(value: Any) -> Any:
    return value.item() if isinstance(value, np.generic) else value


def simulate_overlay(
    predictions: pd.DataFrame,
    stock: pd.DataFrame,
    spy: pd.DataFrame,
    threshold: float,
    initial_capital: float,
    fee_rate: float,
) -> tuple[pd.Series, pd.Series, list[dict[str, Any]], dict[str, str]]:
    """Hold SPY, rotate into STLA on confident signals, and price the same-date SPY benchmark."""
    start, end = predictions["entry_date"].min(), predictions["exit_date"].max()
    sessions = stock.loc[start:end].index
    if not sessions.equals(spy.loc[start:end].index):
        raise ResearchDataError("STLA and SPY sessions differ inside the out-of-sample window")
    signals = {row.entry_date: row for row in predictions.itertuples(index=False)}
    holding = "SPY"
    units = initial_capital / (spy.at[sessions[0], "adjusted_open"] * (1 + fee_rate))
    position: dict[str, Any] | None = None
    equity: list[float] = []
    trades: list[dict[str, Any]] = []
    statuses: dict[str, str] = {}
    for session in sessions:
        signal = signals.get(session)
        if signal is not None:
            if signal.probability < threshold:
                statuses[signal.event_id] = "below_threshold"
            elif holding == "STLA":
                statuses[signal.event_id] = "overlap"
            else:
                proceeds = units * spy.at[session, "adjusted_open"] * (1 - fee_rate)
                units = proceeds / (stock.at[session, "adjusted_open"] * (1 + fee_rate))
                holding = "STLA"
                position = {"signal": signal, "value_at_entry": proceeds / (1 - fee_rate)}
                statuses[signal.event_id] = "executed"
        if holding == "STLA" and position is not None and position["signal"].exit_date == session:
            signal = position["signal"]
            proceeds = units * stock.at[session, "adj_close"] * (1 - fee_rate)
            units = proceeds / (spy.at[session, "adj_close"] * (1 + fee_rate))
            holding = "SPY"
            switch_factor = units * spy.at[session, "adj_close"] / position["value_at_entry"]
            spy_factor = spy.at[session, "adj_close"] / spy.at[signal.entry_date, "adjusted_open"]
            trades.append({
                "event_id": signal.event_id,
                "entry_date": signal.entry_date.date().isoformat(),
                "exit_date": session.date().isoformat(),
                "probability": float(signal.probability),
                "switch_return_net": float(switch_factor - 1),
                "spy_return_same_window": float(spy_factor - 1),
                "excess_vs_spy": float(switch_factor / spy_factor - 1),
            })
            position = None
        price = stock if holding == "STLA" else spy
        equity.append(units * price.at[session, "adj_close"])
    if holding != "SPY" or len(statuses) != len(predictions):
        raise ResearchDataError("The overlay simulation did not process every out-of-sample event")
    overlay = pd.Series(equity, index=sessions)
    overlay.iloc[-1] *= 1 - fee_rate
    benchmark = initial_capital * spy.loc[sessions, "adj_close"] / (
        spy.at[sessions[0], "adjusted_open"] * (1 + fee_rate)
    )
    benchmark.iloc[-1] *= 1 - fee_rate
    return overlay, benchmark, trades, statuses


def calendar_year_returns(curves: dict[str, pd.Series], initial_capital: float) -> list[dict[str, Any]]:
    frame = pd.DataFrame(curves)
    year_end = frame.groupby(frame.index.year).last()
    previous = year_end.shift(1).fillna(initial_capital)
    returns = year_end / previous - 1
    return [{"year": int(year), **{k: float(v) for k, v in row.items()}} for year, row in returns.iterrows()]


def build_walk_forward_report(
    db_path: Path | str | None = None,
    *,
    initial_capital: float = DEFAULT_INITIAL_CAPITAL,
    today: date | None = None,
) -> dict[str, Any]:
    today = today or date.today()
    prices = load_prices(db_path)
    series = {ticker: _price_series(prices, ticker) for ticker in TICKERS}
    stock, spy = series[PROTOCOL["stock"]], series[PROTOCOL["investable_benchmark"]]
    if stock.index.max().date() >= today:
        stock = stock.loc[stock.index.date < today]
        prices = prices.loc[pd.to_datetime(prices["date"]).dt.date < today]
    events = detect_research_events(stock)
    dataset, _, coverage = build_research_dataset(
        events, prices, PROTOCOL["market_feature_ticker"], PROTOCOL["sector_feature_ticker"],
        horizon=PROTOCOL["horizon_sessions"],
    )
    dataset = add_relative_target(dataset, spy)
    dataset = dataset.loc[dataset[TO_PREDICT].notna() & dataset["relative_target"].notna()]

    absolute, absolute_years = walk_forward_predict(dataset, TO_PREDICT, PROTOCOL["first_test_year"])
    relative, relative_years = walk_forward_predict(dataset, "relative_target", PROTOCOL["first_test_year"])
    if not absolute["event_id"].equals(relative["event_id"]):
        raise ResearchDataError("Absolute and relative walk-forward predictions cover different events")

    fee_rate = PROTOCOL["fee_bps_per_side"] / 10_000
    vector, absolute = backtest_predictions(
        absolute, stock, spy, horizon=PROTOCOL["horizon_sessions"],
        initial_capital=initial_capital, fee_bps=PROTOCOL["fee_bps_per_side"],
    )
    overlay, benchmark, switches, statuses = simulate_overlay(
        relative, stock, spy, PROTOCOL["overlay_threshold"], initial_capital, fee_rate
    )
    excess = np.array([trade["excess_vs_spy"] for trade in switches])
    test = (
        stats.ttest_1samp(excess, 0.0, alternative="greater") if len(excess) >= 2 else None
    )
    overlay_metrics = performance_metrics(overlay, initial_capital)
    spy_metrics = performance_metrics(benchmark, initial_capital)
    p_value = float(test.pvalue) if test is not None else None
    historical_criteria_met = bool(
        overlay_metrics["cagr"] is not None and spy_metrics["cagr"] is not None
        and overlay_metrics["cagr"] > spy_metrics["cagr"]
        and p_value is not None and p_value < PROTOCOL["alpha"]
        and len(switches) >= PROTOCOL["min_switches"]
    )
    sessions = overlay.index
    sim1 = pd.Series({pd.Timestamp(r["date"]): r["sim1_all_events"] for r in vector["daily_equity"]})
    sim2 = pd.Series({pd.Timestamp(r["date"]): r["sim2_probability_sized"] for r in vector["daily_equity"]})
    curves = {
        "sim1_all_events": sim1.reindex(sessions),
        "sim2_probability_sized": sim2.reindex(sessions),
        "sim3_spy_overlay": overlay,
        "spy_buy_and_hold": benchmark,
    }
    strategies = {
        "sim1_all_events": {k: v for k, v in vector["sim1_all_events"].items() if k != "trades"},
        "sim2_probability_sized": {k: v for k, v in vector["sim2_probability_sized"].items() if k != "trades"},
        "sim3_spy_overlay": {
            **overlay_metrics,
            "switch_count": len(switches),
            "skipped_below_threshold": sum(s == "below_threshold" for s in statuses.values()),
            "skipped_overlap": sum(s == "overlap" for s in statuses.values()),
        },
        "spy_buy_and_hold": spy_metrics,
    }
    pooled_abs = classification_metrics(absolute[TO_PREDICT].to_numpy(dtype=int), absolute["probability"].to_numpy())
    pooled_rel = classification_metrics(
        relative["relative_target"].to_numpy(dtype=int), relative["probability"].to_numpy()
    )
    verdict = (
        "The retrospective test met the historical criteria; independent future evaluation is required."
        if historical_criteria_met else
        "The historical criteria were not met; no benchmark outperformance is claimed."
    )
    return {
        "status": "succeeded",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scope": "Research only; not investment advice and no orders are placed",
        "protocol": PROTOCOL,
        "protocol_sha256": PROTOCOL_SHA256,
        "data": {
            "first_session": stock.index.min().date().isoformat(),
            "last_session": stock.index.max().date().isoformat(),
            "price_rows": int(len(prices)),
            "events_detected": int(len(events)),
            "events_with_complete_outcomes": int(len(dataset)),
            **coverage,
        },
        "out_of_sample": {
            "start": sessions[0].date().isoformat(),
            "end": sessions[-1].date().isoformat(),
            "events": int(len(relative)),
            "absolute_direction_model": pooled_abs,
            "relative_to_spy_model": pooled_rel,
            "absolute_base_positive_rate": float(absolute[TO_PREDICT].mean()),
            "relative_base_positive_rate": float(relative["relative_target"].mean()),
        },
        "walk_forward_years": {"absolute_direction": absolute_years, "relative_to_spy": relative_years},
        "strategies": strategies,
        "excess_cagr_vs_spy": (
            overlay_metrics["cagr"] - spy_metrics["cagr"]
            if overlay_metrics["cagr"] is not None and spy_metrics["cagr"] is not None else None
        ),
        "switch_excess_test": {
            "switches": int(len(excess)),
            "mean_excess_vs_spy": float(excess.mean()) if len(excess) else None,
            "hit_rate": float((excess > 0).mean()) if len(excess) else None,
            "t_statistic": float(test.statistic) if test is not None else None,
            "one_sided_p_value": p_value,
        },
        "historical_criteria_met": historical_criteria_met,
        "verdict": verdict,
        "calendar_year_returns": calendar_year_returns(curves, initial_capital),
        "switches": switches,
        "daily_equity": [
            {"date": d.date().isoformat(), **{k: float(v.loc[d]) for k, v in curves.items()}}
            for d in sessions
        ],
        "warnings": [
            "STLA history before January 2021 is the FCAU listing (Fiat Chrysler); the merger changed the business.",
            "Yahoo adjusted prices are revised retroactively; adjusted opens are approximations.",
            "Costs are a flat per-side rate; spreads, slippage, taxes and market impact are not modeled.",
            "Overlapping five-session windows make per-event outcomes partially dependent.",
            "The historical period overlaps earlier research and was not independently preregistered; "
            "an untouched future evaluation is needed.",
            "The per-switch t-test assumes independent returns, which market regimes may violate.",
            "The protocol hash excludes the event-rule configuration, model code, and input data.",
        ],
    }


def run_walk_forward(
    db_path: Path | str | None = None,
    report_path: Path | str = DEFAULT_REPORT,
    *,
    backfill: bool = False,
    initial_capital: float = DEFAULT_INITIAL_CAPITAL,
) -> dict[str, Any]:
    report_path = Path(report_path)
    try:
        if backfill:
            backfill_history(db_path)
        report = build_walk_forward_report(db_path, initial_capital=initial_capital)
    except Exception as exc:
        logger.exception("Walk-forward research failed")
        message = str(exc) if isinstance(exc, ResearchDataError) else "Walk-forward failed; check the logs."
        write_json(report_path, {
            "status": "unavailable", "generated_at": datetime.now(timezone.utc).isoformat(), "error": message,
        })
        raise
    write_json(report_path, report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", type=Path, help="Warehouse path (defaults to DUCKDB_PATH)")
    parser.add_argument("--output", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--backfill", action="store_true", help="Download protocol history first")
    parser.add_argument("--capital", type=float, default=DEFAULT_INITIAL_CAPITAL)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        report = run_walk_forward(args.db_path, args.output, backfill=args.backfill, initial_capital=args.capital)
    except (ResearchDataError, OSError):
        return 1
    s = report["strategies"]
    print(
        f"Walk-forward {report['out_of_sample']['start']}..{report['out_of_sample']['end']} | "
        f"events {report['out_of_sample']['events']} | overlay CAGR {s['sim3_spy_overlay']['cagr']:.2%} vs "
        f"SPY {s['spy_buy_and_hold']['cagr']:.2%} | p={report['switch_excess_test']['one_sided_p_value']} | "
        f"{report['verdict']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
