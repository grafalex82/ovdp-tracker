"""Exercise manual bank quotation forms and catalogue actions through HTTP."""

from datetime import date
from html import unescape
import re
from unittest.mock import Mock

import pytest

from ovdp_tracker.db import Database, DatabaseError
from ovdp_tracker.nbu import NbuClient, NbuError, parse_bond_data
from ovdp_tracker.privatbank import PrivatBankClient, PrivatBankError


@pytest.fixture
def nbu_client(app):
    # Provide a deterministic issue with an exact, complete NBU calendar.
    client = Mock(spec=NbuClient)
    client.lookup.return_value = parse_bond_data({
        "cpcode": "UA4000238976", "cptype": "DCP", "nominal": 1000, "val_code": "UAH",
        "razm_date": "2024-01-01", "pgs_date": "2027-03-24", "auk_proc": "15.68", "pay_period": 182,
        "cpdescr": "ОВДП", "payments": [
            {"pay_type": "1", "pay_date": "2027-03-24", "pay_val": "78.40"},
            {"pay_type": "2", "pay_date": "2027-03-24", "pay_val": "1000.00"},
        ],
    })
    app.extensions["nbu"] = client
    return client


@pytest.fixture
def form_values():
    return {"isin": "UA4000238976", "bank_name": "Банк А", "purchase_price": "1031,38",
            "quote_date": "2026-11-16"}


def test_new_form_preview_and_save(app, database, nbu_client, form_values):
    # Show the local date by default and preview verified NBU data without writing a quotation.
    client = app.test_client()
    html = client.get("/offers/new").get_data(as_text=True)
    assert f'value="{date.today().isoformat()}"' in html
    response = client.post("/offers/new", data={**form_values, "action": "preview"})
    html = response.get_data(as_text=True)
    assert response.status_code == 200 and "Данные НБУ" in html and "78,40 UAH" in html
    assert 'name="currency"' not in html and 'name="nominal"' not in html
    assert database.list_bank_offers() == []

    # Saving fetches the issue again and ignores forged NBU parameters.
    response = client.post("/offers/new", data={**form_values, "action": "save", "currency": "USD"})
    assert response.status_code == 302 and "currency=UAH" in response.location
    saved = database.list_bank_offers()[0]
    assert saved["quote_date"] == "2026-11-16" and saved["currency"] == "UAH"
    assert nbu_client.lookup.call_count == 2


def test_error_preserves_values_and_allows_retry(app, database, nbu_client, form_values):
    # Retain entered fields on network failure and allow a subsequent successful submission.
    nbu_client.lookup.side_effect = NbuError("Could not load the NBU directory. Retry or choose manual entry.")
    client = app.test_client()
    response = client.post("/offers/new", data={**form_values, "action": "save"})
    html = response.get_data(as_text=True)
    assert response.status_code == 400 and "Повторите попытку" in html
    assert all(value in html for value in form_values.values())
    assert database.list_bank_offers() == []
    nbu_client.lookup.side_effect = None
    assert client.post("/offers/new", data={**form_values, "action": "save"}).status_code == 302


def test_edit_manual_quote_without_network_and_duplicate_link(app, database, nbu_client, form_values):
    # Save two bank quotes and show the original NBU data in the edit form.
    client = app.test_client()
    client.post("/offers/new", data=form_values)
    client.post("/offers/new", data={**form_values, "bank_name": "Банк Б"})
    first, second = database.list_bank_offers()
    html = client.get(f'/offers/{first["id"]}/edit').get_data(as_text=True)
    assert "Данные НБУ" in html and "78,40 UAH" in html

    # Edit unchanged ISIN without a network call and preserve the other quotation.
    nbu_client.reset_mock()
    nbu_client.lookup.side_effect = NbuError("NBU is unavailable.")
    response = client.post(f'/offers/{first["id"]}/edit', data={**form_values, "purchase_price": "999.00"})
    assert response.status_code == 302 and database.get_manual_bank_offer(first["id"])["purchase_price"] == "999.00"
    nbu_client.lookup.assert_not_called()
    assert database.get_manual_bank_offer(second["id"]) == second

    # A normalized duplicate points the user to the existing quote and preserves both records.
    response = client.post(f'/offers/{first["id"]}/edit', data={**form_values, "bank_name": " БАНК б "})
    assert response.status_code == 409 and f'/offers/{second["id"]}/edit' in response.get_data(as_text=True)
    assert database.get_manual_bank_offer(second["id"]) == second


