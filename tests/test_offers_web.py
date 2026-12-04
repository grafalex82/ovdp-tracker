"""Verify explicit all-currency HTTP refreshes and offline rendering of saved bank quotations."""

from copy import deepcopy
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import re
from unittest.mock import Mock

import pytest

from ovdp_tracker import create_app
from ovdp_tracker.db import Database, DatabaseError
from ovdp_tracker.nbu import NbuClient, NbuError
from ovdp_tracker.privatbank import PrivatBankClient, PrivatBankError, parse_offers


@pytest.fixture
def offer_sources(app, monkeypatch):
    # Replace both clients before any HTTP request so automatic network access would fail the assertions.
    records = json.loads(
        (Path(__file__).parent / "fixtures" / "privatbank_bargaining.json").read_text(encoding="utf-8"),
        parse_float=Decimal,
    )["data"]
    bank, nbu = Mock(spec=PrivatBankClient), Mock(spec=NbuClient)
    bank.fetch_offers.return_value = parse_offers(records)
    nbu.lookup_many.return_value = {
        offer["isin"]: {"data": {"issue": {**offer, "nominal_rate": "15.68"}}, "error": None}
        for offer in bank.fetch_offers.return_value
    }
    app.extensions.update(privatbank=bank, nbu=nbu)

    # Keep today's income deterministic while retaining each saved quotation date for XIRR.
    class CurrentDate(date):
        @classmethod
        def today(cls):
            """Return the fixed local date for income calculations."""
            return cls(2026, 11, 14)

    monkeypatch.setattr("ovdp_tracker.offers.date", CurrentDate)
    return bank, nbu


@pytest.fixture
def offer_snapshot(database, offer_sources):
    # Persist the complete fixture through the public storage API without fetching either source.
    offers = deepcopy(offer_sources[0].fetch_offers.return_value)
    for offer in offers:
        offer.update(nominal_rate="15.68", nominal_rate_error=None)
    snapshot = {
        "provider_key": "privatbank", "bank_name": "ПриватБанк", "fetched_at": "2026-11-13T12:00:00Z",
        "offers": offers, "nbu_warning": None,
    }
    database.replace_bank_offer_snapshot(snapshot)
    return snapshot


@pytest.mark.parametrize("currency", ["UAH", "USD", "EUR", "UNKNOWN", ""])
def test_get_only_reads_saved_snapshot(app, database, offer_sources, offer_snapshot, currency):
    # Open any selection without automatically fetching bank or NBU data.
    response = app.test_client().get("/offers", query_string={"currency": currency})
    selected = currency if currency in ("UAH", "USD", "EUR") else "UAH"
    html = response.get_data(as_text=True)

    # Preserve every snapshot field and render only the chosen currency with an actionable refresh form.
    assert response.status_code == 200
    assert f'<option value="{selected}" selected>' in html
    assert f'name="currency" value="{selected}"' in html
    assert 'method="post" action="/offers/refresh"' in html
    assert "Доходность банка" not in html and "SIM" not in html and "YTM" not in html
    assert "Дни до погашения" not in html
    for offer in offer_snapshot["offers"]:
        assert (offer["isin"] in html) == (offer["currency"] == selected)
    assert database.get_bank_offer_snapshot("privatbank") == offer_snapshot
    offer_sources[0].fetch_offers.assert_not_called()
    offer_sources[1].lookup_many.assert_not_called()


@pytest.mark.parametrize("currency, selected", [("USD", "USD"), ("EUR", "EUR"), ("unknown", "UAH")])
def test_post_refreshes_all_currencies_then_get_reads_committed_snapshot(
    app, database, offer_sources, currency, selected,
):
    # Update through POST, preserving the selected currency through the redirect and subsequent reloads.
    client = app.test_client()
    response = client.post("/offers/refresh", data={"currency": currency})
    assert response.status_code == 302 and f"currency={selected}" in response.location
    assert "refreshed=1" in response.location
    for _ in range(2):
        html = client.get(response.location).get_data(as_text=True)
        assert "Предложения актуализированы." in html
        assert f'<option value="{selected}" selected>' in html

    # Save all currencies with one call to each source, without creating portfolio data.
    saved = database.get_bank_offer_snapshot("privatbank")
    assert {offer["currency"] for offer in saved["offers"]} == {"UAH", "USD", "EUR"}
    offer_sources[0].fetch_offers.assert_called_once_with()
    offer_sources[1].lookup_many.assert_called_once()
    assert database.list_lots() == database.list_issues() == database.list_banks() == []


