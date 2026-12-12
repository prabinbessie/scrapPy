"""NEPSE payloads below are trimmed from live API responses (2026-12-12)."""

import csv

from scraper.nepse import market
from scraper.nepse.client import NepseDataClient

MARKET_SUMMARY_PAYLOAD = [
    {"detail": "Total Turnover Rs:", "value": 3401705448.91},
    {"detail": "Total Traded Shares", "value": 8393857.0},
    {"detail": "Total Transactions", "value": 32096.0},
    {"detail": "Total Scrips Traded", "value": 360.0},
    {"detail": "Total Market Capitalization Rs:", "value": 4468238455647.2},
    {"detail": "Total Float Market Capitalization Rs:", "value": 1536096265618.6},
]

NEPSE_INDEX_PAYLOAD = [
    {"index": "Sensitive Index", "change": -1.71, "perChange": -0.35, "currentValue": 475.94},
    {"index": "NEPSE Index", "change": -9.84, "perChange": -0.37, "currentValue": 2591.5},
    {"index": "Float Index", "change": -0.71, "perChange": -0.39, "currentValue": 181.09},
    {"index": "Sensitive Float Index", "change": -0.64, "perChange": -0.39, "currentValue": 161.82},
]

PRICE_PAYLOAD = [
    {"businessDate": "2026-12-11", "symbol": "NABIL", "lastTradedPrice": 512.0},
]

EXPECTED_SUMMARY = {
    "total_turnover": 3401705448.91,
    "total_traded_shares": 8393857.0,
    "total_transactions": 32096.0,
    "total_trades": 32096.0,
    "total_market_cap": 4468238455647.2,
    "floated_market_cap": 1536096265618.6,
    "nepse_index": 2591.5,
    "nepse_point_change": -9.84,
    "nepse_percentage_change": -0.37,
}


class FakeNepseScraper:
    def is_market_open(self):
        return True

    def get_market_summary(self):
        return MARKET_SUMMARY_PAYLOAD

    def get_nepse_index(self):
        return NEPSE_INDEX_PAYLOAD

    def get_today_price(self):
        return PRICE_PAYLOAD


def test_market_summary_is_keyed_by_label() -> None:
    client = NepseDataClient(scraper=FakeNepseScraper())

    assert client.fetch_market_summary() == {
        "total turnover": 3401705448.91,
        "total traded shares": 8393857.0,
        "total transactions": 32096.0,
        "total scrips traded": 360.0,
        "total market capitalization": 4468238455647.2,
        "total float market capitalization": 1536096265618.6,
    }


def test_nepse_index_entry_is_selected() -> None:
    client = NepseDataClient(scraper=FakeNepseScraper())

    assert client.fetch_nepse_index()["currentValue"] == 2591.5


def test_unexpected_payloads_give_empty_values() -> None:
    class ChangedApi:
        def get_market_summary(self):
            return {}

        def get_nepse_index(self):
            return [{"index": "Float Index", "currentValue": 181.09}]

    client = NepseDataClient(scraper=ChangedApi())

    assert client.fetch_market_summary() == {}
    assert client.fetch_nepse_index() == {}


def test_summary_row_records_market_totals_and_index(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(market, "_is_within_trading_window", lambda _dt: True)
    monkeypatch.setattr(market, "NEPSE_DATA_DIR", tmp_path)

    market.scrape_market_to_csv(client=NepseDataClient(scraper=FakeNepseScraper()))

    with (tmp_path / "2026" / "12" / "market_summary_2026-12-11.csv").open(newline="") as file:
        (row,) = csv.DictReader(file)
    assert row["as_of_date"] == "2026-12-11"
    assert {field: float(row[field]) for field in EXPECTED_SUMMARY} == EXPECTED_SUMMARY
