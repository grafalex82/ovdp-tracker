"""Verify the payments section, its independent receipts, filters and navigation."""

from datetime import date
import re

import pytest

from ovdp_tracker.payments import confirm_payment
from ovdp_tracker.portfolio import list_payment_events


TODAY = date(2026, 7, 1)


@pytest.fixture
def local_today(monkeypatch):
    class LocalDate(date):
        @classmethod
        def today(cls):
            """Return the local date used for the payments page and receipt forms."""
            return cls(2026, 7, 1)

    monkeypatch.setattr("ovdp_tracker.portfolio.date", LocalDate)
    monkeypatch.setattr("ovdp_tracker.web.date", LocalDate)


@pytest.fixture
def payment_data(database, lot, lot_data):
    # Two purchases share a historical coupon and separate same-day coupon and redemption events.
    other_bank = database.add_bank("Банк Б")
    neighbor = database.add_lot(issue_id=lot["issue_id"], bank_id=other_bank["id"], **{**lot_data, "quantity": 5})
    past = database.add_scheduled_payment(
        issue_id=lot["issue_id"], kind="coupon", planned_date="2026-06-30", amount="80"
    )
    coupon = database.add_scheduled_payment(
        issue_id=lot["issue_id"], kind="coupon", planned_date="2027-06-01", amount="85"
    )
    redemption = database.add_scheduled_payment(
        issue_id=lot["issue_id"], kind="redemption", planned_date="2027-06-01", amount="1000"
    )
    zero = database.add_scheduled_payment(
        issue_id=lot["issue_id"], kind="coupon", planned_date="2026-07-01", amount="0"
    )
    before = database.add_scheduled_payment(
        issue_id=lot["issue_id"], kind="coupon", planned_date="2024-01-01", amount="80"
    )
    return lot, neighbor, past, coupon, redemption, zero, before


def rows(html):
    return [row.split("</tr>", 1)[0] for row in html.split('<tr data-lot-id="')[1:]]


def tables(html):
    return re.findall(r"<table\b[^>]*>.*?</table>", html, re.DOTALL)


def cells(markup, tag):
    return [
        (dict(re.findall(r'([\w-]+)="([^"]*)"', attributes)), content.strip())
        for attributes, content in re.findall(fr"<{tag}\b([^>]*)>(.*?)</{tag}>", markup, re.DOTALL)
    ]


def test_sortable_markup_is_limited_to_upcoming_payments(app, database, payment_data, local_today):
    # Populate all three event groups while retaining the independent monthly totals table.
    lot, _, past, _, _, _, _ = payment_data
    confirm_payment(database, lot["id"], past["id"], {"actual_date": "2026-07-01", "amount": "795"}, TODAY)
    with app.test_client() as client:
        response = client.get("/payments")
    page_tables = tables(response.get_data(as_text=True))
    assert response.status_code == 200 and len(page_tables) == 4
    monthly, overdue, upcoming, history = page_tables
    assert "Месячные итоги · UAH" in monthly
    assert all('class="payments-table"' in table for table in (overdue, upcoming, history))
    assert all("data-sort-" not in table for table in (monthly, overdue, history))
    assert all(rows(table) for table in (overdue, upcoming, history))
    assert 'id="upcoming-payments-table"' in upcoming
    assert 'data-sort-table="upcoming-payments"' in upcoming
    assert 'data-sort-default-column="planned-date"' in upcoming
    assert 'data-sort-default-direction="asc"' in upcoming

    # Declare exactly seven sortable columns and leave the two actual-payment columns unmarked.
    headers = cells(upcoming, "th")
    assert [(attrs.get("data-sort-column"), attrs.get("data-sort-type"), text) for attrs, text in headers] == [
        ("isin", "identifier", "Облигация"), ("purchase", "integer", "Покупка"), ("bank", "text", "Банк"),
        ("kind", "text", "Тип"), ("planned-date", "date", "Плановая дата"),
        ("planned-amount", "decimal", "План, UAH"), (None, None, "Фактическая дата"),
        (None, None, "Факт, UAH"), ("status", "text", "Статус"),
    ]
    assert all(attrs["scope"] == "col" and "<button" not in text for attrs, text in headers)
    assert all("data-sort-" not in str(attrs) for attrs, _ in headers[6:8])
    assert all("data-sort-" not in str(attrs) for row in rows(upcoming) for attrs, _ in cells(row, "td")[6:8])


