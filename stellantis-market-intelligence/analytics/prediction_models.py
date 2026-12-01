"""Chronological model selection and evaluation for event research."""

from __future__ import annotations

from math import ceil
from typing import Any

import numpy as np
import pandas as pd
from sklearn.base import clone
from sklearn.ensemble import RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import ParameterGrid, TimeSeriesSplit
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.tree import DecisionTreeClassifier

from analytics.prediction_data import FEATURE_COLUMNS, ResearchDataError, TO_PREDICT

MIN_TRAIN_EVENTS = 12
MIN_TEST_EVENTS = 4
MIN_FOLD_TRAIN_EVENTS = 6


def split_holdout(dataset: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, int]:
    """Reserve the last quarter of completed events and purge overlapping labels."""
    completed = dataset.loc[dataset[TO_PREDICT].notna()].sort_values("event_date").reset_index(drop=True)
    test_count = max(MIN_TEST_EVENTS, ceil(len(completed) * 0.25))
    if len(completed) < MIN_TRAIN_EVENTS + test_count:
        raise ResearchDataError(
            f"Need at least {MIN_TRAIN_EVENTS + test_count} completed events for a chronological "
            f"holdout; found {len(completed)}. Ingest more history."
        )
    possible_train = completed.iloc[:-test_count]
    test = completed.iloc[-test_count:].copy()
    train = possible_train.loc[possible_train["exit_date"] < test["event_date"].iloc[0]].copy()
    purged = len(possible_train) - len(train)
    if len(train) < MIN_TRAIN_EVENTS or train[TO_PREDICT].nunique() < 2:
        raise ResearchDataError(
            f"After purging overlapping outcomes, training needs at least {MIN_TRAIN_EVENTS} "
            f"events and both target classes; found {len(train)} events and "
            f"{train[TO_PREDICT].nunique()} classes."
        )
    return train.reset_index(drop=True), test.reset_index(drop=True), purged


def purged_folds(train: pd.DataFrame) -> tuple[list[tuple[np.ndarray, np.ndarray]], list[dict[str, Any]]]:
    """Make expanding validation folds whose training outcomes are already known."""
    train = train.sort_values("event_date").reset_index(drop=True)
    if len(train) < MIN_TRAIN_EVENTS:
        raise ResearchDataError(f"Need at least {MIN_TRAIN_EVENTS} events for model selection")
    folds: list[tuple[np.ndarray, np.ndarray]] = []
    details: list[dict[str, Any]] = []
    for candidate_train, validation in TimeSeriesSplit(n_splits=3).split(train):
        first_validation_date = train.iloc[validation]["event_date"].min()
        train_indices = candidate_train[
            (train.iloc[candidate_train]["exit_date"] < first_validation_date).to_numpy()
        ]
        if (
            len(train_indices) < MIN_FOLD_TRAIN_EVENTS
            or train.iloc[train_indices][TO_PREDICT].nunique() < 2
        ):
            continue
        folds.append((train_indices, validation))
        details.append({
            "train_events": int(len(train_indices)),
            "validation_events": int(len(validation)),
            "last_training_outcome": train.iloc[train_indices]["exit_date"].max().date().isoformat(),
            "first_validation_event": first_validation_date.date().isoformat(),
        })
    if len(folds) < 2:
        raise ResearchDataError(
            "Need at least two chronological validation folds with six training events "
            "and both target classes. Ingest more history."
        )
    return folds, details


def _pipelines() -> dict[str, tuple[Pipeline, list[dict[str, Any]]]]:
    imputer = SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True)
    return {
        "decision_tree": (
            Pipeline([
                ("impute", clone(imputer)),
                ("model", DecisionTreeClassifier(min_samples_leaf=2, random_state=42)),
            ]),
            list(ParameterGrid({"model__max_depth": [2, 4]})),
        ),
        "random_forest": (
            Pipeline([
                ("impute", clone(imputer)),
                ("model", RandomForestClassifier(
                    n_estimators=60, min_samples_leaf=2, random_state=42, n_jobs=1
                )),
            ]),
            list(ParameterGrid({"model__max_depth": [2, 4]})),
        ),
        "logistic_regression": (
            Pipeline([
                ("impute", clone(imputer)),
                ("scale", StandardScaler()),
                ("model", LogisticRegression(max_iter=1000, solver="liblinear", random_state=42)),
            ]),
            list(ParameterGrid({"model__C": [0.1, 1.0]})),
        ),
    }


def _probabilities(model: Pipeline, features: pd.DataFrame) -> np.ndarray:
    classes = list(model.classes_)
    if 1 not in classes:
        raise ResearchDataError("A trained model does not contain the positive target class")
    return model.predict_proba(features)[:, classes.index(1)]


