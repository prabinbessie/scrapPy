from __future__ import annotations

import re
from typing import Any

from scraper.config import NEPSE_VERIFY_SSL

NEPSE_INDEX_NAME = "nepse index"


class NepseDataClient:
    def __init__(self, verify_ssl: bool = NEPSE_VERIFY_SSL, scraper: Any | None = None) -> None:
        if scraper is None:
            try:
                from nepse_scraper import NepseScraper
            except ImportError as error:
                raise RuntimeError(
                    "Missing dependency 'nepse-scraper'. Install with: pip install nepse-scraper"
                ) from error
            scraper = NepseScraper(verify_ssl=verify_ssl)

        self._client = scraper

    def fetch_market_status(self) -> dict[str, Any]:
        market_open = self._client.is_market_open()
        return {"isOpen": "OPEN" if market_open else "CLOSE"}

    def fetch_market_summary(self) -> dict[str, Any]:
        """Market totals keyed by label, e.g. ``{"total turnover": 3401705448.91}``."""
        result = self._client.get_market_summary()
        if not isinstance(result, list):
            return {}
        return {
            _summary_label(item["detail"]): item.get("value")
            for item in result
            if isinstance(item, dict) and item.get("detail")
        }

    def fetch_nepse_index(self) -> dict[str, Any]:
        """The NEPSE Index entry: ``currentValue``, ``change``, ``perChange`` and more."""
        result = self._client.get_nepse_index()
        if not isinstance(result, list):
            return {}
        for item in result:
            if isinstance(item, dict) and str(item.get("index", "")).lower() == NEPSE_INDEX_NAME:
                return item
        return {}

    def fetch_today_price(self) -> list[dict[str, Any]]:
        result = self._client.get_today_price()
        if not isinstance(result, list):
            return []
        return [item for item in result if isinstance(item, dict)]

    def fetch_company_disclosures(self) -> dict[str, Any]:
        result = self._client.get_company_disclosures()
        if isinstance(result, dict):
            return result

        if isinstance(result, list):
            return {"companyNews": result, "exchangeMessages": []}

        return {"companyNews": [], "exchangeMessages": []}


def _summary_label(detail: Any) -> str:
    words = re.sub(r"[^a-z]+", " ", str(detail).lower()).split()
    if words and words[-1] == "rs":
        words.pop()
    return " ".join(words)
