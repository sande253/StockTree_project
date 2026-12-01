"""Reproduce event-direction predictions and an out-of-sample paper backtest."""

from __future__ import annotations

import argparse
import logging
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from analytics.prediction_backtest import (
    DEFAULT_FEE_BPS,
    DEFAULT_INITIAL_CAPITAL,
    PROBABILITY_THRESHOLD,
    backtest_predictions,
    probability_allocation,
)
from analytics.prediction_data import (
    FEATURE_DESCRIPTIONS,
    ResearchDataError,
    TO_PREDICT,
    build_research_dataset,
    load_research_inputs,
)
from analytics.prediction_models import (
    MIN_TRAIN_EVENTS,
    classification_metrics,
    evaluate_models,
    fit_models,
    predict_positive,
    prediction_diagnostics,
    split_holdout,
    training_eda,
)
from storage.artifacts import write_json

logger = logging.getLogger(__name__)
DEFAULT_REPORT = Path("data/reports/prediction-research-latest.json")
HORIZON = 5


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def publish_research_failure(path: Path | str, message: str) -> None:
    write_json(Path(path), {"status": "unavailable", "generated_at": _now(), "error": message})


def _latest_prediction(dataset: pd.DataFrame, latest_session: pd.Timestamp, today: date) -> dict[str, Any]:
    result: dict[str, Any] = {
        "as_of": latest_session.date().isoformat(),
        "age_calendar_days": (today - latest_session.date()).days,
    }
    recent = dataset.loc[dataset["event_date"] == latest_session]
    if recent.empty:
        return {**result, "status": "no_event", "message": "No event on the latest stored session."}
    known = dataset.loc[
        dataset[TO_PREDICT].notna() & (dataset["exit_date"] < latest_session)
    ].copy()
    if len(known) < MIN_TRAIN_EVENTS or known[TO_PREDICT].nunique() < 2:
        return {
            **result, "status": "insufficient_history",
            "message": "Too few previously completed events or target classes for a current prediction.",
        }
    try:
        fitted, selected, _ = fit_models(known)
    except ResearchDataError as exc:
        return {**result, "status": "insufficient_history", "message": str(exc)}
    probability = predict_positive(fitted[selected]["estimator"], recent)
    stale = result["age_calendar_days"] > 7
    return {
        **result,
        "status": "stale" if stale else "current",
        "event_id": recent.iloc[0]["event_id"],
        "training_events": int(len(known)),
        "selected_model": selected,
        "validation_brier": fitted[selected]["validation_brier"],
        "probability_positive": probability,
        "threshold": PROBABILITY_THRESHOLD,
        "hypothetical_allocation_if_flat": None if stale else probability_allocation(probability),
        "message": (
            "Stored prices are more than seven calendar days old; no current paper entry is shown."
            if stale else
            "Hypothetical next-session entry assumes no existing position; no order is placed."
        ),
    }


def _prediction_records(predictions: pd.DataFrame) -> list[dict[str, Any]]:
    columns = [
        "event_id", "event_date", "entry_date", "exit_date", "event_return", "target",
        "future_return", "probability_decision_tree", "probability_random_forest",
        "probability_logistic_regression", "probability", "sim1_allocation", "sim2_allocation",
        "sim1_vector_return", "sim2_vector_return", "sim1_status", "sim2_status",
    ]
    records: list[dict[str, Any]] = []
    for row in predictions[columns].to_dict("records"):
        converted: dict[str, Any] = {}
        for key, value in row.items():
            if pd.isna(value):
                converted[key] = None
            elif isinstance(value, pd.Timestamp):
                converted[key] = value.date().isoformat()
            elif isinstance(value, (np.integer, np.floating)):
                converted[key] = value.item()
            else:
                converted[key] = value
        records.append(converted)
    return records