def test_upcoming_keys_preserve_purchase_event_pairs_zero_coupons_and_links(app, database, payment_data, local_today):
    # Capture the source events before visiting a page that must only present their separate purchase rights.
    lot, neighbor, past, coupon, redemption, zero, _ = payment_data
    actual = confirm_payment(database, lot["id"], past["id"], {"actual_date": "2026-07-01", "amount": "795"}, TODAY)
    source = list_payment_events(database, currency="UAH", today=TODAY)["upcoming"]
    before_lots = database.list_lots()
    before_schedule = database.list_scheduled_payments()
    with app.test_client() as client:
        upcoming = tables(client.get("/payments").get_data(as_text=True))[2]
    expected_pairs = [
        (lot["id"], zero["id"]), (neighbor["id"], zero["id"]),
        (lot["id"], coupon["id"]), (lot["id"], redemption["id"]),
        (neighbor["id"], coupon["id"]), (neighbor["id"], redemption["id"]),
    ]
    pairs = re.findall(r'<tr data-lot-id="(\d+)" data-payment-id="(\d+)">', upcoming)
    assert [(int(lot_id), int(event_id)) for lot_id, event_id in pairs] == expected_pairs
    rendered_rows = rows(upcoming)
    assert len(rendered_rows) == len(source) == 6

    # Match raw keys to source data, excluding localized number formatting and action text.
    for payment, row in zip(source, rendered_rows):
        row_cells = cells(row, "td")
        assert len(row_cells) == 9
        status = "Нулевой купон — подтверждение не требуется" if payment["status"] == "zero" else "Не подтверждено"
        assert [attrs.get("data-sort-value") for attrs, _ in row_cells] == [
            payment["isin"], str(payment["lot_id"]), payment["bank_name"],
            "Купон" if payment["kind"] == "coupon" else "Погашение", payment["planned_date"],
            payment["planned_amount"], None, None, status,
        ]
        assert row_cells[5][1] == payment["planned_amount"].replace(".", ",")
        assert row_cells[6][1] == row_cells[7][1] == "—"
        assert f'href="/issues/{payment["isin"]}"' in row_cells[0][1]
        assert f'href="/purchases/{payment["lot_id"]}"' in row_cells[1][1]
        confirmation = f'/purchases/{payment["lot_id"]}/payments/{payment["id"]}/confirm'
        if payment["status"] == "zero":
            assert row_cells[5][0]["data-sort-value"] == "0.00"
            assert "<a " not in row_cells[8][1]
        else:
            assert f'href="{confirmation}"' in row_cells[8][1]
            assert "Подтвердить выплату" in row_cells[8][1]
            with app.test_client() as client:
                assert client.get(confirmation).status_code == 200

    # Reading the rows and confirmation forms must preserve all plans and existing receipts.
    assert database.list_lots() == before_lots
    assert database.list_scheduled_payments() == before_schedule
    assert database.list_actual_payments() == [actual]


@pytest.mark.parametrize("path, enabled", [
    ("/", True), ("/history", True), ("/payments", True), ("/statistics", False), ("purchase", False),
])
def test_shared_sort_script_is_deferred_on_portfolio_and_payments_only(app, lot, local_today, path, enabled):
    # Open the list pages and unrelated pages directly, using only the temporary test database.
    path = f'/purchases/{lot["id"]}' if path == "purchase" else path
    with app.test_client() as client:
        response = client.get(path)
        html = response.get_data(as_text=True)
        asset = client.get("/static/table-sort.js")

    # Serve one local shared script with deferred loading and retain the portfolio filter script.
    assert response.status_code == asset.status_code == 200
    scripts = [tag for tag in re.findall(r"<script\b[^>]*>", html) if 'src="/static/table-sort.js"' in tag]
    assert len(scripts) == int(enabled)
    if enabled:
        assert re.search(r"\bdefer(?:\s|>)", scripts[0])
    if path in ("/", "/history"):
        assert '<script src="/static/portfolio.js" defer></script>' in html


