import io
import json
import os
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from investment_engine import model_client
from investment_engine.evidence import EvidenceStore, Observation
from investment_engine.research_analysis import analyze_research
from investment_engine.report_store import ReportStore
from examples.v08_shadow_compare import compare_shadow


AS_OF = datetime.fromisoformat("2025-12-31T12:30:00+00:00")
SETTINGS = {
    "ENGINE_LLM_ENABLED": "true",
    "ENGINE_LLM_PROVIDER": "shadow-stub",
    "ENGINE_LLM_BASE_URL": "https://example.com/v1",
    "ENGINE_LLM_API_KEY": "synthetic-local-test",
    "ENGINE_LLM_MODEL": "fixture-model",
    "ENGINE_LLM_INPUT_COST_PER_MILLION": "1",
    "ENGINE_LLM_OUTPUT_COST_PER_MILLION": "2",
    "ENGINE_LLM_MAX_COST_USD": "1",
}


class StubTransport:
    def __init__(self, source_id):
        self.source_id = source_id
        self.calls = 0

    def open(self, request, *, timeout):
        wire = json.loads(request.data)
        role = ("research", "challenger", "risk_review")[self.calls]
        self.calls += 1
        text = json.dumps({
            "role": role,
            "verdict": "mixed",
            "summary": "Synthetic claim for paired replay verification",
            "supporting": [{"statement": "Fixture citation", "source_ids": [self.source_id]}],
            "contradicting": [],
            "key_gaps": ["Synthetic evidence only"],
            "confidence": 0.5,
        })
        response = io.BytesIO(json.dumps({
            "model": wire["model"],
            "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 40},
        }).encode())
        response.status = 200
        return response


class ShadowComparisonTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def baseline(self, *, reviewed):
        nav = Observation.create(
            series_id="fixture.nav", subject="510300", factor="fixture",
            metric="nav_per_share", value=4.2, unit="CNY/share",
            effective_at="2025-12-30T07:00:00+00:00", published_at="2025-12-30T09:00:00+00:00",
            retrieved_at="2025-12-31T00:00:00+00:00", source_name="shadow-stub",
            source_url="https://example.com/synthetic/nav", series_definition="Synthetic fixture",
            assessment="supporting", reviewed_by_human=reviewed, unit_verified=reviewed,
            metadata={"entity_id": "510300", "reviewed_at": "2025-12-31T01:00:00+00:00"} if reviewed else {},
        )
        EvidenceStore(self.root).save_observations([nav])
        with patch.dict(os.environ, {"ENGINE_LLM_ENABLED": "false"}):
            report = analyze_research(root=self.root, entity_id="510300", asset_class="etf", as_of=AS_OF)
        return report["audit"]["report_id"], nav.observation_id

    def test_pair_uses_the_saved_cutoff_and_preserves_rule_gate(self):
        baseline_id, source_id = self.baseline(reviewed=True)
        stub = StubTransport(source_id)
        with patch.dict(os.environ, SETTINGS, clear=True), patch.object(model_client, "build_opener", return_value=stub):
            dry = compare_shadow(self.root, baseline_id, fixture=True)
            live = compare_shadow(self.root, baseline_id, run_model=True, fixture=True)
        self.assertEqual(dry["model_status"], "not_requested")
        self.assertEqual(dry["model_input_sha256"], live["model_input_sha256"])
        self.assertEqual(dry["reference"], live["reference"])
        self.assertEqual(live["reference"]["decision_status"], "insufficient_evidence")
        self.assertEqual(live["status"], "ready_for_review")
        self.assertEqual(live["model_usage"]["calls"], 3)
        self.assertEqual(live["model_usage"]["cost"], "0.00054")
        self.assertEqual(live["source_ids_cited"], [source_id])
        self.assertEqual(live["as_of"], AS_OF.isoformat())
        self.assertEqual(live["action"], "no_trade")
        saved = ReportStore(self.root).get(live["audit"]["report_id"])
        self.assertEqual(saved["kind"], "research_shadow")
        self.assertEqual(saved["report"]["baseline_report_id"], baseline_id)

    def test_unreviewed_evidence_spends_no_models(self):
        baseline_id, source_id = self.baseline(reviewed=False)
        stub = StubTransport(source_id)
        with patch.dict(os.environ, SETTINGS, clear=True), patch.object(model_client, "build_opener", return_value=stub):
            result = compare_shadow(self.root, baseline_id, run_model=True, fixture=True)
        self.assertEqual(stub.calls, 0)
        self.assertEqual(result["status"], "not_evaluable")
        self.assertEqual(result["model_usage"]["calls"], 0)
        self.assertIn("no_eligible_evidence", {error["code"] for error in result["model_errors"]})


if __name__ == "__main__":
    unittest.main()
