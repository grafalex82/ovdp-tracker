"""Verify the anonymous public transport without contacting a live bank."""

from email.message import Message
from http.client import HTTPException
from io import BytesIO
import json
from pathlib import Path
import ssl
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs
from urllib.request import HTTPSHandler, build_opener
from urllib.response import addinfourl

import pytest
import certifi

from ovdp_tracker.privatbank import INIT_URL, MAX_RESPONSE_BYTES, PrivatBankClient, PrivatBankError

INIT_DATA = {"session_type": "public", "base_url": "api/p24/pub/", "xref": "test-public-reference"}


def response_json(data, **fields):
    return json.dumps({"status": "success", "data": data, **fields}).encode("utf-8")


@pytest.fixture
def public_transport(monkeypatch):
    # Keep the real opener and cookie processor while replacing every HTTPS connection.
    state = {"responses": [], "requests": [], "jars": [], "contexts": [], "read_sizes": []}

    class ResponseBody(BytesIO):
        def read(self, size=-1):
            """Record the requested byte limit and return that portion of the mock response."""
            state["read_sizes"].append(size)
            return super().read(size)

    class Transport(HTTPSHandler):
        def https_open(self, request):
            """Return the next mock response and record the outgoing URL, form and cookies."""
            # Capture the request after the real cookie processor has attached applicable cookies.
            state["requests"].append(request)
            queued = state["responses"].pop(0)
            if isinstance(queued, Exception):
                raise queued
            payload, code, headers = queued if isinstance(queued, tuple) else (queued, 200, {})

            # Supply standard response headers so real cookie and redirect handlers are exercised.
            message = Message()
            for name, value in headers.items():
                message[name] = value
            response = addinfourl(ResponseBody(payload), message, request.full_url, code)
            response.msg = "Mock HTTP response"
            return response

    def make_opener(*handlers):
        state["jars"].append(handlers[0].cookiejar)
        state["contexts"].append(handlers[2]._context)
        return build_opener(Transport(), *handlers)

    # Fail on an unexpected request instead of falling back to a real network connection.
    monkeypatch.setattr("ovdp_tracker.privatbank.build_opener", make_opener)
    return state


def test_public_sequence_uses_returned_base_cookie_and_no_login(public_transport):
    # Create a cookie in init and return decimal JSON literals from the public bargaining action.
    public_transport["responses"] = [
        (response_json(INIT_DATA), 200, {"Set-Cookie": "public-cookie=test-only; Path=/; Secure; HttpOnly"}),
        b'{"status":"success","data":[{"isin":"UA4000238976","currency":"UAH",'
        b'"quotationDate":"16.11.2026","maturity":"24.03.2027",'
        b'"yieldType":"SIM","sellPrice":1031.38,"sellYield":13.1234567890123456789}]}',
    ]
    result = PrivatBankClient(timeout=3).fetch_offers()

    # Preserve decimal literals and send only the two anonymous requests with the local cookie.
    assert result[0]["purchase_price"] == "1031.38"
    assert result[0]["bank_yield"] == "13.1234567890123456789"
    first, second = public_transport["requests"]
    assert first.full_url == INIT_URL and first.get_method() == "POST" and first.data == b""
    assert first.get_header("Cookie") is None and first.get_header("Authorization") is None
    assert second.full_url == "https://next.privat24.ua/api/p24/pub/bonds"
    assert second.get_method() == "POST" and second.get_header("Authorization") is None
    assert first.timeout == second.timeout == 3
    assert parse_qs(second.data.decode()) == {"action": ["bargaining"], "xref": [INIT_DATA["xref"]]}
    assert second.get_header("Cookie") == "public-cookie=test-only"
    assert public_transport["read_sizes"] == [MAX_RESPONSE_BYTES + 1, MAX_RESPONSE_BYTES + 1]


def test_each_refresh_has_an_independent_cookie_jar(public_transport):
    public_transport["responses"] = [
        (response_json(INIT_DATA), 200, {"Set-Cookie": "public-cookie=test-only; Path=/; Secure"}),
        response_json([]), response_json(INIT_DATA), response_json([]),
    ]
    client = PrivatBankClient()
    assert client.fetch_offers() == client.fetch_offers() == []
    assert public_transport["jars"][0] is not public_transport["jars"][1]
    assert public_transport["requests"][2].get_header("Cookie") is None
    assert public_transport["requests"][3].get_header("Cookie") is None


def test_public_transport_verifies_certificates_with_bundled_roots(public_transport):
    # Capture the TLS context used by the complete public request sequence.
    public_transport["responses"] = [response_json(INIT_DATA), response_json([])]
    assert PrivatBankClient().fetch_offers() == []
    context = public_transport["contexts"][0]

    # Keep hostname and certificate verification enabled and include the maintained CA bundle.
    bundled = ssl.create_default_context(cafile=certifi.where())
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert set(bundled.get_ca_certs(binary_form=True)) <= set(context.get_ca_certs(binary_form=True))


@pytest.mark.parametrize("base", ["/api/p24/pub/", "https://next.privat24.ua/api/p24/pub/"])
def test_same_origin_absolute_and_root_relative_bases_are_supported(public_transport, base):
    public_transport["responses"] = [response_json({**INIT_DATA, "base_url": base}), response_json([])]
    assert PrivatBankClient().fetch_offers() == []
    assert public_transport["requests"][1].full_url == "https://next.privat24.ua/api/p24/pub/bonds"


