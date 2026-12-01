"""Read-only prediction and backtest research report."""

from flask import Blueprint, jsonify

from api.services.research_service import get_research_report

research_bp = Blueprint("research", __name__)


@research_bp.get("/research")
def research_report():
    report = get_research_report()
    return jsonify(report), 200 if report["status"] == "succeeded" else 503