@pytest.mark.parametrize("failure", ["bank", "storage"])
@pytest.mark.parametrize("saved", [False, True])
def test_failed_refresh_preserves_snapshot_and_selected_currency(
    app, database, offer_sources, offer_snapshot, monkeypatch, failure, saved,
):
    # Keep either an existing full snapshot or a first-use empty state before the failed update.
    if not saved:
        database_path = Path(app.config["DATABASE"]).with_name("first-refresh.sqlite3")
        app = create_app({"TESTING": True, "DATABASE": database_path})
        app.extensions.update(privatbank=offer_sources[0], nbu=offer_sources[1])
    if failure == "bank":
        message = "Could not load public Privat24 offers. Retry later."
        offer_sources[0].fetch_offers.side_effect = PrivatBankError(message)
    else:
        monkeypatch.setattr(Database, "replace_bank_offer_snapshot", Mock(side_effect=DatabaseError("Write failed.")))

    # Report the error in the same currency without claiming that the failed update was empty or successful.
    response = app.test_client().post("/offers/refresh", data={"currency": "EUR"})
    html = response.get_data(as_text=True)
    assert response.status_code == 503 and 'role="alert"' in html
    assert '<option value="EUR" selected>' in html
    assert "Предложения актуализированы." not in html
    assert "Нет доступных предложений" not in html
    with Database(app.config["DATABASE"]) as reopened:
        assert reopened.get_bank_offer_snapshot("privatbank") == (offer_snapshot if saved else None)
    if saved:
        assert "1006,30 EUR" in html and offer_snapshot["fetched_at"] in html
    else:
        assert "Котировки ещё не загружены" in html


def test_restart_reads_the_same_snapshot_without_network(app_config, offer_snapshot):
    # Recreate the application with clients that would fail if a GET tried to fetch anything.
    restarted = create_app(app_config)
    bank, nbu = Mock(spec=PrivatBankClient), Mock(spec=NbuClient)
    bank.fetch_offers.side_effect = AssertionError("Unexpected bank request.")
    nbu.lookup_many.side_effect = AssertionError("Unexpected NBU request.")
    restarted.extensions.update(privatbank=bank, nbu=nbu)

    # Render all saved currencies with the original source dates after restart.
    for currency in ("UAH", "USD", "EUR"):
        response = restarted.test_client().get(f"/offers?currency={currency}")
        assert response.status_code == 200
        assert offer_snapshot["fetched_at"] in response.get_data(as_text=True)


def test_unreadable_snapshot_returns_storage_error(app, offer_sources, monkeypatch):
    # Handle a failed read through storage exceptions without calling either source as a fallback.
    monkeypatch.setattr(Database, "get_bank_offer_snapshot", Mock(side_effect=DatabaseError("Read failed.")))
    response = app.test_client().get("/offers?currency=USD")
    assert response.status_code == 503
    assert "Не удалось прочитать сохранённые предложения" in response.get_data(as_text=True)
    offer_sources[0].fetch_offers.assert_not_called()
    offer_sources[1].lookup_many.assert_not_called()


def test_default_table_shows_banks_income_and_independent_rates(app, database, offer_snapshot):
    # Supply a separate nominal rate for the second example without changing its bank calendar or yield.
    offer_snapshot["offers"][1]["nominal_rate"] = "17.10"
    database.replace_bank_offer_snapshot(offer_snapshot)
    html = app.test_client().get("/offers").get_data(as_text=True)
    table = html.split('<table class="offers-table">', 1)[1].split("</table>", 1)[0]
    rows = re.findall(r"<tr>(.*?)</tr>", table, re.DOTALL)

    # Retain exact purchase prices, maturity dates and the independently calculated rates.
    assert table.count('<th scope="col">') == 9
    assert len(rows) == 3 and all(row.count("<td") == 9 for row in rows[1:])
    assert '<th scope="col">Банк</th>' in table
    assert '<th scope="col">Общий доход</th>' in table
    assert "UA4000238976" in rows[1] and "UA4000237424" in rows[2]
    assert "1031,38 UAH" in rows[1] and "1023,66" not in html
    assert "15,68%" in rows[1] and "13,56%" in rows[1] and "13,00%" not in html
    assert "2027-03-24" in rows[1] and "78,40 UAH" in rows[1]
    assert "17,10%" in rows[2] and "15,15%" in rows[2]
    assert "2027-06-23" in rows[2] and "85,50 UAH" in rows[2] and "2026-12-23" in rows[2]
    assert "47,02 UAH" in rows[1] and "89,31 UAH" in rows[2]
    assert "с сегодняшней даты включительно" in html
    assert "ПриватБанк" in html and "2026-11-16" in html and offer_snapshot["fetched_at"] in html
    assert "% годовых" in html and "без отдельных комиссий" in html
    assert "НКД повторно не добавляется" in html and "Расчёт не создаёт покупку" in html
    assert 'class="table-scroll" role="region"' in html and 'tabindex="0"' in html
    assert '<option value="UAH" selected>' in html


