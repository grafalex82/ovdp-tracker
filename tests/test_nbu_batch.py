"""Verify one-request NBU batches and independent per-ISIN results without live network access."""

from copy import deepcopy
from decimal import Decimal
from io import BytesIO
import json
from urllib.error import URLError

import pytest

from ovdp_tracker.nbu import DIRECTORY_URL, NbuClient, NbuError, NbuNotFound


@pytest.fixture
def records():
    return [
        {
            "cpcode": isin, "cptype": "DCP", "val_code": currency, "nominal": 1000,
            "razm_date": "2025-01-01", "pgs_date": "2027-01-01", "auk_proc": "16.1234567890123456789",
            "pay_period": 182, "cpdescr": "Domestic bond",
            "payments": [{"pay_type": "2", "pay_date": "2027-01-01", "pay_val": 1000}],
        }
        for isin, currency in (("UA4000000001", "UAH"), ("UA4000000002", "USD"), ("UA4000000003", "EUR"))
    ]


@pytest.fixture
def directory_transport(monkeypatch, records):
    # Substitute the actual HTTP boundary and retain a mutable directory for retry and freshness checks.
    state = {"records": records, "requests": [], "failure": None}

    def open_response(url, timeout):
        """Record one directory request and serve the current fake source data or a transport failure."""
        state["requests"].append((url, timeout))
        if state["failure"] is not None:
            raise state["failure"]
        return BytesIO(json.dumps(state["records"], default=str).encode("utf-8"))

    # No batch test can contact the NBU server through the production transport.
    monkeypatch.setattr("ovdp_tracker.nbu.urlopen", open_response)
    return state


def test_batch_fetches_once_normalizes_deduplicates_and_matches_exact_dcp(directory_transport, records):
    # Mix foreign, partial and differently cased source identifiers with the exact domestic records.
    records.extend([
        {**records[0], "cptype": "OZDP"}, {**records[0], "cpcode": "UA400000000"},
        {**records[0], "cpcode": "ua4000000001"}, {"unrelated": "malformed source record"},
    ])
    original = deepcopy(records)

    # Return all three currencies after one request, with normalized duplicate input treated only once.
    results = NbuClient(timeout=3).lookup_many([" ua4000000001 ", "UA4000000002", "UA4000000003", "UA4000000001"])
    assert list(results) == ["UA4000000001", "UA4000000002", "UA4000000003"]
    assert directory_transport["requests"] == [(DIRECTORY_URL, 3)]
    assert records == original
    for isin, currency in (("UA4000000001", "UAH"), ("UA4000000002", "USD"), ("UA4000000003", "EUR")):
        assert results[isin]["error"] is None
        assert results[isin]["data"]["issue"]["isin"] == isin
        assert results[isin]["data"]["issue"]["currency"] == currency
        assert results[isin]["data"]["issue"]["nominal_rate"] == "16.1234567890123456789"


@pytest.mark.parametrize("problem", ["missing", "ambiguous", "malformed"])
def test_one_unavailable_record_does_not_hide_healthy_results(directory_transport, records, problem):
    # Make only the second requested record unavailable or ambiguous.
    if problem == "missing":
        records[1]["cptype"] = "OZDP"
    elif problem == "ambiguous":
        records.append(deepcopy(records[1]))
    else:
        del records[1]["payments"]

    # Preserve independently parsed neighbors and a useful reason for just the failed identifier.
    results = NbuClient().lookup_many(row["cpcode"] for row in records[:3])
    assert directory_transport["requests"] == [(DIRECTORY_URL, 10)]
    assert results["UA4000000001"]["error"] is results["UA4000000003"]["error"] is None
    assert results["UA4000000002"]["data"] is None
    assert results["UA4000000002"]["error"]


def test_absent_and_ambiguous_results_keep_existing_single_lookup_exceptions(directory_transport, records):
    # Keep one ambiguous ISIN and one absent ISIN beside a healthy record.
    records.append(deepcopy(records[1]))
    client = NbuClient()
    results = client.lookup_many(["UA4000000001", "UA4000000002", "UA4000000004"])

    # Reuse the exact single-lookup errors and make a fresh download for every individual lookup.
    with pytest.raises(NbuError, match="multiple records") as ambiguous:
        client.lookup("UA4000000002")
    with pytest.raises(NbuNotFound) as absent:
        client.lookup("UA4000000004")
    assert results["UA4000000002"]["error"] == str(ambiguous.value)
    assert results["UA4000000004"]["error"] == str(absent.value)
    assert len(directory_transport["requests"]) == 3


