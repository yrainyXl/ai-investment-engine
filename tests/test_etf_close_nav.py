from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from investment_engine.api import app
from investment_engine.evidence import EvidenceStore, Observation
from investment_engine.market_data import Bar, MarketDataStore


HEADERS = {"Authorization": "Bearer fixture-etf-close-nav"}
CUTOFF = "2025-04-03T09:00:00+00:00"
NAV_SESSION = "2025-04-02"
LATER_SESSION = "2025-04-03"
PRICE_SOURCE = "fixture.etf_daily"


@pytest.fixture
def research_api(monkeypatch, tmp_path):
    monkeypatch.setenv("ENGINE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ENGINE_API_TOKEN", "fixture-etf-close-nav")
    monkeypatch.setenv("ENGINE_LLM_ENABLED", "false")
    monkeypatch.setenv("ENGINE_OTW_RESEARCH_STRATEGIES", "{}")
    with TestClient(app) as client:
        yield client


def _bar(session, close, *, fetched_at=None):
    return Bar(
        symbol="510300", exchange="SSE", asset_type="etf", interval="1d",
        timestamp=session, open=close, high=close + 0.1, low=close - 0.1,
        close=close, volume=1000, amount=None, source=PRICE_SOURCE,
        fetched_at=fetched_at or f"{session}T08:00:00+00:00", adjustment="none",
    )


def _nav(*, value=3.9741, source="pcf", session=NAV_SESSION):
    # The published NAV belongs to the preceding trading session.
    return Observation.create(
        series_id=f"fixture.{source}.nav", subject="510300", factor="nav", metric="nav_per_share",
        value=value, unit="CNY/share", effective_at=f"{session}T07:00:00+00:00",
        published_at="2025-04-03T02:00:00+00:00", retrieved_at="2025-04-03T03:00:00+00:00",
        source_name=source, source_url=f"https://example.test/{source}/nav",
        series_definition="Fixture per-share NAV effective on the earlier trading session",
        assessment="supporting", reviewed_by_human=True, unit_verified=True,
        metadata={"entity_id": "510300", "reviewed_at": "2025-04-03T04:00:00+00:00"},
    )


def _run(client, *, as_of=CUTOFF):
    response = client.post(
        "/v1/research/analyze", headers=HEADERS,
        json={"entity_id": "510300", "asset_class": "etf", "as_of": as_of},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_closed_session_price_matches_nav_and_is_preserved_in_report(research_api, tmp_path):
    nav = _nav()
    EvidenceStore(tmp_path).save_observations([nav])
    MarketDataStore(tmp_path).save([_bar(NAV_SESSION, 3.959), _bar(LATER_SESSION, 4.162)])

    report = _run(research_api)
    assert report["market_data"]["latest_close"] == 4.162
    assert report["valuation"]["status"] == "not_evaluable"
    result = report["etf_close_nav"]
    assert result["status"] == "calculated"
    assert result["session_date"] == NAV_SESSION
    assert Decimal(str(result["close"])) == Decimal("3.959")
    assert Decimal(str(result["nav_per_share"])) == Decimal("3.9741")
    assert result["classification"] == "discount"
    assert Decimal(result["premium_to_nav"]) == Decimal("3.959") / Decimal("3.9741") - 1
    assert nav.observation_id in result["source_ids"]
    assert result["price_source"] == PRICE_SOURCE
    assert report["action"] == "no_trade"
    assert report["orders_enabled"] is False
    assert report["eligible_for_trading"] is False

    saved = research_api.get(f"/v1/reports/{report['audit']['report_id']}", headers=HEADERS)
    assert saved.status_code == 200
    assert saved.json()["report"]["etf_close_nav"] == result


def test_close_and_nav_from_different_sessions_do_not_pair(research_api, tmp_path):
    EvidenceStore(tmp_path).save_observations([_nav()])
    MarketDataStore(tmp_path).save([_bar(LATER_SESSION, 4.162)])

    result = _run(research_api)["etf_close_nav"]
    assert result["status"] == "not_evaluable"
    assert result["premium_to_nav"] is None
    assert result["reasons"] == ["no_same_session_close_nav_pair"]


def test_conflicting_reviewed_navs_fail_closed(research_api, tmp_path):
    older_session = "2025-04-01"
    EvidenceStore(tmp_path).save_observations([
        _nav(), _nav(value=4.01, source="alternate"), _nav(value=3.99, session=older_session),
    ])
    MarketDataStore(tmp_path).save([
        _bar(older_session, 4.0), _bar(NAV_SESSION, 3.959), _bar(LATER_SESSION, 4.162),
    ])

    result = _run(research_api)["etf_close_nav"]
    assert result["status"] == "not_evaluable"
    assert result["session_date"] == NAV_SESSION
    assert result["premium_to_nav"] is None
    assert result["reasons"] == ["conflicting_nav_values"]


@pytest.mark.parametrize(
    ("as_of", "fetched_at", "expected_reason"),
    [
        ("2025-04-03T01:59:59+00:00", None, "no_same_session_close_nav_pair"),
        ("2025-04-03T02:59:59+00:00", None, "no_same_session_close_nav_pair"),
        ("2025-04-03T03:59:59+00:00", None, "reviewed_nav_on_close_session_required"),
        (CUTOFF, "2025-04-03T09:00:01+00:00", "no_same_session_close_nav_pair"),
    ],
)
def test_pair_respects_evidence_cutoff(research_api, tmp_path, as_of, fetched_at, expected_reason):
    EvidenceStore(tmp_path).save_observations([_nav()])
    MarketDataStore(tmp_path).save([_bar(NAV_SESSION, 3.959, fetched_at=fetched_at)])

    result = _run(research_api, as_of=as_of)["etf_close_nav"]
    assert result["status"] == "not_evaluable"
    assert result["premium_to_nav"] is None
    assert result["reasons"] == [expected_reason]