@pytest.mark.parametrize("currency, price, coupon, income", [
    ("USD", "1008,05", "15,65", "38,90"), ("EUR", "1006,30", "16,20", "9,90"),
])
def test_foreign_currency_values_have_the_selected_currency(app, offer_snapshot, currency, price, coupon, income):
    html = app.test_client().get(f"/offers?currency={currency}").get_data(as_text=True)
    assert f"{price} {currency}" in html and f"{coupon} {currency}" in html
    assert f"{price} UAH" not in html and f"{coupon} UAH" not in html
    assert f"{income} {currency}" in html


def test_currency_switch_uses_local_javascript_and_get_fallback(app, offer_sources):
    # Keep a normal GET form usable when scripts are unavailable and enhance it with a local change handler.
    client = app.test_client()
    html = client.get("/offers").get_data(as_text=True)
    script = client.get("/static/offers.js").get_data(as_text=True)
    assert 'method="get" action="/offers"' in html and '>Показать</button>' in html
    assert '/static/offers.js' in html and 'addEventListener("change"' in script
    assert "requestSubmit()" in script and "fetch(" not in script
    assert "https://" not in html
    offer_sources[0].fetch_offers.assert_not_called()
    offer_sources[1].lookup_many.assert_not_called()


def test_absent_and_successful_empty_snapshots_are_different(app, database, offer_sources):
    # Explain first use without presenting an absent snapshot as a successful empty refresh.
    client = app.test_client()
    initial = client.get("/offers").get_data(as_text=True)
    assert "Котировки ещё не загружены" in initial and "Нет доступных предложений" not in initial
    offer_sources[0].fetch_offers.return_value = []

    # A genuinely empty successful response has a saved timestamp and still offers refresh and other currencies.
    response = client.post("/offers/refresh", data={"currency": "USD"}, follow_redirects=True)
    html = response.get_data(as_text=True)
    assert response.status_code == 200 and "Нет доступных предложений в USD" in html
    assert "Котировки ещё не загружены" not in html and "Успешная загрузка (UTC)" in html
    assert database.get_bank_offer_snapshot("privatbank")["offers"] == []
    offer_sources[1].lookup_many.assert_not_called()


def test_empty_currency_keeps_successful_snapshot_metadata(app, database, offer_snapshot):
    offer_snapshot["offers"] = [offer for offer in offer_snapshot["offers"] if offer["currency"] != "USD"]
    database.replace_bank_offer_snapshot(offer_snapshot)
    html = app.test_client().get("/offers?currency=USD").get_data(as_text=True)
    assert "Нет доступных предложений в USD" in html and offer_snapshot["fetched_at"] in html
    assert "Котировки ещё не загружены" not in html


def test_mixed_quotation_dates_are_shown_per_price(app, database, offer_snapshot):
    # Calculate each row from its own quotation date while keeping the common loading timestamp separate.
    offer_snapshot["offers"][1]["quote_date"] = "2026-11-17"
    database.replace_bank_offer_snapshot(offer_snapshot)
    html = app.test_client().get("/offers").get_data(as_text=True)
    assert "Даты котировки различаются" in html
    assert "Котировка: 2026-11-16" in html and "Котировка: 2026-11-17" in html
    assert offer_snapshot["fetched_at"] in html and "Дата котировки:" not in html


