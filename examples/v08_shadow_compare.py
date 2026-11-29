"""Compare archived rules with optional model notes on one frozen research snapshot."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from investment_engine.agent_execution import _public_context, execute_agents
from investment_engine.agent_runtime import _compact_hypotheses
from investment_engine.report_store import ReportStore


def compare_shadow(
    root: Path, baseline_id: str, *, run_model: bool = False, fixture: bool = False,
) -> dict[str, Any]:
    """Save one paired research comparison in the local report store."""
    store = ReportStore(root)
    archived = store.get(baseline_id)
    if archived is None or archived.get("kind") != "research_analysis":
        raise ValueError("Provide an existing research_analysis report ID")

    report = archived["report"]
    entity_id = report["entity_id"]
    as_of = report["as_of"]
    context = report["context"]
    if context.get("entity_id") != entity_id or context.get("as_of") != as_of:
        raise ValueError("Archived context does not match the report asset and cutoff")
    if report.get("action") != "no_trade" or report.get("orders_enabled") is not False:
        raise ValueError("An archived read-only report is required")

    if context.get("asset_class") == "stock" and not any(
        fact.get("eligible_for_assessment") is True for fact in context["financial_facts"]
    ):
        # Apply the stock evidence gate used by the normal research entry point.
        context = {**context, "industry_observations": []}

    public_context = _public_context(context)
    hypotheses = _compact_hypotheses(report["hypothesis_results"])
    inputs = {"context": public_context, "hypotheses": hypotheses}
    fingerprint = hashlib.sha256(
        json.dumps(inputs, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()

    candidate = execute_agents(public_context, hypotheses=hypotheses) if run_model else None
    model_audit = candidate["model_audit"] if candidate else None
    candidate_available = candidate is not None and candidate["status"] == "completed"
    decision = report["decision_report"]
    comparison = {
        "schema_version": "1",
        "entity_id": entity_id,
        "asset_class": report["asset_class"],
        "as_of": as_of,
        "baseline_report_id": baseline_id,
        "baseline_release": report["release"],
        "model_input_sha256": fingerprint,
        "data_kind": "synthetic_fixture" if fixture else "research_archive",
        "status": "ready_for_review" if candidate_available else "not_evaluable",
        "reference": {
            "decision_status": decision["decision_status"],
            "hypotheses": hypotheses,
            "missing_evidence": decision["missing_evidence"],
            "market_status": report["market_data"]["status"],
            "valuation_status": report["valuation"]["status"],
            "risk_status": report["portfolio_risk"]["status"],
        },
        "model_status": candidate["status"] if candidate else "not_requested",
        "model_gateway": model_audit["gateway"] if model_audit else None,
        "model_usage": model_audit["totals"] if model_audit else {"calls": 0, "cost": None},
        "model_call_attempts": model_audit["calls"] if model_audit else [],
        "model_errors": candidate["errors"] if candidate else [],
        "roles": candidate["roles"] if candidate else {},
        "source_ids_cited": sorted({
            source_id for role in candidate["roles"].values()
            for source_id in role["citations"]
        }) if candidate else [],
        "action": "no_trade",
        "eligible_for_trading": False,
        "orders_enabled": False,
    }
    saved = store.save("research_shadow", entity_id, comparison)
    return {**comparison, "audit": saved}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_dir", type=Path, help="Local research data directory")
    parser.add_argument("baseline_report_id", help="Archived research_analysis report ID")
    parser.add_argument("--run-model", action="store_true", help="Allow the configured model gateway")
    parser.add_argument("--fixture", action="store_true", help="Label synthetic test evidence")
    args = parser.parse_args()
    result = compare_shadow(args.data_dir, args.baseline_report_id, run_model=args.run_model, fixture=args.fixture)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
