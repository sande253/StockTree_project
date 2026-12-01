"""Read the latest published research report without running a model in a request."""

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from typing import Any

from analytics.prediction_research import DEFAULT_REPORT
from storage.artifacts import read_json

logger = logging.getLogger(__name__)


def get_research_report(path: Path | str | None = None) -> dict[str, Any]:
    path = Path(path) if path is not None else DEFAULT_REPORT
    try:
        report = read_json(path)
        if not isinstance(report, dict) or report.get("status") not in {"running", "unavailable", "succeeded"}:
            raise ValueError("Invalid prediction research report")
        if report["status"] == "succeeded":
            latest = report["latest_prediction"]
            age = (date.today() - date.fromisoformat(latest["as_of"])).days
            if age < 0:
                raise ValueError("Research report has a future as-of date")
            latest["age_calendar_days"] = age
            report["data_freshness"] = "stale" if age > 7 else "recent"
            if age > 7 and latest["status"] == "current":
                latest.update(
                    status="stale",
                    hypothetical_allocation_if_flat=None,
                    message="Stored prices are more than seven calendar days old; no current paper entry is shown.",
                )
        return report
    except FileNotFoundError:
        return {"status": "not_run", "error": "No research report yet. Run the research workflow first."}
    except (OSError, ValueError, KeyError, TypeError):
        logger.exception("Could not read the prediction research report")
        return {"status": "unavailable", "error": "Research report is unavailable; check the server logs."}
