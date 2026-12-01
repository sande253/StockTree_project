"""Point-in-time prediction and paper-trading research tests."""

from __future__ import annotations

import json
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from analytics.prediction_backtest import backtest_predictions
from analytics.prediction_data import (
    FEATURE_COLUMNS,
    ResearchDataError,
    build_research_dataset,
)
from analytics.prediction_models import prediction_diagnostics, purged_folds, split_holdout
from analytics.prediction_research import run_research


@pytest.fixture
def history():
    dates = pd.bdate_range(end=pd.Timestamp(date.today() - timedelta(days=1)), periods=190)
    index = np.arange(len(dates))
    frames = []
    for ticker, base, scale in (("STLA", 100, 1.0), ("^GSPC", 400, 0.3), ("CARZ", 50, 0.5)):
        returns = 0.001 + scale * 0.022 * np.sin(index * 0.7)
        close = base * np.cumprod(1 + returns)
        previous = np.r_[close[0], close[:-1]]
        open_ = previous * (1 + 0.002 * np.cos(index))
        frames.append(pd.DataFrame({
            "ticker": ticker, "date": dates, "open": open_,
            "high": np.maximum(open_, close) * 1.01,
            "low": np.minimum(open_, close) * 0.99,
            "close": close, "adj_close": close,
            "volume": 1000 + (index * 37) % 500, "source": "test",
        }))
    prices = pd.concat(frames, ignore_index=True)
    event_indices = list(range(20, len(dates), 4))
    if event_indices[-1] != len(dates) - 1:
        event_indices.append(len(dates) - 1)
    events = pd.DataFrame({
        "event_id": [f"STLA-{dates[i].date()}" for i in event_indices],
        "event_date": dates[event_indices],
        "z_score": np.sin(np.array(event_indices) * 0.7),
        "volume_z_score": np.cos(np.array(event_indices) * 0.7),
        "volatility": 0.02,
        "combined_score": 0.5,
        "detection_method": "absolute_return,abnormal_volume",
    })
    return events, prices


def _dataset(history):
    events, prices = history
    return build_research_dataset(events, prices, "^GSPC", "CARZ")


def test_features_do_not_change_when_future_prices_change(history):
    events, prices = history
    original, _, _ = _dataset(history)
    event_date = events.iloc[5]["event_date"]
    stock_dates = prices.loc[prices["ticker"] == "STLA", "date"].reset_index(drop=True)
    event_position = stock_dates[stock_dates == event_date].index[0]
    entry_date = stock_dates[event_position + 1]
    revised = prices.copy()
    later_stock = (revised["ticker"] == "STLA") & (revised["date"] > entry_date)
    for column in ("open", "high", "low", "close", "adj_close"):
        revised.loc[later_stock, column] *= 1.5
    changed, _, _ = build_research_dataset(events, revised, "^GSPC", "CARZ")
    before = original.loc[original["event_date"] == event_date].iloc[0]
    after = changed.loc[changed["event_date"] == event_date].iloc[0]
    pd.testing.assert_series_equal(before[FEATURE_COLUMNS], after[FEATURE_COLUMNS], check_names=False)
    assert before["future_return"] != pytest.approx(after["future_return"])
    assert before["entry_date"] == stock_dates[event_position + 1]
    assert before["exit_date"] == stock_dates[event_position + 5]
    assert before["future_return"] == pytest.approx(
        before["exit_adjusted_close"] / before["entry_adjusted_open"] - 1
    )
    assert pd.isna(original.iloc[-1]["target"])


def test_split_and_validation_purge_overlapping_outcomes(history):
    dataset, _, _ = _dataset(history)
    train, test, purged = split_holdout(dataset)
    assert purged > 0
    assert train["exit_date"].max() < test["event_date"].min()
    folds, _ = purged_folds(train)
    assert len(folds) >= 2
    for train_indices, validation_indices in folds:
        assert train.iloc[train_indices]["exit_date"].max() < train.iloc[validation_indices]["event_date"].min()