def test_manual_only_catalogue_and_manual_deletion(app, database, nbu_client, form_values):
    # Show a manual quotation even before any PrivatBank snapshot exists.
    client = app.test_client()
    client.post("/offers/new", data=form_values)
    saved = database.list_bank_offers()[0]
    nbu_client.reset_mock()
    html = client.get("/offers").get_data(as_text=True)
    assert "Банк А" in html and "Календарь: НБУ" in html and "Котировка: 2026-11-16" in html
    assert f'/offers/{saved["id"]}/edit' in html and f'/offers/{saved["id"]}/delete' in html
    nbu_client.lookup.assert_not_called()

    # Visiting or submitting without confirmation does not remove the saved quotation.
    assert client.get(f'/offers/{saved["id"]}/delete').status_code == 200
    assert client.post(f'/offers/{saved["id"]}/delete').status_code == 400
    assert database.get_manual_bank_offer(saved["id"]) == saved
    assert client.post(f'/offers/{saved["id"]}/delete', data={"confirm": "delete"}).status_code == 302
    assert database.list_bank_offers() == []


def test_common_table_shows_sources_dates_and_filters(app, database, nbu_client, form_values):
    # Save the same ISIN from two sources and an independently saved foreign-currency quote.
    client = app.test_client()
    client.post("/offers/new", data=form_values)
    manual = database.list_bank_offers()[0]
    automatic = {**manual, "bank_name": "ПриватБанк", "quote_date": "2026-11-17", "purchase_price": "1000.00"}
    database.replace_bank_offer_snapshot({
        "provider_key": "privatbank", "bank_name": "ПриватБанк", "fetched_at": "2026-11-13T12:00:00Z",
        "nbu_warning": None, "offers": [automatic],
    })
    database.add_manual_bank_offer({**manual, "bank_name": "Другой банк", "currency": "USD"})

    # Show separate bank rows, dates and calendar sources while filtering out other currencies.
    html = client.get("/offers?currency=UAH").get_data(as_text=True)
    assert html.count("<td>UA4000238976</td>") == 2 and "Банк А" in html and "ПриватБанк" in html
    assert "Календарь: НБУ" in html and "Календарь: ПриватБанк" in html
    assert "Котировка: 2026-11-16" in html and "Котировка: 2026-11-17" in html
    assert "Другой банк" not in html
    html_usd = client.get("/offers?currency=USD").get_data(as_text=True)
    assert "Другой банк" in html_usd and "Банк А" not in html_usd


def test_purchase_links_prefill_each_quotation(app, database, nbu_client, form_values):
    # Save two quotations for the same issue with different banks, dates and prices.
    client = app.test_client()
    client.post("/offers/new", data=form_values)
    manual = database.list_bank_offers()[0]
    automatic = {**manual, "bank_name": "ПриватБанк", "quote_date": "2026-11-17", "purchase_price": "1000.00"}
    database.replace_bank_offer_snapshot({
        "provider_key": "privatbank", "bank_name": "ПриватБанк", "fetched_at": "2026-11-13T12:00:00Z",
        "nbu_warning": None, "offers": [automatic],
    })

    # Follow both links and check that each form contains its own quotation values.
    html = client.get("/offers").get_data(as_text=True)
    links = re.findall(r'href="([^"]+)">Купить</a>', html)
    assert len(links) == 2
    for link, offer in zip(links, database.list_bank_offers()):
        form = client.get(unescape(link)).get_data(as_text=True)
        for field, value in (("isin", offer["isin"]), ("bank_name", offer["bank_name"]),
                             ("purchase_date", offer["quote_date"]), ("purchase_price", offer["purchase_price"])):
            assert re.search(rf'name="{field}"[^>]*value="{re.escape(value)}"', form)
    assert database.list_lots() == []


