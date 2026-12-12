from collections.abc import Sequence
from datetime import date, datetime, time, timezone

from scraper.automerge import (
    NPT,
    FileChange,
    PullRequest,
    appended_rows,
    classify_changes,
    gate,
)

DAY = date(2026, 12, 11)
PREVIOUS_SESSION = date(2026, 12, 10)
TRADING_DAY_STATES = ["OPEN"] * 8 + ["CLOSE"]


def _summary_path(day: date) -> str:
    return f"data/nepse/{day:%Y/%m}/market_summary_{day}.csv"


def _price_path(day: date) -> str:
    return f"data/nepse/{day:%Y/%m}/today_price_{day}.csv"


def _rows(
    states: Sequence[str], business_date: str, scraped_on: date = DAY
) -> list[dict[str, str]]:
    return [
        {
            "scraped_at_utc": f"{scraped_on}T{5 + index:02d}:15:00+00:00",
            "npt_date": scraped_on.isoformat(),
            "is_market_open": state,
            "business_date": business_date,
            "symbol": "NABIL",
        }
        for index, state in enumerate(states)
    ]


def _pr(**overrides: object) -> PullRequest:
    fields = {
        "number": 210,
        "head_sha": "8447a14",
        "session_date": DAY,
        "author": "app/github-actions",
        "labels": ("Auto-scraped",),
    }
    return PullRequest(**(fields | overrides))


def _npt(hour: int, minute: int = 0) -> datetime:
    return datetime.combine(DAY, time(hour, minute), NPT)


def _csv(*lines: str) -> str:
    return "".join(f"{line}\r\n" for line in lines)


def test_trading_day_is_merged() -> None:
    rows = _rows(TRADING_DAY_STATES, str(DAY))
    changes = [
        FileChange(_summary_path(DAY), "A", rows),
        FileChange(_price_path(DAY), "A", rows),
    ]

    decision = classify_changes(DAY, changes)

    assert decision.action == "merge"
    assert "8/9 snapshots OPEN" in decision.reason


def test_holiday_appending_to_previous_session_is_closed() -> None:
    rows = _rows(["CLOSE"] * 9, str(PREVIOUS_SESSION))
    changes = [
        FileChange(_summary_path(PREVIOUS_SESSION), "M", rows),
        FileChange(_price_path(PREVIOUS_SESSION), "M", rows),
    ]

    decision = classify_changes(DAY, changes)

    assert decision.action == "close"
    assert str(PREVIOUS_SESSION) in decision.reason


def test_holiday_creating_previous_session_file_is_closed() -> None:
    rows = _rows(["CLOSE"] * 9, str(PREVIOUS_SESSION))
    changes = [FileChange(_price_path(PREVIOUS_SESSION), "A", rows)]

    assert classify_changes(DAY, changes).action == "close"


def test_post_close_snapshots_of_trading_day_are_merged() -> None:
    changes = [FileChange(_price_path(DAY), "M", _rows(["CLOSE"], str(DAY)))]

    assert classify_changes(DAY, changes).action == "merge"


def test_all_close_without_business_date_is_skipped() -> None:
    changes = [FileChange(_price_path(DAY), "A", _rows(["CLOSE"] * 9, ""))]

    assert classify_changes(DAY, changes).action == "skip"


def test_open_snapshots_with_previous_session_data_are_skipped() -> None:
    rows = _rows(["OPEN"] * 3, str(PREVIOUS_SESSION))
    changes = [FileChange(_price_path(PREVIOUS_SESSION), "M", rows)]

    decision = classify_changes(DAY, changes)

    assert decision.action == "skip"
    assert str(PREVIOUS_SESSION) in decision.reason


def test_trading_day_touching_previous_session_is_skipped() -> None:
    changes = [
        FileChange(_price_path(PREVIOUS_SESSION), "M", _rows(["CLOSE"], str(PREVIOUS_SESSION))),
        FileChange(_price_path(DAY), "A", _rows(TRADING_DAY_STATES, str(DAY))),
    ]

    assert classify_changes(DAY, changes).action == "skip"


def test_non_market_files_are_skipped() -> None:
    changes = [
        FileChange(_price_path(DAY), "A", _rows(TRADING_DAY_STATES, str(DAY))),
        FileChange("data/ipo/ipo_feed.json", "M", None),
    ]

    decision = classify_changes(DAY, changes)

    assert decision.action == "skip"
    assert "data/ipo/ipo_feed.json" in decision.reason


def test_modified_or_deleted_files_are_skipped() -> None:
    assert classify_changes(DAY, [FileChange(_price_path(DAY), "M", None)]).action == "skip"
    assert classify_changes(DAY, [FileChange(_price_path(DAY), "D", None)]).action == "skip"


def test_rows_scraped_on_another_day_are_skipped() -> None:
    rows = _rows(TRADING_DAY_STATES, str(DAY), scraped_on=PREVIOUS_SESSION)
    changes = [FileChange(_price_path(DAY), "A", rows)]

    assert classify_changes(DAY, changes).action == "skip"


def test_empty_pr_is_skipped() -> None:
    assert classify_changes(DAY, []).action == "skip"


def test_appended_rows_of_new_file() -> None:
    head = _csv("symbol,is_market_open", "NABIL,OPEN", "NICA,OPEN")

    assert appended_rows(None, head) == [
        {"symbol": "NABIL", "is_market_open": "OPEN"},
        {"symbol": "NICA", "is_market_open": "OPEN"},
    ]


def test_appended_rows_returns_only_new_rows() -> None:
    base = _csv("symbol,is_market_open", "NABIL,OPEN")
    head = _csv("symbol,is_market_open", "NABIL,OPEN", "NABIL,CLOSE")

    assert appended_rows(base, head) == [{"symbol": "NABIL", "is_market_open": "CLOSE"}]


def test_appended_rows_rejects_rewrites() -> None:
    base = _csv("symbol,is_market_open", "NABIL,OPEN")

    assert appended_rows(base, _csv("symbol,is_market_open", "NABIL,CLOSE")) is None
    assert appended_rows(base, _csv("symbol,state", "NABIL,OPEN", "NICA,OPEN")) is None
    assert appended_rows(base, "") is None


def test_gate_waits_until_session_settles() -> None:
    assert gate(_pr(), _npt(14, 30)).action == "wait"
    assert gate(_pr(), _npt(16)) is None
    assert gate(_pr(session_date=PREVIOUS_SESSION), _npt(14, 30)) is None


def test_gate_converts_to_npt() -> None:
    settled = _npt(15, 45).astimezone(timezone.utc)
    in_session = _npt(14, 45).astimezone(timezone.utc)

    assert gate(_pr(), settled) is None
    assert gate(_pr(), in_session).action == "wait"


def test_gate_skips_labeled_prs() -> None:
    decision = gate(_pr(labels=("invalid", "Auto-scraped")), _npt(16))

    assert decision.action == "skip"
    assert "invalid" in decision.reason
    assert gate(_pr(labels=()), _npt(16)) is None


def test_gate_skips_prs_not_from_scrape_workflow() -> None:
    now = _npt(16)

    assert gate(_pr(author="someone"), now).action == "skip"
    assert gate(_pr(is_cross_repository=True), now).action == "skip"
    assert gate(_pr(is_draft=True), now).action == "skip"
    assert gate(_pr(session_date=date(2026, 12, 12)), now).action == "skip"
