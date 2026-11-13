"""Verify typed portfolio sort keys without changing financial presentation or position links."""

from datetime import date
import re

import pytest

from ovdp_tracker.analytics import get_position_returns


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    # Keep upcoming coupons and closed positions independent of the machine's date.
    class LocalDate(date):
        @classmethod
        def today(cls):
            """Return the local day used by portfolio markup checks."""
            return cls(2026, 7, 1)

    # Freeze HTTP calculations while domain calls receive the same date explicitly.
    monkeypatch.setattr("ovdp_tracker.web.date", LocalDate)
    return LocalDate.today()


@pytest.fixture
def position(database, bank):
    # Include an overdue coupon and two upcoming coupons with distinct unit amounts.
    issue = database.add_issue(
        isin="UA4000000001", nominal="1000", currency="UAH", maturity_date="2027-06-01",
        nominal_rate="10.0040001",
    )
    lot = database.add_lot(
        issue_id=issue["id"], bank_id=bank["id"], purchase_date="2025-01-01", purchase_price="950.01", quantity=10,
    )
    for kind, day, amount in [
        ("coupon", "2026-06-01", "79"), ("coupon", "2026-12-01", "80.01"),
        ("coupon", "2027-06-01", "85"), ("redemption", "2027-06-01", "1000"),
    ]:
        database.add_scheduled_payment(issue_id=issue["id"], kind=kind, planned_date=day, amount=amount)
    return issue, lot


def cells(markup, tag):
    return [
        (dict(re.findall(r'([\w-]+)="([^"]*)"', attributes)), content.strip())
        for attributes, content in re.findall(fr"<{tag}\b([^>]*)>(.*?)</{tag}>", markup, re.DOTALL)
    ]


def position_cells(html, isin):
    return cells(html.split(f'data-isin="{isin}"', 1)[1].split("</tr>", 1)[0], "td")


@pytest.mark.parametrize("closed", [False, True])
def test_portfolio_declares_typed_columns_default_order_and_raw_keys(app, database, position, fixed_today, closed):
    # Reuse one position in both views, closing it through the public storage API when requested.
    issue, lot = position
    if closed:
        database.add_sale(lot_id=lot["id"], sale_date="2026-06-15", sale_price="1000", quantity=lot["quantity"])
    annual = get_position_returns(database, issue["isin"], today=fixed_today)["xirr"]["rate"]

    # Inspect the server-rendered table before any sorting script enhances its headers.
    with app.test_client() as client:
        response = client.get("/history" if closed else "/")
        html = response.get_data(as_text=True)
        assert client.get(f'/issues/{issue["isin"]}').status_code == 200
    assert response.status_code == 200
    table = html.split('<table id="portfolio-table"', 1)[1].split("</table>", 1)[0]
    assert 'data-sort-table="portfolio"' in table
    assert 'data-sort-default-column="isin"' in table
    assert 'data-sort-default-direction="asc"' in table
    expected_columns = [
        ("isin", "identifier", "ISIN"), ("quantity", "integer", "Количество"),
        ("coupon", "decimal", "Купон"), ("coupon-date", "date", "Дата купона"),
        ("remaining-coupons", "integer", "Осталось купонов"), ("maturity-date", "date", "Погашение"),
        ("nominal-rate", "decimal", "Доходность"), ("xirr", "float", "Ожидаемая доходность, % годовых"),
    ]
    if not closed:
        expected_columns.append(("share", "decimal", "Доля в портфеле"))
    headers = cells(table, "th")
    assert [(attrs["data-sort-column"], attrs["data-sort-type"], text) for attrs, text in headers] == expected_columns
    assert all(attrs["scope"] == "col" and "<button" not in text for attrs, text in headers)

    # Keep full source values aligned with the headers, omitting keys only for undefined metrics.
    row = position_cells(html, issue["isin"])
    expected_values = [
        issue["isin"], "0" if closed else "10", None if closed else "80.01", None if closed else "2026-12-01",
        "0" if closed else "2", "2027-06-01", "10.0040001", None if annual is None else str(annual),
    ]
    if not closed:
        expected_values.append("9500.10")
    assert [attrs.get("data-sort-value") for attrs, _ in row] == expected_values
    assert f'href="/issues/{issue["isin"]}">{issue["isin"]}</a>' in row[0][1]
    assert "Требует подтверждения" in row[0][1]
    assert "10,0040001%" in row[6][1]
    if closed:
        assert "Доля в портфеле" not in table
        assert row[2][1] == "Нет будущего купона" and row[3][1] == "—"
    else:
        assert row[2][1] == "80,01" and row[8][1] == "100,00%"