@pytest.mark.parametrize("calendar_state", ["incomplete", "no_coupons", "zero_coupon", "zero_duration"])
def test_calendar_states_preserve_price_and_explain_coupon_and_xirr(app, database, offer_snapshot, calendar_state):
    # Isolate one quote and change only its calendar semantics.
    offer = offer_snapshot["offers"][0]
    offer_snapshot["offers"] = [offer]
    if calendar_state == "incomplete":
        offer.update(calendar=[], calendar_error="Missing or incomplete payment calendar.")
    elif calendar_state == "no_coupons":
        offer["calendar"] = [event for event in offer["calendar"] if event["kind"] == "redemption"]
    elif calendar_state == "zero_coupon":
        offer["calendar"][0]["amount"] = "0"
    else:
        offer["quote_date"] = offer["maturity_date"]
    database.replace_bank_offer_snapshot(offer_snapshot)

    # Keep valid prices and nominal rates visible even when the independent XIRR cannot be calculated.
    html = app.test_client().get("/offers").get_data(as_text=True)
    assert "1031,38 UAH" in html and "15,68%" in html
    if calendar_state == "incomplete":
        assert "Недоступен: Календарь выплат Приват24 отсутствует или неполон." in html
        assert "Не определена: Календарь выплат Приват24 отсутствует или неполон." in html
        assert html.count("Недоступен: Календарь выплат Приват24 отсутствует или неполон.") == 2
    elif calendar_state == "no_coupons":
        assert "Нет будущих купонов" in html and "Не определена" not in html
    elif calendar_state == "zero_coupon":
        assert "0,00 UAH" in html and "Нет будущих купонов" not in html
    else:
        assert "нулевой срок" in html


def test_nbu_failure_warns_and_preserves_new_bank_prices_and_xirr(app, database, offer_sources, offer_snapshot):
    # Refresh bank data successfully even when reference enrichment is unavailable.
    message = "Could not load the NBU directory. Retry or choose manual entry."
    offer_sources[1].lookup_many.side_effect = NbuError(message)
    response = app.test_client().post("/offers/refresh", data={"currency": "UAH"}, follow_redirects=True)
    html = response.get_data(as_text=True)
    assert response.status_code == 200 and "Справочник НБУ недоступен" in html
    assert "Цены и календарь банка сохранены" in html and "13,56%" in html and "1031,38 UAH" in html
    assert "47,02 UAH" in html
    assert "15,68%" not in html and "Недоступна:" in html
    assert all(offer["nominal_rate"] is None for offer in database.get_bank_offer_snapshot("privatbank")["offers"])


def test_unavailable_rates_keep_only_nominal_reason_and_independent_xirr(app, database, offer_snapshot):
    # Keep a calculable calendar while both informational source rates are independently unavailable.
    offer = offer_snapshot["offers"][0]
    offer.update(nominal_rate=None, nominal_rate_error="NBU currency differs from the bank quotation.")
    offer.update(bank_yield=None, bank_yield_error="Unsupported bank yield type.")
    offer_snapshot["offers"] = [offer]
    database.replace_bank_offer_snapshot(offer_snapshot)

    # Explain the missing nominal rate and retain XIRR without displaying the hidden bank rate diagnostic.
    html = app.test_client().get("/offers").get_data(as_text=True)
    assert "Валюта НБУ отличается от котировки банка" in html
    assert "Тип доходности банка не поддерживается" not in html
    assert "13,56%" in html and "15,68%" not in html and "13,00%" not in html


def test_income_uses_today_instead_of_future_quote_and_changes_without_network(
    app, database, offer_snapshot, offer_sources, monkeypatch,
):
    # Preserve today's coupon even when the bank quotation begins two days later.
    offer = offer_snapshot["offers"][0]
    offer["calendar"].append({"kind": "coupon", "payment_date": "2026-11-14", "amount": "5.25"})
    database.replace_bank_offer_snapshot(offer_snapshot)
    client = app.test_client()
    first = client.get("/offers").get_data(as_text=True)

    # Move only today's cutoff, leaving the saved calendar, quotation date and XIRR unchanged.
    class NextDate(date):
        @classmethod
        def today(cls):
            """Return the next local day without modifying the saved quote."""
            return cls(2026, 11, 15)

    monkeypatch.setattr("ovdp_tracker.offers.date", NextDate)
    second = client.get("/offers").get_data(as_text=True)
    assert "52,27 UAH" in first and "52,27 UAH" not in second and "47,02 UAH" in second
    assert "13,56%" in first and "13,56%" in second
    assert database.get_bank_offer_snapshot("privatbank") == offer_snapshot
    offer_sources[0].fetch_offers.assert_not_called()
    offer_sources[1].lookup_many.assert_not_called()


def test_legacy_future_quote_explains_required_refresh_for_income(app, database, offer_snapshot):
    offer_snapshot["offers"][0].pop("calendar_complete")
    database.replace_bank_offer_snapshot(offer_snapshot)
    html = app.test_client().get("/offers").get_data(as_text=True)
    assert "Актуализируйте предложения для расчёта дохода с сегодняшней даты." in html
    assert "1031,38 UAH" in html and "13,56%" in html
