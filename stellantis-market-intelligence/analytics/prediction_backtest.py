"""Cost-aware, one-position event backtests and benchmark comparisons."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from analytics.prediction_data import ResearchDataError

DEFAULT_INITIAL_CAPITAL = 10_000.0
DEFAULT_FEE_BPS = 10.0
PROBABILITY_THRESHOLD = 0.55
HIGH_PROBABILITY_THRESHOLD = 0.65


def probability_allocation(probability: float) -> float:
    if probability >= HIGH_PROBABILITY_THRESHOLD:
        return 1.0
    if probability >= PROBABILITY_THRESHOLD:
        return 0.5
    return 0.0


def performance_metrics(equity: pd.Series, initial_capital: float) -> dict[str, Any]:
    returns = equity.pct_change(fill_method=None)
    returns.iloc[0] = equity.iloc[0] / initial_capital - 1
    days = (equity.index[-1] - equity.index[0]).days
    years = days / 365.25
    volatility = returns.std(ddof=1)
    peaks = np.maximum.accumulate(np.r_[initial_capital, equity.to_numpy()])[1:]
    rolling = equity / equity.shift(21) - 1
    return {
        "initial_capital": float(initial_capital),
        "final_equity": float(equity.iloc[-1]),
        "total_return": float(equity.iloc[-1] / initial_capital - 1),
        "cagr": float((equity.iloc[-1] / initial_capital) ** (1 / years) - 1) if years > 0 else None,
        "sharpe_zero_risk_free": (
            float(returns.mean() / volatility * np.sqrt(252))
            if pd.notna(volatility) and volatility > 0 else None
        ),
        "max_drawdown": float((equity.to_numpy() / peaks - 1).min()),
        "latest_21_session_return": float(rolling.iloc[-1]) if pd.notna(rolling.iloc[-1]) else None,
        "sessions": int(len(equity)),
        "calendar_days": int(days),
    }


def _simulate(
    predictions: pd.DataFrame,
    prices: pd.DataFrame,
    allocation_column: str,
    initial_capital: float,
    fee_rate: float,
) -> tuple[pd.Series, list[dict[str, Any]], dict[str, str], int]:
    cash = initial_capital
    position: dict[str, Any] | None = None
    signals = {row.entry_date: row for row in predictions.itertuples(index=False)}
    equity: list[float] = []
    trades: list[dict[str, Any]] = []
    statuses: dict[str, str] = {}
    exposed_sessions = 0
    for session, price in prices.iterrows():
        signal = signals.get(session)
        if signal is not None:
            allocation = float(getattr(signal, allocation_column))
            if allocation == 0:
                statuses[signal.event_id] = "below_threshold"
            elif position is not None:
                statuses[signal.event_id] = "overlap"
            else:
                invested = cash * allocation
                entry_price = float(price["adjusted_open"])
                units = invested / (entry_price * (1 + fee_rate))
                position = {
                    "event_id": signal.event_id,
                    "event_date": signal.event_date,
                    "entry_date": session,
                    "exit_date": signal.exit_date,
                    "probability": float(signal.probability),
                    "allocation": allocation,
                    "entry_adjusted_open": entry_price,
                    "investment": invested,
                    "units": units,
                    "entry_fee": invested - units * entry_price,
                }
                cash -= invested
                statuses[signal.event_id] = "executed"
        if position is not None:
            exposed_sessions += 1
            if position["exit_date"] == session:
                exit_price = float(price["adj_close"])
                gross_proceeds = position["units"] * exit_price
                exit_fee = gross_proceeds * fee_rate
                proceeds = gross_proceeds - exit_fee
                cash += proceeds
                trades.append({
                    "event_id": position["event_id"],
                    "event_date": position["event_date"].date().isoformat(),
                    "entry_date": position["entry_date"].date().isoformat(),
                    "exit_date": session.date().isoformat(),
                    "probability": position["probability"],
                    "allocation": position["allocation"],
                    "entry_adjusted_open": position["entry_adjusted_open"],
                    "exit_adjusted_close": exit_price,
                    "investment": position["investment"],
                    "entry_fee": position["entry_fee"],
                    "exit_fee": exit_fee,
                    "net_profit": proceeds - position["investment"],
                    "net_return_on_investment": proceeds / position["investment"] - 1,
                })
                position = None
        equity.append(cash + (
            position["units"] * float(price["adj_close"]) if position is not None else 0.0
        ))
    if position is not None or len(statuses) != len(predictions):
        raise ResearchDataError("The simulation did not process and close every eligible event")
    return pd.Series(equity, index=prices.index), trades, statuses, exposed_sessions


def backtest_predictions(
    predictions: pd.DataFrame,
    stock: pd.DataFrame,
    benchmark: pd.DataFrame,
    horizon: int = 5,
    initial_capital: float = DEFAULT_INITIAL_CAPITAL,
    fee_bps: float = DEFAULT_FEE_BPS,
) -> tuple[dict[str, Any], pd.DataFrame]:
    """Compare two event strategies with buy-and-hold over exactly the same dates."""
    if predictions.empty:
        raise ResearchDataError("No held-out predictions are available for backtesting")
    if (
        horizon < 1 or not np.isfinite(initial_capital) or initial_capital <= 0
        or not np.isfinite(fee_bps) or not 0 <= fee_bps < 10_000
    ):
        raise ResearchDataError("Invalid horizon, capital, or transaction cost")
    predictions = predictions.sort_values("event_date").copy()
    if predictions["event_id"].duplicated().any() or predictions["entry_date"].duplicated().any():
        raise ResearchDataError("Backtest events must have unique identifiers and entry dates")
    if (
        not np.isfinite(predictions["probability"].to_numpy(dtype=float)).all()
        or not predictions["probability"].between(0, 1).all()
    ):
        raise ResearchDataError("Backtest probabilities must be finite values between zero and one")
    for row in predictions.itertuples(index=False):
        position = stock.index.get_indexer([row.event_date])[0]
        if (
            position < 0 or position + horizon >= len(stock)
            or stock.index[position + 1] != row.entry_date
            or stock.index[position + horizon] != row.exit_date
        ):
            raise ResearchDataError(f"Invalid entry or exit session for {row.event_id}")

    start = predictions["entry_date"].min()
    end = predictions["exit_date"].max()
    stock_window = stock.loc[start:end]
    benchmark_window = benchmark.loc[start:end]
    if stock_window.empty or not stock_window.index.equals(benchmark_window.index):
        raise ResearchDataError(
            "STLA and the market benchmark must have matching daily sessions throughout the holdout; "
            "repair or extend the missing price history."
        )

    fee_rate = fee_bps / 10_000
    predictions["sim1_allocation"] = 1.0
    predictions["sim2_allocation"] = predictions["probability"].map(probability_allocation)
    net_trade_return = (
        predictions["exit_adjusted_close"] * (1 - fee_rate)
        / (predictions["entry_adjusted_open"] * (1 + fee_rate)) - 1
    )
    predictions["sim1_vector_return"] = net_trade_return
    predictions["sim2_vector_return"] = net_trade_return * predictions["sim2_allocation"]

    sim1, trades1, statuses1, exposed1 = _simulate(
        predictions, stock_window, "sim1_allocation", initial_capital, fee_rate
    )
    sim2, trades2, statuses2, exposed2 = _simulate(
        predictions, stock_window, "sim2_allocation", initial_capital, fee_rate
    )
    predictions["sim1_status"] = predictions["event_id"].map(statuses1)
    predictions["sim2_status"] = predictions["event_id"].map(statuses2)

    benchmark_equity = initial_capital * benchmark_window["adj_close"] / benchmark_window["adjusted_open"].iloc[0]
    stock_equity = (
        initial_capital * stock_window["adj_close"] / (stock_window["adjusted_open"].iloc[0] * (1 + fee_rate))
    ).copy()
    stock_equity.iloc[-1] *= 1 - fee_rate

    def strategy_result(equity: pd.Series, trades: list[dict[str, Any]], exposed: int) -> dict[str, Any]:
        return {
            **performance_metrics(equity, initial_capital),
            "trade_count": len(trades),
            "exposure_fraction": exposed / len(equity),
            "trades": trades,
        }

    report = {
        "start": start.date().isoformat(),
        "end": end.date().isoformat(),
        "fee_bps_per_side": float(fee_bps),
        "sim1_all_events": strategy_result(sim1, trades1, exposed1),
        "sim2_probability_sized": strategy_result(sim2, trades2, exposed2),
        "market_index_buy_and_hold": performance_metrics(benchmark_equity, initial_capital),
        "stla_buy_and_hold": performance_metrics(stock_equity, initial_capital),
        "daily_equity": [
            {
                "date": date.date().isoformat(),
                "sim1_all_events": float(sim1.loc[date]),
                "sim2_probability_sized": float(sim2.loc[date]),
                "market_index_buy_and_hold": float(benchmark_equity.loc[date]),
                "stla_buy_and_hold": float(stock_equity.loc[date]),
            }
            for date in stock_window.index
        ],
    }
    return report, predictions