def test_list_retains_distinct_pairs_and_actual_date_filter(database, payment_data):
    # A receipt in July replaces only the first purchase's June expectation.
    lot, neighbor, past, coupon, redemption, zero, before = payment_data
    actual = confirm_payment(database, lot["id"], past["id"], {"actual_date": "2026-07-01", "amount": "795.00"}, TODAY)
    groups = list_payment_events(database, currency="UAH", today=TODAY)
    assert [(item["lot_id"], item["planned_amount"]) for item in groups["overdue"]] == [(neighbor["id"], "400.00")]
    assert groups["overdue"][0]["bank_name"] == "Банк Б" and groups["history"][0]["bank_name"] == "Банк А"
    assert [(item["lot_id"], item["actual"]["amount"]) for item in groups["history"]] == [(lot["id"], "795.00")]
    assert groups["history"][0]["actual"] == actual
    assert all(item["id"] != before["id"] for events in groups.values() for item in events)
    assert len([item for item in groups["upcoming"] if item["id"] in (coupon["id"], redemption["id"])]) == 4
    assert all(item["status"] == "zero" for item in groups["upcoming"] if item["id"] == zero["id"])

    # Both boundaries are inclusive and the actual date selects the receipt independently of its plan.
    june = list_payment_events(database, currency="UAH", start=date(2026, 6, 30), end=date(2026, 6, 30), today=TODAY)
    july = list_payment_events(database, currency="UAH", start=TODAY, end=TODAY, today=TODAY)
    assert len(june["overdue"]) == 1 and not june["history"]
    assert len(july["history"]) == 1 and not july["overdue"]
    assert len(july["upcoming"]) == 2


def test_currency_and_closed_purchase_history(app, database, payment_data, issue_data, bank, lot_data, local_today):
    # Close one purchase after its coupon and add a separate USD issue with its own entitlement.
    lot, neighbor, past, _, _, _, _ = payment_data
    database.add_sale(lot_id=lot["id"], sale_date="2026-06-30", sale_price="1000", quantity=10)
    usd = database.add_issue(**{**issue_data, "isin": "UA4000000002", "currency": "USD"})
    usd_lot = database.add_lot(issue_id=usd["id"], bank_id=bank["id"], **lot_data)
    usd_event = database.add_scheduled_payment(issue_id=usd["id"], kind="coupon", planned_date="2026-06-30", amount="2")
    uah = list_payment_events(database, currency="UAH", today=TODAY)
    dollars = list_payment_events(database, currency="USD", today=TODAY)
    assert {(item["lot_id"], item["id"]) for item in uah["overdue"]} == {
        (lot["id"], past["id"]), (neighbor["id"], past["id"])
    }
    assert [(item["lot_id"], item["id"]) for item in dollars["overdue"]] == [(usd_lot["id"], usd_event["id"])]
    assert all(not events for events in list_payment_events(database, currency="EUR", today=TODAY).values())
    with app.test_client() as client:
        page = client.get("/payments?currency=USD").get_data(as_text=True)
    assert usd["isin"] in page and lot["isin"] not in page
    assert 'value="USD" selected' in page and "Продажа" not in page


def test_http_date_boundaries_closed_history_and_today(
    app, database, payment_data, local_today, issue_data, bank, lot_data,
):
    # Close the neighboring purchase after its June coupon and record the first receipt in July.
    lot, neighbor, past, _, _, _, _ = payment_data
    database.add_sale(lot_id=neighbor["id"], sale_date="2026-06-30", sale_price="1000", quantity=5)
    confirm_payment(database, lot["id"], past["id"], {"actual_date": "2026-07-01", "amount": "795"}, TODAY)
    with app.test_client() as client:
        june = client.get("/payments?currency=UAH&start=2026-06-30&end=2026-06-30").get_data(as_text=True)
        july = client.get("/payments?currency=UAH&start=2026-07-01&end=2026-07-01").get_data(as_text=True)
        assert len(rows(june)) == 1 and f'Покупка №{neighbor["id"]}' in june
        assert "400,00" in june and "Требует подтверждения" in june and "795,00" not in june
        assert "795,00" in july and f'Покупка №{lot["id"]}' in july
        assert "400,00" not in july and "Нулевой купон — подтверждение не требуется" in july

    # A positive event planned today is upcoming, not overdue, and is included at both boundaries.
    issue = database.add_issue(**{**issue_data, "isin": "UA4000000002"})
    today_lot = database.add_lot(issue_id=issue["id"], bank_id=bank["id"], **lot_data)
    event = database.add_scheduled_payment(issue_id=issue["id"], kind="coupon", planned_date="2026-07-01", amount="80")
    groups = list_payment_events(database, currency="UAH", start=TODAY, end=TODAY, today=TODAY)
    today_event, = [item for item in groups["upcoming"] if item["id"] == event["id"]]
    assert today_event["lot_id"] == today_lot["id"] and today_event["status"] == "pending"