def test_batch_keeps_unsupported_source_values_for_independent_domain_validation(
    directory_transport, records, monkeypatch,
):
    # Preserve future or unsupported source fields without coupling the batch parser to purchases.
    records[0].update({"val_code": "JPY", "auk_proc": "-1", "pgs_date": "invalid source date"})
    records[0]["payments"] = [{"pay_type": "9", "pay_date": "2027-01-01", "pay_val": Decimal("1.234")}]

    def reject_purchase_validation(*args, **kwargs):
        raise AssertionError("A source lookup must not validate purchases or supported calendars.")

    monkeypatch.setattr("ovdp_tracker.purchases.validate_imported_issue", reject_purchase_validation)

    # Match the existing source parser behavior and keep healthy records available alongside it.
    client = NbuClient()
    results = client.lookup_many(["UA4000000001", "UA4000000002"])
    assert results["UA4000000001"]["error"] is None
    assert results["UA4000000001"]["data"] == client.lookup("UA4000000001")
    assert results["UA4000000001"]["data"]["payments"][0]["amount"] == "1.234"
    assert results["UA4000000002"]["data"]["issue"]["currency"] == "USD"


def test_each_batch_fetches_fresh_data_and_returns_independent_values(directory_transport, records):
    # Modify an earlier result and then change the source before fetching a second batch.
    client = NbuClient()
    first = client.lookup_many({"UA4000000001", "UA4000000002"})
    first["UA4000000001"]["data"]["issue"]["nominal_rate"] = "999"
    records[0]["auk_proc"] = "17.25"

    # Neither the earlier result nor another identifier is reused as a cache for the new download.
    second = client.lookup_many(["UA4000000001"])
    assert len(directory_transport["requests"]) == 2
    assert second["UA4000000001"]["data"]["issue"]["nominal_rate"] == "17.25"
    assert first["UA4000000001"]["data"]["issue"]["nominal_rate"] == "999"
    assert first["UA4000000002"]["data"]["issue"]["nominal_rate"] == "16.1234567890123456789"


def test_empty_batch_does_not_download(directory_transport):
    assert NbuClient().lookup_many([]) == {}
    assert NbuClient().lookup_many(iter(())) == {}
    assert directory_transport["requests"] == []


@pytest.mark.parametrize("invalid", ["UA4000", "", None, 12])
def test_invalid_identifier_rejects_batch_before_any_download(directory_transport, invalid):
    with pytest.raises(NbuError, match="complete 12-character ISIN"):
        NbuClient().lookup_many(["UA4000000001", invalid])
    assert directory_transport["requests"] == []


@pytest.mark.parametrize("failure", [URLError("Offline"), TimeoutError("Timed out")])
def test_download_failure_rejects_whole_batch_and_next_call_can_retry(directory_transport, failure):
    # Fail the shared directory request rather than returning misleading per-record absence.
    client = NbuClient()
    directory_transport["failure"] = failure
    with pytest.raises(NbuError, match="Could not load the NBU directory"):
        client.lookup_many(["UA4000000001", "UA4000000002"])
    assert len(directory_transport["requests"]) == 1

    # Retry with one fresh shared download and no stale or partial cached results.
    directory_transport["failure"] = None
    results = client.lookup_many(["UA4000000001", "UA4000000002"])
    assert all(result["error"] is None for result in results.values())
    assert len(directory_transport["requests"]) == 2


@pytest.mark.parametrize("payload", [b"bad JSON", b"{}", b"[1]", b"\xff"])
def test_invalid_directory_fails_the_whole_batch(monkeypatch, payload):
    monkeypatch.setattr("ovdp_tracker.nbu.urlopen", lambda *args, **kwargs: BytesIO(payload))
    with pytest.raises(NbuError, match="Could not load the NBU directory"):
        NbuClient().lookup_many(["UA4000000001", "UA4000000002"])