def build_research_report(
    db_path: Path | str | None = None,
    *,
    initial_capital: float = DEFAULT_INITIAL_CAPITAL,
    fee_bps: float = DEFAULT_FEE_BPS,
    today: date | None = None,
) -> dict[str, Any]:
    """Run the experiment without downloading data, placing orders, or writing results."""
    today = today or date.today()
    events, prices, source = load_research_inputs(db_path)
    dataset, series, coverage = build_research_dataset(
        events, prices, source["market_ticker"], source["sector_ticker"], horizon=HORIZON
    )
    latest_session = series["STLA"].index.max()
    if latest_session.date() >= today:
        raise ResearchDataError(
            "The latest STLA daily bar is today or in the future; use completed daily prices only."
        )
    train, test, purged = split_holdout(dataset)
    fitted, selected, folds = fit_models(train)
    models, predictions = evaluate_models(fitted, test, selected)
    backtest, predictions = backtest_predictions(
        predictions, series["STLA"], series[source["market_ticker"]],
        horizon=HORIZON, initial_capital=initial_capital, fee_bps=fee_bps,
    )
    base_rate = float(train[TO_PREDICT].mean())
    baseline = {
        "description": "Constant positive probability equal to the training-set positive rate.",
        "probability_positive": base_rate,
        "holdout": classification_metrics(
            test[TO_PREDICT].to_numpy(dtype=int), np.full(len(test), base_rate)
        ),
        "always_positive_holdout": classification_metrics(
            test[TO_PREDICT].to_numpy(dtype=int), np.ones(len(test))
        ),
    }
    backtest["probability_strategy_excess_total_return"] = (
        backtest["sim2_probability_sized"]["total_return"]
        - backtest["market_index_buy_and_hold"]["total_return"]
    )
    warnings = [
        "Research only: model probabilities are uncalibrated and hypothetical fills are not orders.",
        "Historical price revisions, event-rule changes and incomplete point-in-time archives can bias results.",
        "Adjusted OHLC prices approximate total returns; spreads, taxes, financing and real fills are not modeled.",
        "The S&P 500 price index is a non-investable benchmark and excludes dividend reinvestment.",
        "SEC filings and event classifications are excluded from model features because historical "
        "point-in-time availability is not established.",
    ]
    if len(train) < 100 or len(test) < 30:
        warnings.append("The training or holdout sample is small; results are highly uncertain.")
    if backtest["sim1_all_events"]["calendar_days"] < 365:
        warnings.append("The holdout is shorter than one year; annualized metrics are unstable.")
    if coverage["unverified_outcome_windows"]:
        warnings.append(
            f"{coverage['unverified_outcome_windows']} completed outcome windows precede or exceed "
            "benchmark coverage and could not be cross-checked for missing sessions."
        )
    if coverage["invalid_outcome_windows"]:
        warnings.append(
            f"{coverage['invalid_outcome_windows']} outcome windows were excluded due to mismatched "
            "STLA and benchmark sessions."
        )
    if source["warehouse_price_rows"] <= 1_000_000:
        warnings.append("The warehouse does not contain more than one million price records.")

    return {
        "status": "succeeded",
        "generated_at": _now(),
        "scope": "STLA event-based research, not investment advice or live trading",
        "horizon_sessions": HORIZON,
        "target": "Positive adjusted return from the next session open to the fifth session close",
        "source_data": {
            **source,
            "stla_price_rows": len(series["STLA"]),
            "market_price_rows": len(series[source["market_ticker"]]),
            "sector_price_rows": len(series[source["sector_ticker"]]),
            "last_stla_session": latest_session.date().isoformat(),
            "events": len(dataset),
            "completed_outcomes": int(dataset[TO_PREDICT].notna().sum()),
            "pending_outcomes": int(dataset["exit_date"].isna().sum()),
            **coverage,
        },
        "features": FEATURE_DESCRIPTIONS,
        "eda_training_only": training_eda(train),
        "validation": {
            "training_events": len(train),
            "holdout_events": len(test),
            "purged_training_events": purged,
            "first_training_event": train["event_date"].min().date().isoformat(),
            "last_training_outcome": train["exit_date"].max().date().isoformat(),
            "first_holdout_event": test["event_date"].min().date().isoformat(),
            "last_holdout_event": test["event_date"].max().date().isoformat(),
            "folds": folds,
            "selection": "Lowest purged training-fold Brier score; holdout never selects the model.",
        },
        "models": models,
        "baseline": baseline,
        "selected_model": selected,
        "diagnostics": prediction_diagnostics(predictions),
        "improvement_ideas": [
            "Extend price and benchmark coverage and collect a larger untouched future holdout.",
            "Inspect false positives and negatives by month and event direction before proposing features.",
            "Archive timestamped SEC filings as they arrive before considering them as model inputs.",
            "Evaluate new features, probability calibration and trading rules on training folds only.",
        ],
        "backtest": backtest,
        "predictions": _prediction_records(predictions),
        "latest_prediction": _latest_prediction(dataset, latest_session, today),
        "warnings": warnings,
    }


def run_research(
    db_path: Path | str | None = None,
    report_path: Path | str = DEFAULT_REPORT,
    *,
    initial_capital: float = DEFAULT_INITIAL_CAPITAL,
    fee_bps: float = DEFAULT_FEE_BPS,
) -> dict[str, Any]:
    """Publish a complete report or replace stale output with an explicit failure."""
    report_path = Path(report_path)
    try:
        report = build_research_report(db_path, initial_capital=initial_capital, fee_bps=fee_bps)
        write_json(report_path, report)
        return report
    except Exception as exc:
        logger.exception("Prediction research failed")
        try:
            message = str(exc) if isinstance(exc, ResearchDataError) else "Research failed; check the server logs."
            publish_research_failure(report_path, message)
        except (OSError, ValueError):
            logger.exception("Could not publish the research failure")
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", type=Path, help="Warehouse path (defaults to DUCKDB_PATH)")
    parser.add_argument("--output", type=Path, default=DEFAULT_REPORT, help="Atomic JSON report path")
    parser.add_argument("--capital", type=float, default=DEFAULT_INITIAL_CAPITAL)
    parser.add_argument("--fee-bps", type=float, default=DEFAULT_FEE_BPS, help="Transaction cost per side")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        report = run_research(args.db_path, args.output, initial_capital=args.capital, fee_bps=args.fee_bps)
    except (ResearchDataError, OSError):
        return 1
    print(
        f"Research report: {args.output} | selected model: {report['selected_model']} | "
        f"holdout events: {report['validation']['holdout_events']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