def test_missing_event_details_are_not_mislabeled(history):
    events, prices = history
    events = events.copy()
    events.loc[events.index[0], "detection_method"] = None
    dataset, _, _ = build_research_dataset(events, prices, "^GSPC", "CARZ")
    triggers = [name for name in FEATURE_COLUMNS if name.startswith("trigger_")]
    assert dataset.loc[0, triggers].isna().all()

    prediction = dataset.iloc[[0]].copy()
    prediction["event_return"] = np.nan
    prediction["probability"] = 0.6
    diagnostics = prediction_diagnostics(prediction)
    assert diagnostics["groups"]["event_direction"][0]["group"] == "unknown"


def test_mismatched_known_sessions_exclude_the_affected_outcome(history):
    events, prices = history
    event_date = events.iloc[8]["event_date"]
    stock_dates = prices.loc[prices["ticker"] == "STLA", "date"].reset_index(drop=True)
    position = stock_dates[stock_dates == event_date].index[0]
    missing_date = stock_dates[position + 2]
    prices = prices.loc[~((prices["ticker"] == "^GSPC") & (prices["date"] == missing_date))]
    dataset, _, coverage = build_research_dataset(events, prices, "^GSPC", "CARZ")
    assert pd.isna(dataset.loc[dataset["event_date"] == event_date, "target"].iloc[0])
    assert coverage["invalid_outcome_windows"] > 0


def test_exact_backtest_costs_reinvestment_and_overlap():
    dates = pd.bdate_range("2025-01-01", periods=13)
    stock = pd.DataFrame({"adjusted_open": 100.0, "adj_close": 100.0}, index=dates)
    stock.loc[dates[5], "adj_close"] = 110.0
    stock.loc[dates[10], "adj_close"] = 120.0
    benchmark = pd.DataFrame({"adjusted_open": 100.0, "adj_close": 100.0}, index=dates)
    predictions = pd.DataFrame([
        {
            "event_id": "first", "event_date": dates[0], "entry_date": dates[1], "exit_date": dates[5],
            "entry_adjusted_open": 100.0, "exit_adjusted_close": 110.0, "probability": 0.60,
        },
        {
            "event_id": "overlap", "event_date": dates[1], "entry_date": dates[2], "exit_date": dates[6],
            "entry_adjusted_open": 100.0, "exit_adjusted_close": 100.0, "probability": 0.90,
        },
        {
            "event_id": "after-exit", "event_date": dates[5], "entry_date": dates[6], "exit_date": dates[10],
            "entry_adjusted_open": 100.0, "exit_adjusted_close": 120.0, "probability": 0.90,
        },
    ])
    report, rows = backtest_predictions(predictions, stock, benchmark)
    net = 1.1 * (0.999 / 1.001) - 1
    next_net = 1.2 * (0.999 / 1.001) - 1
    assert report["sim1_all_events"]["final_equity"] == pytest.approx(10_000 * (1 + net) * (1 + next_net))
    assert report["sim2_probability_sized"]["final_equity"] == pytest.approx(
        10_000 * (1 + 0.5 * net) * (1 + next_net)
    )
    assert report["market_index_buy_and_hold"]["total_return"] == pytest.approx(0)
    assert rows["sim1_status"].tolist() == ["executed", "overlap", "executed"]
    assert rows["sim2_status"].tolist() == ["executed", "overlap", "executed"]
    assert rows.iloc[0]["sim1_vector_return"] == pytest.approx(net)
    assert rows.iloc[0]["sim2_vector_return"] == pytest.approx(net * 0.5)
    with pytest.raises(ResearchDataError, match="matching daily sessions"):
        backtest_predictions(predictions, stock, benchmark.drop(dates[3]))


