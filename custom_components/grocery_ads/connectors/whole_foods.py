import json
import re
from datetime import date, datetime

import requests

from .base import BROWSER_HEADERS, BaseConnector
from ..schema import AdItem

# Whole Foods' sales flyer differs per store. Without a store-id the page is
# an empty JS shell (why it was first rejected, 2026-09-21); with one, the
# Next.js page embeds every promotion in __NEXT_DATA__ at
# props.pageProps.promotions, no login needed (confirmed 2026-12-07).
# The store's own summary endpoint is public too and is used by the config
# flow to check a typed-in store ID and name the entry. There's no public
# ZIP -> store lookup (the site's own one is 403 without a browser session),
# so the store ID is typed in: it's the store-id in the store's "Sales" link.
DEFAULT_LOCATION_ID = "10654"  # Lake Oswego, OR
FLYER_URL_TEMPLATE = "https://www.wholefoodsmarket.com/sales-flyer?store-id={location_id}"
STORE_SUMMARY_URL_TEMPLATE = "https://www.wholefoodsmarket.com/api/stores/{location_id}/summary"

_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
# "$2.99/lb", "$5.54 ea", "$8.79"
_PRICE_RE = re.compile(r"\$(\d+(?:\.\d+)?)\s*(?:/\s*(lb)|\b(ea)\b)?", re.IGNORECASE)
_MULTI_RE = re.compile(r"(\d+)\s+for\s+\$(\d+(?:\.\d+)?)", re.IGNORECASE)
_PERCENT_OFF_RE = re.compile(r"(\d+(?:\.\d+)?)%\s*off", re.IGNORECASE)
_AMOUNT_OFF_RE = re.compile(r"\$(\d+(?:\.\d+)?)\s*off", re.IGNORECASE)
_BOGO_RE = re.compile(r"buy\s+(\d+),?\s+get\s+(\d+)\s+free", re.IGNORECASE)


class WholeFoodsConnector(BaseConnector):
    store_id = "whole_foods"

    def __init__(self, location_id: str = DEFAULT_LOCATION_ID, prime: bool = False):
        self.location_id = location_id
        # Every promotion has a Prime price and most a lower-discount one
        # for everyone else; which one is "the" price is the user's call.
        self.prime = prime

    @staticmethod
    def lookup_location(location_id: str) -> str | None:
        """The store's display name ("Lake Oswego"), or None if there's no
        open store with that ID."""
        url = STORE_SUMMARY_URL_TEMPLATE.format(location_id=location_id)
        resp = requests.get(url, headers=BROWSER_HEADERS, timeout=15)
        if resp.status_code in (400, 404):
            return None
        resp.raise_for_status()
        data = resp.json()
        if str(data.get("storeId")) != str(location_id):
            return None
        return data.get("displayName") or str(location_id)

    def fetch(self) -> list[AdItem]:
        url = FLYER_URL_TEMPLATE.format(location_id=self.location_id)
        resp = requests.get(url, headers=BROWSER_HEADERS, timeout=20)
        resp.raise_for_status()
        return self._parse_page(resp.text)

    def _parse_page(self, html: str) -> list[AdItem]:
        match = _NEXT_DATA_RE.search(html)
        if not match:
            return []
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            return []
        page_props = data.get("props", {}).get("pageProps", {})
        # The page falls back to some other store when the ID isn't one it
        # knows; that store's ad isn't this entry's ad.
        if str(page_props.get("storeId")) != str(self.location_id):
            return []

        scraped_at = datetime.now()
        items = []
        for promo in page_props.get("promotions") or []:
            item = self._parse_promotion(promo, scraped_at)
            if item:
                items.append(item)
        return items

    def _parse_promotion(self, promo: dict, scraped_at: datetime) -> AdItem | None:
        try:
            valid_from = date.fromisoformat(promo["startDate"][:10])
            # endDate is midnight Central at the start of the last day
            # (Tuesday), stored as 05:00Z, so its date part is that day.
            valid_to = date.fromisoformat(promo["endDate"][:10])
            name = (promo.get("productName") or "").strip()
        except (KeyError, TypeError, ValueError):
            return None
        if not name:
            return None
        brand = (promo.get("originBrandName") or "").strip()
        if brand:
            name = f"{brand} {name}"

        regular = promo.get("regularPrice") or ""
        sale = (promo.get("salePrice") or "").strip()
        prime = (promo.get("primePrice") or "").strip()

        deal, with_prime = sale, False
        if self.prime:
            # Wine is "*Excluded from the extra 10% off" for Prime, i.e.
            # the sale price is the Prime price too.
            if prime and "excluded" not in prime.lower() and _effective_price(prime, regular):
                deal, with_prime = prime, True
        if not deal:
            # Prime-only deal, and this entry doesn't use Prime.
            return None

        parsed = _effective_price(deal, regular)
        if not parsed:
            # "16% off" a "Regular prices vary" or "$7.99 to $13.99" item:
            # there's no single price to give it.
            return None
        price, unit, is_plain_price = parsed

        if is_plain_price:
            sale_type = "prime price" if with_prime else "sale"
        else:
            sale_type = f"{deal} with Prime" if with_prime else deal

        return AdItem(
            store=self.store_id,
            item_name=name,
            category="",
            price=round(price, 2),
            unit=unit,
            sale_type=sale_type,
            valid_from=valid_from,
            valid_to=valid_to,
            scraped_at=scraped_at,
        )


def _effective_price(deal: str, regular: str) -> tuple[float, str, bool] | None:
    """(price, unit, is_plain_price) for one deal string, or None when no
    single price follows from it.

    "$2.69/lb" and "4 for $5" give their price directly. "30% off", "$2 off"
    and "Buy 1, Get 1 Free" are worked out from the regular price, which
    only works when that's a single price ("$15.99", "$3.49/lb") rather than
    a range or "Regular prices vary".
    """
    multi = _MULTI_RE.search(deal)
    if multi:
        return float(multi.group(2)) / int(multi.group(1)), "ea", False

    percent = _PERCENT_OFF_RE.search(deal)
    amount = _AMOUNT_OFF_RE.search(deal)
    bogo = _BOGO_RE.search(deal)
    if percent or amount or bogo:
        base = _single_price(regular)
        if not base:
            return None
        base_price, unit = base
        if percent:
            price = base_price * (1 - float(percent.group(1)) / 100)
        elif amount:
            price = base_price - float(amount.group(1))
        else:
            paid, free = int(bogo.group(1)), int(bogo.group(2))
            price = base_price * paid / (paid + free)
        return (price, unit, False) if price > 0 else None

    plain = _single_price(deal)
    if plain:
        return plain[0], plain[1], True
    return None


def _single_price(text: str) -> tuple[float, str] | None:
    """A lone "$X", "$X ea" or "$X/lb" -> (X, unit); ranges are None."""
    if not text or " to " in text.lower():
        return None
    matches = _PRICE_RE.findall(text)
    if len(matches) != 1:
        return None
    amount, per_lb, each = matches[0]
    return float(amount), "lb" if per_lb else "ea"
