"""Pair a historical ETF close with its independently reviewed same-session NAV."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time
from decimal import Decimal, DecimalException, localcontext
import re
from typing import Any
from .market_data import Bar
from .research_context import _is_linked_to_entity
from .research_inputs import SHANGHAI, _day, _decimal, _source_valid, _timestamp
from .strategy_experiments import dataset_fingerprint

_EXCHANGE_SUFFIX = {"SSE": "SH", "SZSE": "SZ", "BSE": "BJ"}
_NAV_METRICS = {"nav_per_share", "etf_nav"}
_NAV_UNITS = {"CNY/share", "CNY/unit"}


def _fund_matches(observation: Mapping[str, Any], bar: Bar) -> bool:
    symbol = bar.symbol
    subject = str(observation.get("subject") or "").strip().upper()
    if re.fullmatch(r"[0-9]{6}(?:\.[A-Z]{2})?", subject):
        suffix = _EXCHANGE_SUFFIX.get(bar.exchange)
        return subject == symbol or (suffix is not None and subject == f"{symbol}.{suffix}")
    return (
        _is_linked_to_entity(observation, symbol)
        # Context assembly already bound the observation to this asset before
        # the report stripped its private linkage metadata.
        or ("metadata" not in observation and observation.get("entity_link") == "explicit")
    )


def _nav_source(observation: Mapping[str, Any]) -> dict[str, str] | None:
    source_url = observation.get("source_url")
    observation_id = observation.get("observation_id")
    source_name = observation.get("source_name")
    if not all(isinstance(value, str) and value.strip() for value in (source_url, observation_id, source_name)):
        return None
    if not _source_valid(observation, "observation_id"):
        return None
    return {"observation_id": observation_id, "source_name": source_name, "source_url": source_url}


def pair_historical_etf_close_nav(
    *, symbol: str, bars: Sequence[Bar], observations: Sequence[Mapping[str, Any]],
    as_of: datetime,
) -> dict[str, Any]:
    """Return the latest observable same-session pair from the fund's research inputs.

    Research uses Shanghai session dates and the time when each record was
    available. A pending or conflicting NAV on the selected date blocks that
    date, even when an earlier pair would have qualified.
    """
    if as_of.utcoffset() is None:
        raise ValueError("as_of must include a timezone")

    result: dict[str, Any] = {
        "status": "not_evaluable", "session_date": None,
        "premium_to_nav": None, "reasons": ["no_same_session_close_nav_pair"],
    }
    prices: dict[date, list[Bar]] = {}
    for bar in bars:
        if bar.symbol != symbol or bar.asset_type != "etf" or bar.interval != "1d":
            continue
        day = _day(bar.timestamp)
        if day is None:
            continue
        fetched = _timestamp(bar.fetched_at)
        if fetched is not None and datetime.combine(day, time(15, 5), SHANGHAI) <= fetched <= as_of:
            prices.setdefault(day, []).append(bar)

    navs: dict[date, list[Mapping[str, Any]]] = {}
    for observation in observations:
        if observation.get("metric") not in _NAV_METRICS or observation.get("evidence_type") != "confirmed_fact":
            continue
        effective = _timestamp(observation.get("effective_at"))
        published = _timestamp(observation.get("published_at"))
        retrieved = _timestamp(observation.get("retrieved_at"))
        if effective is None or published is None or retrieved is None:
            continue
        if not max(effective, published) <= retrieved <= as_of:
            continue
        day = effective.astimezone(SHANGHAI).date()
        matching_prices = prices.get(day)
        if matching_prices and any(_fund_matches(observation, bar) for bar in matching_prices):
            navs.setdefault(day, []).append(observation)

    if not navs:
        return result

    day = max(navs)
    result["session_date"] = day.isoformat()
    if len(prices[day]) != 1:
        return {**result, "reasons": ["conflicting_close_values"]}
    bar = prices[day][0]
    close = _decimal(bar.close)
    if (
        close is None or close <= 0 or bar.adjustment != "none" or bar.currency != "CNY"
        or bar.exchange not in _EXCHANGE_SUFFIX or not isinstance(bar.source, str) or not bar.source.strip()
    ):
        return {**result, "reasons": ["invalid_unadjusted_close"]}

    nav_values: set[Decimal] = set()
    nav_sources: dict[str, dict[str, str]] = {}
    for observation in navs[day]:
        if observation.get("unit") not in _NAV_UNITS:
            return {**result, "reasons": ["invalid_nav_unit"]}
        metadata = observation.get("metadata")
        reviewed_at = observation.get("reviewed_at")
        if reviewed_at is None and isinstance(metadata, Mapping):
            reviewed_at = metadata.get("reviewed_at")
        reviewed = _timestamp(reviewed_at)
        retrieved = _timestamp(observation["retrieved_at"])
        if (
            observation.get("reviewed_by_human") is not True or observation.get("unit_verified") is not True
            or reviewed is None or not retrieved <= reviewed <= as_of
        ):
            return {**result, "reasons": ["reviewed_nav_on_close_session_required"]}
        source = _nav_source(observation)
        if source is None:
            return {**result, "reasons": ["invalid_nav_source"]}
        source.update({
            "effective_at": observation["effective_at"], "published_at": observation["published_at"],
            "retrieved_at": observation["retrieved_at"], "reviewed_at": reviewed.isoformat(),
        })
        source_id = source["observation_id"]
        if source_id in nav_sources and nav_sources[source_id] != source:
            return {**result, "reasons": ["conflicting_nav_sources"]}
        nav = _decimal(observation.get("value"))
        if nav is None or nav <= 0:
            return {**result, "reasons": ["positive_nav_required"]}
        nav_values.add(nav)
        nav_sources[source_id] = source

    if len(nav_values) != 1:
        return {**result, "reasons": ["conflicting_nav_values"]}
    nav = next(iter(nav_values))
    try:
        with localcontext() as context:
            context.prec = 28
            premium = close / nav - 1
    except DecimalException:
        return {**result, "reasons": ["nav_arithmetic_out_of_range"]}
    fingerprint = dataset_fingerprint([bar])
    source_ids = sorted(nav_sources)
    return {
        "status": "calculated", "symbol": symbol, "session_date": day.isoformat(),
        "close": str(close), "nav_per_share": str(nav), "unit": "CNY/share",
        "premium_to_nav": str(premium),
        "classification": "discount" if close < nav else "premium" if close > nav else "par",
        "source_ids": source_ids, "nav_sources": [nav_sources[source_id] for source_id in source_ids],
        "price_source_id": f"market.close:{fingerprint}", "price_source": bar.source,
        "price_observed_at": datetime.combine(day, time(15), SHANGHAI).isoformat(),
        "price_retrieved_at": bar.fetched_at, "price_dataset_fingerprint": fingerprint,
        "interpretation": "historical_same_session_close_nav", "reasons": [],
    }