def fit_models(train: pd.DataFrame) -> tuple[dict[str, dict[str, Any]], str, list[dict[str, Any]]]:
    """Tune each model by out-of-fold Brier score; never inspect the holdout."""
    train = train.sort_values("event_date").reset_index(drop=True)
    folds, fold_details = purged_folds(train)
    features = train[FEATURE_COLUMNS]
    labels = train[TO_PREDICT].astype(int)
    fitted: dict[str, dict[str, Any]] = {}
    for name, (pipeline, candidates) in _pipelines().items():
        best_score = float("inf")
        best_params: dict[str, Any] | None = None
        for params in candidates:
            squared_errors: list[float] = []
            for train_indices, validation_indices in folds:
                model = clone(pipeline).set_params(**params)
                model.fit(features.iloc[train_indices], labels.iloc[train_indices])
                probabilities = _probabilities(model, features.iloc[validation_indices])
                squared_errors.extend((probabilities - labels.iloc[validation_indices].to_numpy()) ** 2)
            score = float(np.mean(squared_errors))
            if score < best_score:
                best_score, best_params = score, params
        if best_params is None:
            raise ResearchDataError(f"No valid hyperparameter candidate for {name}")
        model = clone(pipeline).set_params(**best_params)
        model.fit(features, labels)
        fitted[name] = {
            "estimator": model,
            "parameters": best_params,
            "validation_brier": best_score,
        }
    selected = min(fitted, key=lambda name: (fitted[name]["validation_brier"], name))
    return fitted, selected, fold_details


def classification_metrics(labels: np.ndarray, probabilities: np.ndarray) -> dict[str, Any]:
    predicted = probabilities >= 0.5
    positive = labels == 1
    tp = int(np.sum(predicted & positive))
    fp = int(np.sum(predicted & ~positive))
    fn = int(np.sum(~predicted & positive))
    tn = int(np.sum(~predicted & ~positive))
    return {
        "events": int(len(labels)),
        "accuracy": float(np.mean(predicted == positive)),
        "precision": float(tp / (tp + fp)) if tp + fp else None,
        "recall": float(tp / (tp + fn)) if tp + fn else None,
        "brier": float(np.mean((probabilities - labels) ** 2)),
        "roc_auc": float(roc_auc_score(labels, probabilities)) if len(np.unique(labels)) == 2 else None,
        "true_positive": tp,
        "false_positive": fp,
        "false_negative": fn,
        "true_negative": tn,
    }


def evaluate_models(
    fitted: dict[str, dict[str, Any]], test: pd.DataFrame, selected: str
) -> tuple[dict[str, dict[str, Any]], pd.DataFrame]:
    predictions = test.copy()
    results: dict[str, dict[str, Any]] = {}
    labels = test[TO_PREDICT].to_numpy(dtype=int)
    for name, info in fitted.items():
        probabilities = _probabilities(info["estimator"], test[FEATURE_COLUMNS])
        predictions[f"probability_{name}"] = probabilities
        results[name] = {
            "parameters": info["parameters"],
            "validation_brier": info["validation_brier"],
            "holdout": classification_metrics(labels, probabilities),
        }
    predictions["probability"] = predictions[f"probability_{selected}"]
    return results, predictions


def training_eda(train: pd.DataFrame) -> dict[str, Any]:
    """Describe only training outcomes so holdout findings cannot guide selection."""
    correlations: dict[str, float | None] = {}
    missing: dict[str, int] = {}
    for feature in FEATURE_COLUMNS:
        values = train[feature]
        missing[feature] = int(values.isna().sum())
        paired = train[[feature, TO_PREDICT]].dropna()
        if len(paired) < 2 or paired[feature].nunique() < 2 or paired[TO_PREDICT].nunique() < 2:
            correlations[feature] = None
        else:
            correlations[feature] = float(paired[feature].corr(paired[TO_PREDICT]))
    return {
        "events": int(len(train)),
        "positive_outcomes": int(train[TO_PREDICT].sum()),
        "positive_rate": float(train[TO_PREDICT].mean()),
        "feature_correlations_with_target": correlations,
        "feature_missing_counts": missing,
    }


def prediction_diagnostics(predictions: pd.DataFrame) -> dict[str, Any]:
    """Summarize held-out errors by event direction and calendar month."""
    data = predictions.copy()
    data["event_direction"] = np.select(
        [data["event_return"].isna(), data["event_return"] < 0],
        ["unknown", "negative"],
        default="nonnegative",
    )
    data["month"] = data["event_date"].dt.strftime("%m")
    groups: dict[str, list[dict[str, Any]]] = {}
    for name in ("event_direction", "month"):
        groups[name] = []
        for value, group in data.groupby(name, sort=True):
            metrics = classification_metrics(
                group[TO_PREDICT].to_numpy(dtype=int), group["probability"].to_numpy(dtype=float)
            )
            groups[name].append({"group": str(value), **metrics})
    errors = data.loc[(data["probability"] >= 0.5) != (data[TO_PREDICT] == 1)]
    return {
        "groups": groups,
        "misclassified_events": [
            {
                "event_id": row.event_id,
                "event_date": row.event_date.date().isoformat(),
                "probability": float(row.probability),
                "actual_positive": bool(row.target),
                "future_return": float(row.future_return),
            }
            for row in errors.itertuples(index=False)
        ],
    }


def predict_positive(model: Pipeline, row: pd.DataFrame) -> float:
    return float(_probabilities(model, row[FEATURE_COLUMNS])[0])