def test_end_to_end_report_and_dashboard(tmp_path, monkeypatch, history):
    from events.detector import persist_events
    from ingestion.market_data import upsert_price_data
    from storage.artifacts import read_json

    events, prices = history
    db_path = tmp_path / "market.duckdb"
    price_rows = prices.copy()
    price_rows["interval"] = "1d"
    upsert_price_data(price_rows, db_path=db_path)
    stored_events = events.copy()
    stored_events["ticker"] = "STLA"
    stored_events["return"] = 0.03
    stored_events["severity"] = "low"
    stored_events["direction"] = "positive"
    persist_events(stored_events, db_path=db_path)
    report_path = tmp_path / "research.json"
    result = run_research(db_path, report_path)
    assert result["status"] == "succeeded"
    assert set(result["models"]) == {"decision_tree", "random_forest", "logistic_regression"}
    assert result["baseline"]["probability_positive"] == pytest.approx(
        result["eda_training_only"]["positive_rate"]
    )
    assert result["baseline"]["always_positive_holdout"]["accuracy"] == pytest.approx(
        sum(row["target"] for row in result["predictions"]) / len(result["predictions"])
    )
    assert len(result["features"]) >= 20
    assert result["latest_prediction"]["status"] == "current"
    assert result["latest_prediction"]["as_of"] == result["source_data"]["last_stla_session"]
    assert result["predictions"][0]["sim1_status"] in {"executed", "overlap"}
    assert len(result["backtest"]["daily_equity"]) > 0
    json.dumps(read_json(report_path), allow_nan=False)

    from api.services import research_service
    from api.main import create_app

    monkeypatch.setattr(research_service, "DEFAULT_REPORT", report_path)
    monkeypatch.setenv("DUCKDB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "false")
    app = create_app()
    app.config["TESTING"] = True
    client = app.test_client()
    assert client.get("/api/research").get_json()["selected_model"] == result["selected_model"]
    page = client.get("/research")
    assert page.status_code == 200
    assert b"Held-out strategy comparison" in page.data
    assert b"Always-positive baseline" in page.data
    assert b"no orders or investment advice" in page.data
    report_path.unlink()
    unavailable = client.get("/api/research")
    assert unavailable.status_code == 503
    assert unavailable.get_json()["status"] == "not_run"
    app.extensions["maintenance"].shutdown()


def test_failed_research_replaces_previous_report(tmp_path):
    report_path = tmp_path / "research.json"
    report_path.write_text('{"status": "succeeded"}', encoding="utf-8")
    with pytest.raises(ResearchDataError, match="No STLA events"):
        run_research(tmp_path / "empty.duckdb", report_path)
    failure = json.loads(report_path.read_text(encoding="utf-8"))
    assert failure["status"] == "unavailable"
    assert "No STLA events" in failure["error"]


def test_serving_an_old_report_suppresses_stale_paper_allocation(tmp_path):
    from api.services.research_service import get_research_report
    from storage.artifacts import write_json

    path = tmp_path / "research.json"
    write_json(path, {
        "status": "succeeded",
        "latest_prediction": {
            "as_of": (date.today() - timedelta(days=8)).isoformat(),
            "status": "current",
            "hypothetical_allocation_if_flat": 1.0,
        },
    })
    report = get_research_report(path)
    assert report["data_freshness"] == "stale"
    assert report["latest_prediction"]["status"] == "stale"
    assert report["latest_prediction"]["hypothetical_allocation_if_flat"] is None

def _flat_prices(dates, start_price, step=0.0):
    close = start_price * (1 + step) ** np.arange(len(dates))
    return pd.DataFrame({"adjusted_open": close, "adj_close": close}, index=dates)


def test_relative_target_compares_with_spy_over_the_same_window():
    from analytics.walk_forward import add_relative_target

    dates = pd.bdate_range("2024-01-01", periods=10)
    spy = _flat_prices(dates, 100.0)
    spy.loc[dates[5], "adj_close"] = 103.0
    dataset = pd.DataFrame({
        "entry_date": [dates[1], dates[1]],
        "exit_date": [dates[5], dates[5]],
        "future_return": [0.02, 0.05],
    })
    labelled = add_relative_target(dataset, spy)
    assert labelled["spy_future_return"].tolist() == pytest.approx([0.03, 0.03])
    assert labelled["relative_target"].tolist() == [0.0, 1.0]


def test_spy_overlay_switches_only_on_confident_signals_and_returns_to_spy():
    from analytics.walk_forward import simulate_overlay

    dates = pd.bdate_range("2024-01-01", periods=12)
    stock = _flat_prices(dates, 10.0, step=0.01)
    spy = _flat_prices(dates, 100.0)
    predictions = pd.DataFrame({
        "event_id": ["confident", "weak"],
        "event_date": [dates[0], dates[6]],
        "entry_date": [dates[1], dates[7]],
        "exit_date": [dates[5], dates[11]],
        "probability": [0.7, 0.4],
    })
    overlay, benchmark, trades, statuses = simulate_overlay(predictions, stock, spy, 0.55, 1000.0, 0.0)
    assert statuses == {"confident": "executed", "weak": "below_threshold"}
    assert len(trades) == 1
    expected = stock.at[dates[5], "adj_close"] / stock.at[dates[1], "adjusted_open"] - 1
    assert trades[0]["excess_vs_spy"] == pytest.approx(expected)
    assert overlay.iloc[-1] == pytest.approx(1000.0 * (1 + expected))
    assert benchmark.iloc[-1] == pytest.approx(1000.0)

    _, _, costly, _ = simulate_overlay(predictions, stock, spy, 0.55, 1000.0, 0.001)
    assert costly[0]["excess_vs_spy"] < expected


def test_walk_forward_trains_only_on_outcomes_known_before_each_test_year(monkeypatch):
    import analytics.walk_forward as walk_forward

    dates = pd.bdate_range("2020-01-01", "2022-12-31")[::5]
    rng = np.random.default_rng(0)
    dataset = pd.DataFrame(rng.normal(size=(len(dates), len(FEATURE_COLUMNS))), columns=FEATURE_COLUMNS)
    dataset["event_id"] = [f"E{i}" for i in range(len(dates))]
    dataset["event_date"] = dates
    dataset["exit_date"] = dates + pd.offsets.BDay(5)
    dataset["target"] = (np.arange(len(dates)) % 2).astype(float)
    seen = []
    original = walk_forward.fit_models

    def spy_fit(train):
        seen.append(train)
        return original(train)

    monkeypatch.setattr(walk_forward, "fit_models", spy_fit)
    predictions, years = walk_forward.walk_forward_predict(dataset, "target", 2021)
    assert [year["year"] for year in years] == [2021, 2022]
    for train, year in zip(seen, (2021, 2022)):
        first_test = dataset.loc[dataset["event_date"].dt.year == year, "event_date"].min()
        assert train["exit_date"].max() < first_test
    assert predictions["event_date"].dt.year.min() == 2021
    assert predictions["probability"].between(0, 1).all()


@pytest.mark.parametrize("meets_criteria", [False, True])
def test_walk_forward_report_does_not_claim_historical_results_prove_an_edge(
    monkeypatch, history, meets_criteria
):
    import analytics.walk_forward as walk_forward

    events, prices = history
    spy = prices.loc[prices["ticker"] == "^GSPC"].copy()
    spy["ticker"] = "SPY"
    prices = pd.concat([prices, spy], ignore_index=True)
    monkeypatch.setattr(walk_forward, "load_prices", lambda db_path: prices)
    monkeypatch.setattr(walk_forward, "detect_research_events", lambda stock: events)

    def predict(dataset, target_column, first_test_year):
        return dataset.assign(target=dataset[target_column], probability=0.6), []

    def overlay(predictions, stock, spy, threshold, capital, fee_rate):
        sessions = stock.loc[predictions["entry_date"].min():predictions["exit_date"].max()].index
        final = capital * (1.1 if meets_criteria else 0.9)
        equity = pd.Series(np.linspace(capital, final, len(sessions)), index=sessions)
        benchmark = pd.Series(np.linspace(capital, capital * 1.05, len(sessions)), index=sessions)
        switches = [{"excess_vs_spy": 0.01 + index * 0.00001} for index in range(30)]
        statuses = dict.fromkeys(predictions["event_id"], "executed")
        return equity, benchmark, switches, statuses

    monkeypatch.setattr(walk_forward, "walk_forward_predict", predict)
    monkeypatch.setattr(walk_forward, "simulate_overlay", overlay)
    report = walk_forward.build_walk_forward_report(today=date.today())
    assert report["historical_criteria_met"] is meets_criteria
    assert "outperformance_demonstrated" not in report
    assert any("not independently preregistered" in warning for warning in report["warnings"])
    if meets_criteria:
        assert "independent future evaluation is required" in report["verdict"]
    else:
        assert "no benchmark outperformance is claimed" in report["verdict"]