@pytest.mark.parametrize("base", [
    None, "", 12, "http://next.privat24.ua/api/p24/pub/", "https://other.example/api/",
    "//other.example/api/", "https://next.privat24.ua.other.example/api/",
    "https://user:secret@next.privat24.ua/api/", "https://next.privat24.ua:444/api/",
    "https://next.privat24.ua:bad/api/", "api/p24/pub/?token=secret", "api/p24/pub/#secret",
    "api/p24/pub", " api/p24/pub/", "api\\p24\\pub/", "https://[invalid/",
    "api/p24/\x00/", "api/p24/\x01/", "api/p24/\x7f/", "api/p24/\ud800/", "api/p24/путь/",
])
def test_unsafe_base_stops_before_bargaining(public_transport, base):
    public_transport["responses"] = [response_json({**INIT_DATA, "base_url": base})]
    with pytest.raises(PrivatBankError, match="API address"):
        PrivatBankClient().fetch_offers()
    assert len(public_transport["requests"]) == 1


@pytest.mark.parametrize("data", [
    None, [], {}, {**INIT_DATA, "session_type": "private"}, {**INIT_DATA, "xref": ""},
    {**INIT_DATA, "xref": 123}, {**INIT_DATA, "xref": "\ud800"},
])
def test_nonpublic_or_incomplete_session_stops_before_bargaining(public_transport, data):
    public_transport["responses"] = [response_json(data)]
    with pytest.raises(PrivatBankError, match="public session"):
        PrivatBankClient().fetch_offers()
    assert len(public_transport["requests"]) == 1


@pytest.mark.parametrize("stage", ["init", "bargaining"])
@pytest.mark.parametrize("failure", [
    HTTPError(INIT_URL, 503, "Unavailable", {}, None), URLError("Offline"), TimeoutError("Timed out"),
    HTTPException("Truncated response"), b"bad JSON", b"\xff", b"[]", b"{}",
    b'{"status":"error","data":"secret-session-value"}', b'{"status":"success","data":NaN}',
    b'{"status":"success","data":[1e999999999999999999999999999]}',
    (b"", 201, {}), (b"", 500, {}),
])
def test_http_json_and_status_failures_are_sanitized(public_transport, stage, failure):
    public_transport["responses"] = ([response_json(INIT_DATA)] if stage == "bargaining" else []) + [failure]
    with pytest.raises(PrivatBankError) as caught:
        PrivatBankClient().fetch_offers()
    assert "secret-session-value" not in str(caught.value)
    assert INIT_DATA["xref"] not in str(caught.value)


@pytest.mark.parametrize("data", [None, {}, "quotes", [1], [None]])
def test_invalid_bargaining_data_is_not_an_empty_success(public_transport, data):
    public_transport["responses"] = [response_json(INIT_DATA), response_json(data)]
    with pytest.raises(PrivatBankError, match="quote data"):
        PrivatBankClient().fetch_offers()


@pytest.mark.parametrize("stage", ["init", "bargaining"])
def test_oversized_responses_are_rejected(public_transport, stage):
    oversized = b" " * (MAX_RESPONSE_BYTES + 1)
    public_transport["responses"] = ([response_json(INIT_DATA)] if stage == "bargaining" else []) + [oversized]
    with pytest.raises(PrivatBankError, match="too large"):
        PrivatBankClient().fetch_offers()


def test_response_at_the_size_limit_is_allowed(public_transport):
    envelope = response_json([])
    payload = envelope + b" " * (MAX_RESPONSE_BYTES - len(envelope))
    public_transport["responses"] = [response_json(INIT_DATA), payload]
    assert PrivatBankClient().fetch_offers() == []


def test_sanitized_public_example_passes_the_complete_client_pipeline(public_transport):
    payload = (Path(__file__).parent / "fixtures" / "privatbank_bargaining.json").read_bytes()
    public_transport["responses"] = [response_json(INIT_DATA), payload]
    offers = PrivatBankClient().fetch_offers()
    assert len(offers) == 4 and {offer["currency"] for offer in offers} == {"UAH", "USD", "EUR"}
    assert all(offer["calendar_error"] is None for offer in offers)
    assert offers[0]["purchase_price"] == "1031.38" and offers[0]["bank_yield"] == "13.0"


@pytest.mark.parametrize("stage", ["init", "bargaining"])
@pytest.mark.parametrize("location", ["https://other.example/", "https://next.privat24.ua/other/"])
def test_redirects_are_not_followed(public_transport, stage, location):
    public_transport["responses"] = ([response_json(INIT_DATA)] if stage == "bargaining" else []) + [
        (b"", 302, {"Location": location}),
    ]
    with pytest.raises(PrivatBankError):
        PrivatBankClient().fetch_offers()
    assert len(public_transport["requests"]) == (2 if stage == "bargaining" else 1)


@pytest.mark.parametrize("timeout", [0, -1, 11, True, float("inf"), float("nan")])
def test_timeout_is_bounded(timeout):
    with pytest.raises(ValueError, match="timeout"):
        PrivatBankClient(timeout=timeout)