def test_refresh_and_confirmed_clear_preserve_portfolio(app, database, nbu_client, form_values, lot):
    # Keep manual offers in multiple currencies and a portfolio purchase while refreshing PrivatBank.
    client = app.test_client()
    client.post("/offers/new", data=form_values)
    manual = database.list_bank_offers()[0]
    database.add_manual_bank_offer({**manual, "bank_name": "Банк Б", "currency": "USD"})
    portfolio = database.get_lot(lot["id"])
    bank = Mock(spec=PrivatBankClient)
    bank.fetch_offers.return_value = []
    app.extensions["privatbank"] = bank
    response = client.post("/offers/refresh", data={"currency": "UAH"})
    assert response.status_code == 302 and len(database.list_bank_offers()) == 2
    assert database.get_bank_offer_snapshot("privatbank")["offers"] == []

    # Cancel or missing confirmation must preserve all records in every currency.
    html = client.get("/offers/clear?currency=UAH").get_data(as_text=True)
    assert "всех банков и валют" in html and "Отмена" in html
    assert client.post("/offers/clear", data={"currency": "UAH"}).status_code == 400
    assert len(database.list_bank_offers()) == 2

    # Confirming clears both currencies and source metadata, but not the portfolio.
    response = client.post("/offers/clear", data={"currency": "UAH", "confirm": "clear"})
    assert response.status_code == 302 and database.list_bank_offers() == []
    assert database.get_bank_offer_snapshot("privatbank") is None
    assert database.get_lot(lot["id"]) == portfolio


def test_clear_failure_retains_all_quotes(app, database, nbu_client, form_values, monkeypatch):
    # Preserve a saved quote if a storage error interrupts the confirmed operation.
    client = app.test_client()
    client.post("/offers/new", data=form_values)
    before = database.list_bank_offers()

    def fail_clear(self):
        raise DatabaseError("Injected failure.")

    monkeypatch.setattr(Database, "clear_bank_offers", fail_clear)
    response = client.post("/offers/clear", data={"currency": "UAH", "confirm": "clear"})
    assert response.status_code == 400 and "Не удалось очистить котировки" in response.get_data(as_text=True)
    assert database.list_bank_offers() == before


def test_automatic_quote_cannot_be_edited_or_deleted(app, database, nbu_client, form_values):
    # Create an automatic row and prevent manual routes from changing it by ID.
    client = app.test_client()
    client.post("/offers/new", data=form_values)
    manual = database.list_bank_offers()[0]
    database.replace_bank_offer_snapshot({
        "provider_key": "privatbank", "bank_name": "ПриватБанк", "fetched_at": "2026-11-13T12:00:00Z",
        "nbu_warning": None, "offers": [manual],
    })
    automatic = next(row for row in database.list_bank_offers() if row["provider_key"] == "privatbank")
    assert client.get(f'/offers/{automatic["id"]}/edit').status_code == 404
    assert client.post(f'/offers/{automatic["id"]}/delete', data={"confirm": "delete"}).status_code == 404
    assert database.get_bank_offer_snapshot("privatbank")["offers"] == [manual]


def test_invalid_nbu_calendar_and_failed_refresh_preserve_manual_quote(app, database, nbu_client, form_values):
    # Save one manual quote, then reject another quote when its NBU calendar is incomplete.
    client = app.test_client()
    client.post("/offers/new", data=form_values)
    saved = database.list_bank_offers()[0]
    nbu_client.lookup.return_value["payments"].pop()
    response = client.post("/offers/new", data={**form_values, "bank_name": "Банк Б"})
    assert response.status_code == 400 and "погашение" in response.get_data(as_text=True)
    assert database.list_bank_offers() == [saved]

    # A failed PrivatBank refresh keeps the manual row visible in the error response.
    bank = Mock(spec=PrivatBankClient)
    bank.fetch_offers.side_effect = PrivatBankError("Could not load public Privat24 offers. Retry later.")
    app.extensions["privatbank"] = bank
    response = client.post("/offers/refresh", data={"currency": "UAH"})
    assert response.status_code == 503 and "Банк А" in response.get_data(as_text=True)
    assert database.list_bank_offers() == [saved]