@pytest.mark.parametrize("annual", [-0.12345678901234567, 0.0, None])
def test_xirr_key_preserves_raw_negative_zero_and_missing_rates(app, position, monkeypatch, annual):
    # Supply exact solver results to isolate source-key serialization from the numerical algorithm.
    result = {"rate": annual, "reason": "numerical_failure" if annual is None else None}
    monkeypatch.setattr("ovdp_tracker.web.get_position_returns", lambda *args, **kwargs: {"xirr": result})

    # Preserve a real zero and a negative rate while leaving an undefined rate without a key.
    with app.test_client() as client:
        html = client.get("/").get_data(as_text=True)
    attrs, text = position_cells(html, position[0]["isin"])[7]
    if annual is None:
        assert "data-sort-value" not in attrs
        assert "численный расчёт не удался" in text
    else:
        assert attrs["data-sort-value"] == str(annual)
        assert text == f"{annual * 100:.2f}".replace(".", ",") + "%"


def test_equal_displayed_yields_keep_distinct_unrounded_keys(app, database, bank, position, monkeypatch):
    # Render two distinct source rates that both round to the same displayed percentage.
    second = database.add_issue(isin="UA4000000002", nominal="1000", currency="UAH", maturity_date="2027-06-01")
    database.add_lot(
        issue_id=second["id"], bank_id=bank["id"], purchase_date="2025-01-01", purchase_price="1000", quantity=1,
    )
    rates = {position[0]["isin"]: 0.10001, second["isin"]: 0.10004}
    monkeypatch.setattr(
        "ovdp_tracker.web.get_position_returns",
        lambda database, isin, **kwargs: {"xirr": {"rate": rates[isin], "reason": None}},
    )

    # Compare source attributes separately from the unchanged localized text.
    with app.test_client() as client:
        html = client.get("/").get_data(as_text=True)
    yields = [position_cells(html, isin)[7] for isin in rates]
    assert [attrs["data-sort-value"] for attrs, _ in yields] == ["0.10001", "0.10004"]
    assert [text for _, text in yields] == ["10,00%", "10,00%"]


@pytest.mark.parametrize("nominal_rate", ["", "0", "0.00"])
def test_missing_coupon_and_nominal_rate_keys_do_not_confuse_zero(app, database, bank, nominal_rate):
    # Retain a zero coupon in the calendar without inventing a positive upcoming coupon.
    issue = database.add_issue(
        isin="UA4000000001", nominal="1000", currency="UAH", maturity_date="2027-06-01", nominal_rate=nominal_rate,
    )
    database.add_lot(
        issue_id=issue["id"], bank_id=bank["id"], purchase_date="2025-01-01", purchase_price="1000", quantity=1,
    )
    database.add_scheduled_payment(issue_id=issue["id"], kind="coupon", planned_date="2027-06-01", amount="0")

    # Missing dates and amounts have no key, while a zero count or declared nominal rate retains its key.
    with app.test_client() as client:
        row = position_cells(client.get("/").get_data(as_text=True), issue["isin"])
    assert [attrs.get("data-sort-value") for attrs, _ in row] == [
        issue["isin"], "1", None, None, "0", "2027-06-01", nominal_rate or None, None, "1000.00",
    ]
    assert row[2][1] == "Нет будущего купона" and row[3][1] == "—"
    assert row[6][1] == (nominal_rate.replace(".", ",") + "%" if nominal_rate else "Не указана")
    assert "нет погашения остатка" in row[7][1]


@pytest.mark.parametrize("has_positive_cost", [False, True])
def test_share_key_uses_exact_cost_only_when_share_is_defined(app, database, bank, has_positive_cost):
    # A zero-cost position has a defined zero share only when another position contributes to the denominator.
    issue = database.add_issue(isin="UA4000000001", nominal="1000", currency="UAH", maturity_date="2027-06-01")
    database.add_lot(
        issue_id=issue["id"], bank_id=bank["id"], purchase_date="2025-01-01", purchase_price="0", quantity=1,
    )
    if has_positive_cost:
        neighbor = database.add_issue(isin="UA4000000002", nominal="1000", currency="UAH", maturity_date="2027-06-01")
        database.add_lot(
            issue_id=neighbor["id"], bank_id=bank["id"], purchase_date="2025-01-01",
            purchase_price="9007199254740992.01", quantity=1,
        )

    # Keep exact cents beyond binary float precision and distinguish a zero share from an undefined one.
    with app.test_client() as client:
        html = client.get("/").get_data(as_text=True)
    attrs, text = position_cells(html, issue["isin"])[8]
    if has_positive_cost:
        assert attrs["data-sort-value"] == "0.00" and text == "0,00%"
        assert position_cells(html, neighbor["isin"])[8][0]["data-sort-value"] == "9007199254740992.01"
    else:
        assert "data-sort-value" not in attrs
        assert "Не определена: нулевая себестоимость" in text
