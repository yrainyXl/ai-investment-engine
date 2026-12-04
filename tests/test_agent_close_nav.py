from datetime import datetime

import pytest

from investment_engine.agent_execution import _public_context
from investment_engine.agent_runtime import ROLE_ORDER, _build_evidence_packet, run_research_agents
from test_agent_runtime import AS_OF, ScriptedClient, _config, _context, _observation, _response


PRICE_ID = "market.close:" + "a" * 64
NAV_ID = "etf-510300-nav"


def pair_context():
    observation = _observation(subject="510300", metric="nav_per_share", value=3.9741,
                               reviewed_at="2026-10-10T10:00:00+08:00")
    pair = {
        "status": "calculated", "symbol": "510300", "session_date": "2026-09-30",
        "close": "3.959", "nav_per_share": "3.9741", "unit": "CNY/share",
        "source_ids": [NAV_ID], "price_source_id": PRICE_ID, "price_source": "fixture.etf",
        "price_dataset_fingerprint": "a" * 64, "price_observed_at": "2026-09-30T07:00:00Z",
        "price_retrieved_at": "2026-10-01T10:00:00+08:00",
        "nav_sources": [{"reviewer_email": "omit-this-field"}], "premium_to_nav": "omit-this-answer",
    }
    return _context("510300", "etf", observations=[observation], etf_close_nav=pair)


def test_paired_close_can_be_cited_with_nav_by_every_role():
    context = _public_context(pair_context())
    assert _public_context(context) == context  # shadow replay re-projects
    responses = [_response(role, [PRICE_ID, NAV_ID]) for role in ROLE_ORDER]
    client = ScriptedClient(responses)
    result = run_research_agents(context=context, hypothesis_results=[], client=client, config=_config())
    assert result["status"] == "completed"
    assert {fact["source_id"] for fact in result["verified_facts"]} == {PRICE_ID, NAV_ID}
    for request in client.requests:
        assert "paired NAV" in request.system_prompt
        assert f'["{PRICE_ID}", "{NAV_ID}"]' in request.user_prompt
        assert "omit-this" not in request.user_prompt
        assert '"retrieved_at"' not in request.user_prompt
        assert '"reviewed_at"' not in request.user_prompt
    assert all(set(role["citations"]) == {PRICE_ID, NAV_ID} for role in result["roles"].values())


@pytest.mark.parametrize("family,patch", [
    ("price", {"symbol": "159999"}),
    ("price", {"session_date": "2026-10-01"}),
    ("price", {"price_source_id": "invented"}),
    ("price", {"price_retrieved_at": "2027-01-01T00:00:00Z"}),
    ("nav", {"subject": "159999"}),
    ("nav", {"unit": "USD/share"}),
    ("nav", {"value": 3.9}),
    ("nav", {"assessment": "unassessed"}),
    ("nav", {"reviewed_at": "2027-01-01T00:00:00Z"}),
])
def test_unmatched_or_ineligible_nav_cannot_authorize_price_citation(family, patch):
    context = pair_context()
    target = context["etf_close_nav"] if family == "price" else context["industry_observations"][0]
    target.update(patch)
    packet = _build_evidence_packet(_public_context(context), datetime.fromisoformat(AS_OF), 40)
    assert PRICE_ID not in {fact["source_id"] for fact in packet["verified"]}


def test_evidence_limit_keeps_reviewed_nav_first():
    packet = _build_evidence_packet(_public_context(pair_context()), datetime.fromisoformat(AS_OF), 1)
    assert packet["truncated"]
    assert [fact["source_id"] for fact in packet["verified"]] == [NAV_ID]


def test_model_cannot_cite_the_paired_close_on_its_own():
    client = ScriptedClient([_response(role, [PRICE_ID]) for role in ROLE_ORDER])
    result = run_research_agents(context=_public_context(pair_context()), hypothesis_results=[],
                                 client=client, config=_config())
    assert all(role["error"]["code"] == "paired_nav_citation_missing" for role in result["roles"].values())