def test_page_navigation_confirmation_and_correction(app, database, payment_data, local_today):
    # Follow the payments tab and confirm only one purchase of the shared event.
    lot, neighbor, past, coupon, redemption, zero, _ = payment_data
    with app.test_client() as client:
        page = client.get("/payments").get_data(as_text=True)
        assert '<span aria-current="page">Выплаты</span>' in page
        assert '<span aria-current="page">Выплаты</span></li>' in page
        assert '<a href="/">Портфель</a>' in page
        assert f'href="/issues/{lot["isin"]}"' in page and f'href="/purchases/{lot["id"]}"' in page
        assert len([row for row in rows(page) if f'data-payment-id="{coupon["id"]}"' in row]) == 2
        assert len([row for row in rows(page) if f'data-payment-id="{redemption["id"]}"' in row]) == 2
        zero_rows = [row for row in rows(page) if f'data-payment-id="{zero["id"]}"' in row]
        assert len(zero_rows) == 2 and all("подтверждение не требуется" in row for row in zero_rows)
        assert all("Подтвердить выплату</a>" not in row for row in zero_rows)
        card = client.get(f'/purchases/{lot["id"]}').get_data(as_text=True)
        assert 'aria-current="true">Портфель</a>' in card
        assert f'<a href="/issues/{lot["isin"]}">{lot["isin"]}</a>' in card
        path = f'/purchases/{lot["id"]}/payments/{past["id"]}/confirm'
        assert path in page
        assert client.post(path, data={"actual_date": "2026-07-01", "amount": "795"}).status_code == 302
        page = client.get("/payments").get_data(as_text=True)
        first = next(row for row in rows(page) if row.startswith(f'{lot["id"]}" data-payment-id="{past["id"]}"'))
        second = next(row for row in rows(page) if row.startswith(f'{neighbor["id"]}" data-payment-id="{past["id"]}"'))
        assert "795,00" in first and "Подтверждено" in first and "Исправить выплату" in first
        assert "400,00" in second and "Требует подтверждения" in second and "Подтвердить выплату" in second
        assert "Банк А" in first and "Банк Б" in second and '<th scope="col">Банк</th>' in page
        cells = re.findall(r"<td(?:\s[^>]*)?>(.*?)</td>", first, re.DOTALL)
        assert len(cells) == 9
        assert "2026-06-30" in cells[4] and "800,00" in cells[5]
        assert "2026-07-01" in cells[6] and "795,00" in cells[7]
        assert "Подтверждено" in cells[8] and "Исправить выплату" in cells[8]
        second_cells = re.findall(r"<td(?:\s[^>]*)?>(.*?)</td>", second, re.DOTALL)
        assert "Требует подтверждения" in second_cells[8] and "Подтвердить выплату" in second_cells[8]
        assert len(database.list_actual_payments()) == 1
        actual, = database.list_actual_payments()
        assert f'/purchases/{lot["id"]}/payments/{actual["id"]}/edit' in first
        assert f'/purchases/{neighbor["id"]}/payments/{past["id"]}/confirm' in second


@pytest.mark.parametrize("query", ["start=2026-08-01&end=2026-07-01", "start=2026-02-30", "end=bad"])
def test_invalid_range_does_not_evaluate_payments(app, local_today, monkeypatch, query):
    # An invalid range must not call the domain listing even if saved data exists.
    def unexpected(*args, **kwargs):
        raise AssertionError("Invalid range must not be evaluated.")

    monkeypatch.setattr("ovdp_tracker.web.list_payment_events", unexpected)
    with app.test_client() as client:
        response = client.get(f"/payments?{query}")
    html = response.get_data(as_text=True)
    assert response.status_code == 400 and 'role="alert"' in html
    assert "Ближайшие выплаты</h2>" not in html and 'aria-invalid="true"' in html


@pytest.mark.parametrize("currency, day", [("EUR", "2026-07-01"), ("UAH", "2028-07-01")])
def test_empty_result_and_filter_values(app, payment_data, local_today, currency, day):
    # An empty currency or date range keeps the selected values and shows an empty state in each section.
    with app.test_client() as client:
        response = client.get(f"/payments?currency={currency}&start={day}&end={day}")
    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert f'value="{currency}" selected' in page and page.count(f'value="{day}"') == 2
    assert page.count("Выплат за выбранный период нет.") == 3
    assert not rows(page)

    # Keep the upcoming table's sort metadata without treating the nine-column empty state as a data row.
    monthly, overdue, upcoming, history = tables(page)
    assert all("data-sort-" not in table for table in (monthly, overdue, history))
    assert 'data-sort-table="upcoming-payments"' in upcoming
    assert upcoming.count("data-sort-column=") == 7
    assert "data-sort-value=" not in upcoming
    assert '<tr><td colspan="9">Выплат за выбранный период нет.</td></tr>' in upcoming
