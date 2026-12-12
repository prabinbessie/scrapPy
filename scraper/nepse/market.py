from __future__ import annotations

from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from scraper.config import NEPSE_DATA_DIR
from scraper.io import append_rows_to_csv
from scraper.nepse.client import NepseDataClient
from scraper.nepse.fallback import fetch_sharesansar_live_rows

NPT_TZ = ZoneInfo("Asia/Kathmandu")
MARKET_OPEN_TIME_NPT = time(11, 0)
MARKET_CUTOFF_TIME_NPT = time(15, 5)

MARKET_SUMMARY_FIELDS = [
    "scraped_at_utc",
    "scraped_at_npt",
    "npt_date",
    "npt_time",
    "scraped_epoch",
    "weekday",
    "hour_utc",
    "hour_npt",
    "is_market_open",
    "as_of_date",
    "total_turnover",
    "total_traded_shares",
    "total_transactions",
    "total_trades",
    "total_market_cap",
    "floated_market_cap",
    "nepse_index",
    "nepse_point_change",
    "nepse_percentage_change",
]


TODAY_PRICE_FIELDS = [
    "scraped_at_utc",
    "scraped_at_npt",
    "npt_date",
    "npt_time",
    "scraped_epoch",
    "weekday",
    "hour_utc",
    "hour_npt",
    "price_source",
    "is_market_open",
    "business_date",
    "symbol",
    "security_name",
    "open_price",
    "high_price",
    "low_price",
    "close_price",
    "last_traded_price",
    "previous_closing_price",
    "point_change",
    "percentage_change",
    "total_traded_quantity",
    "total_traded_value",
    "total_trades",
    "intraday_range",
    "intraday_range_pct_of_open",
    "return_from_prev_close_pct",
    "turnover_per_trade",
    "vwap_proxy",
]


PRICE_KEY_ALIASES: dict[str, list[str]] = {
    "business_date": ["businessDate", "asOf"],
    "symbol": ["symbol", "securitySymbol"],
    "security_name": ["securityName", "companyName"],
    "open_price": ["openPrice"],
    "high_price": ["highPrice"],
    "low_price": ["lowPrice"],
    "close_price": ["closePrice"],
    "last_traded_price": ["lastTradedPrice", "lastUpdatedPrice", "ltp"],
    "previous_close": ["previousClosing", "previousClose", "previousDayClosePrice"],
    "point_change": ["pointChange", "change"],
    "percentage_change": ["percentageChange", "perChange"],
    "total_traded_quantity": ["totalTradedQuantity", "volume"],
    "total_traded_value": ["totalTradedValue", "turnover"],
    "total_trades": ["totalTrades", "numberOfTransactions"],
}

SUMMARY_KEY_ALIASES: dict[str, list[str]] = {
    "total_turnover": ["total turnover"],
    "total_traded_shares": ["total traded shares"],
    "total_transactions": ["total transactions"],
    # NEPSE reports a single trade count, which is what both columns mean.
    "total_trades": ["total transactions"],
    "total_market_cap": ["total market capitalization"],
    "floated_market_cap": ["total float market capitalization"],
}

INDEX_KEY_ALIASES: dict[str, list[str]] = {
    "nepse_index": ["currentValue"],
    "nepse_point_change": ["change"],
    "nepse_percentage_change": ["perChange"],
}

PRICE_NUMERIC_FIELDS: tuple[str, ...] = (
    "open_price",
    "high_price",
    "low_price",
    "close_price",
    "last_traded_price",
    "previous_close",
    "point_change",
    "percentage_change",
    "total_traded_quantity",
    "total_traded_value",
    "total_trades",
)


def _pick(source: dict[str, Any], keys: list[str], default: Any = None) -> Any:
    for key in keys:
        if key in source and source[key] not in (None, ""):
            return source[key]
    return default


def _to_float(value: Any) -> float | None:
    if value in (None, "", "-"):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


def _safe_div(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator in (None, 0):
        return None
    return numerator / denominator


def _to_percent(value: float | None) -> float | None:
    if value is None:
        return None
    return value * 100


def _time_dimensions(scraped_at_utc: str, scraped_at_npt: str) -> dict[str, int | str]:
    scraped_dt = datetime.fromisoformat(scraped_at_utc)
    scraped_npt = datetime.fromisoformat(scraped_at_npt)
    return {
        "scraped_at_npt": scraped_at_npt,
        "npt_date": scraped_npt.date().isoformat(),
        "npt_time": scraped_npt.time().replace(microsecond=0).isoformat(),
        "scraped_epoch": int(scraped_dt.timestamp()),
        "weekday": scraped_dt.weekday(),
        "hour_utc": scraped_dt.hour,
        "hour_npt": scraped_npt.hour,
    }


def _is_within_trading_window(scraped_at_npt: datetime) -> bool:
    current = scraped_at_npt.time().replace(tzinfo=None)
    return MARKET_OPEN_TIME_NPT <= current <= MARKET_CUTOFF_TIME_NPT


def _parse_date_token(value: Any) -> date | None:
    if not value:
        return None

    text = str(value).strip()
    if not text:
        return None

    # Keep strict parsing for stable partition keys.
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue

    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        return None


def _business_date(today_price: list[dict[str, Any]]) -> date | None:
    if not today_price:
        return None
    return _parse_date_token(_pick(today_price[0], ["businessDate", "asOf"]))


def _daily_market_paths(partition_date: date) -> tuple[Path, Path]:
    year = f"{partition_date.year:04d}"
    month = f"{partition_date.month:02d}"
    day = partition_date.isoformat()
    base = NEPSE_DATA_DIR / year / month
    return (
        base / f"market_summary_{day}.csv",
        base / f"today_price_{day}.csv",
    )


def _resolved_numeric_values(
    source: dict[str, Any], aliases: dict[str, list[str]]
) -> dict[str, float | None]:
    return {field_name: _to_float(_pick(source, keys)) for field_name, keys in aliases.items()}


def _resolved_price_values(item: dict[str, Any]) -> dict[str, Any]:
    values = {field_name: _pick(item, aliases) for field_name, aliases in PRICE_KEY_ALIASES.items()}

    for field_name in PRICE_NUMERIC_FIELDS:
        values[field_name] = _to_float(values.get(field_name))

    return values


def _derived_price_metrics(values: dict[str, Any]) -> dict[str, float | None]:
    open_price = values["open_price"]
    high_price = values["high_price"]
    low_price = values["low_price"]
    last_traded_price = values["last_traded_price"]
    previous_close = values["previous_close"]
    point_change = values["point_change"]
    total_traded_quantity = values["total_traded_quantity"]
    total_traded_value = values["total_traded_value"]
    total_trades = values["total_trades"]

    intraday_range = None
    if high_price is not None and low_price is not None:
        intraday_range = high_price - low_price

    return_from_prev_close = None
    if last_traded_price is not None and previous_close is not None:
        return_from_prev_close = last_traded_price - previous_close

    return {
        "point_change": point_change if point_change is not None else return_from_prev_close,
        "intraday_range": intraday_range,
        "intraday_range_pct_of_open": _to_percent(_safe_div(intraday_range, open_price)),
        "return_from_prev_close_pct": _to_percent(
            _safe_div(return_from_prev_close, previous_close)
        ),
        "turnover_per_trade": _safe_div(total_traded_value, total_trades),
        "vwap_proxy": _safe_div(total_traded_value, total_traded_quantity),
    }


def _build_market_summary_row(
    summary: dict[str, Any],
    nepse_index: dict[str, Any],
    status: dict[str, Any],
    as_of_date: date | None,
    scraped_at_utc: str,
    scraped_at_npt: str,
) -> dict[str, Any]:
    time_values = _time_dimensions(scraped_at_utc, scraped_at_npt)
    return {
        "scraped_at_utc": scraped_at_utc,
        **time_values,
        "is_market_open": _pick(status, ["isOpen", "status"], "CLOSE"),
        "as_of_date": as_of_date.isoformat() if as_of_date else None,
        **_resolved_numeric_values(summary, SUMMARY_KEY_ALIASES),
        **_resolved_numeric_values(nepse_index, INDEX_KEY_ALIASES),
    }


def _build_today_price_rows(
    today_price: list[dict[str, Any]],
    status: dict[str, Any],
    scraped_at_utc: str,
    scraped_at_npt: str,
    price_source: str,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    time_values = _time_dimensions(scraped_at_utc, scraped_at_npt)
    market_state = _pick(status, ["isOpen", "status"], "CLOSE")

    for item in today_price:
        values = _resolved_price_values(item)
        derived = _derived_price_metrics(values)

        row = {
            "scraped_at_utc": scraped_at_utc,
            **time_values,
            "price_source": price_source,
            "is_market_open": market_state,
            "business_date": values["business_date"],
            "symbol": values["symbol"],
            "security_name": values["security_name"],
            "open_price": values["open_price"],
            "high_price": values["high_price"],
            "low_price": values["low_price"],
            "close_price": values["close_price"],
            "last_traded_price": values["last_traded_price"],
            "previous_closing_price": values["previous_close"],
            "point_change": derived["point_change"],
            "percentage_change": values["percentage_change"],
            "total_traded_quantity": values["total_traded_quantity"],
            "total_traded_value": values["total_traded_value"],
            "total_trades": values["total_trades"],
            "intraday_range": derived["intraday_range"],
            "intraday_range_pct_of_open": derived["intraday_range_pct_of_open"],
            "return_from_prev_close_pct": derived["return_from_prev_close_pct"],
            "turnover_per_trade": derived["turnover_per_trade"],
            "vwap_proxy": derived["vwap_proxy"],
        }
        rows.append(row)

    return rows


def scrape_market_to_csv(client: NepseDataClient | None = None) -> dict[str, Any]:
    data_client = client or NepseDataClient()
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    now_npt = now_utc.astimezone(NPT_TZ)

    if not _is_within_trading_window(now_npt):
        return {
            "summary_rows_written": 0,
            "price_rows_written": 0,
            "price_source": "skipped_outside_trading_hours_npt",
            "skipped": True,
        }

    scraped_at_utc = now_utc.isoformat()
    scraped_at_npt = now_npt.isoformat()

    status = data_client.fetch_market_status()
    summary = data_client.fetch_market_summary()
    nepse_index = data_client.fetch_nepse_index()
    price_source = "nepse_official"

    try:
        today_price = data_client.fetch_today_price()
    except Exception:
        today_price = []

    if not today_price:
        today_price = fetch_sharesansar_live_rows()
        price_source = "sharesansar_fallback"

    business_date = _business_date(today_price)
    partition_date = business_date or now_npt.date()

    summary_row = _build_market_summary_row(
        summary, nepse_index, status, business_date, scraped_at_utc, scraped_at_npt
    )
    today_price_rows = _build_today_price_rows(
        today_price,
        status,
        scraped_at_utc,
        scraped_at_npt,
        price_source,
    )
    summary_csv_path, price_csv_path = _daily_market_paths(partition_date)

    summary_count = append_rows_to_csv(
        summary_csv_path,
        [summary_row],
        MARKET_SUMMARY_FIELDS,
        unique_key_fields=["scraped_at_utc"],
    )
    price_count = append_rows_to_csv(
        price_csv_path,
        today_price_rows,
        TODAY_PRICE_FIELDS,
        unique_key_fields=["scraped_at_utc", "symbol"],
    )

    return {
        "summary_rows_written": summary_count,
        "price_rows_written": price_count,
        "price_source": price_source,
        "partition_date": partition_date.isoformat(),
    }
