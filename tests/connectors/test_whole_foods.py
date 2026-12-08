import json
from datetime import date

import pytest
import responses as rsps_lib

from custom_components.grocery_ads.connectors.whole_foods import (
    DEFAULT_LOCATION_ID,
    FLYER_URL_TEMPLATE,
    STORE_SUMMARY_URL_TEMPLATE,
    WholeFoodsConnector,
)


def _promo(brand, name, regular, sale, prime):
    return {
        "originBrandName": brand,
        "productName": name,
        "regularPrice": regular,
        "salePrice": sale,
        "primePrice": prime,
        "startDate": "2026-12-02T05:00:00Z",
        "endDate": "2026-12-08T05:00:00Z",
    }


# Shapes taken from the Lake Oswego (10654) flyer of 2026-12-02.
PROMOTIONS = [
    _promo("Rao's", "Pasta Sauces, 24 oz", "$8.79", "$6.66 ea", "$5.99 ea"),
    _promo("Organic", "Cosmic Crisp Apples", "$3.49/lb", "$2.99/lb", "$2.69/lb"),
    _promo("Avocados From Mexico", "Medium Hass Avocados", "$0.99", "4 for $5.56", "4 for $5"),
    _promo("Amy's", "Soups, 14 oz", "$4.79", "15% off", "23% off"),
    # Prime-only deals: no everyone price.
    _promo("Organic Rancher", "Organic NY Strip Steak", "$15.99", "", "30% off"),
    _promo("365 brand", "Pork or Chicken Sausage", "$5.99", "", "Buy 2, Get 1 Free"),
    # No single regular price to take a percentage of.
    _promo("Wild Caught", "Sockeye Salmon Fillets", "Regular prices vary", "11% off", "20% off"),
    _promo("Oatly", "Oat Milk", "$4.99 to $5.99", "22% off", "30% off"),
    # Wine has no extra Prime discount.
    _promo("Pizzolato", "Spumante Prosecco Brut, 750 ml", "$16.99", "$2 off", "*Excluded from the extra 10% off"),
    _promo("", "All Live Oysters", "Regular prices vary", "", "$1.50 ea"),
]


def _page(promotions, store_id=10654):
    data = {"props": {"pageProps": {"storeId": store_id, "storeName": "Lake Oswego", "promotions": promotions}}}
    return (
        '<html><body><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(data)}</script></body></html>"
    )


def _by_name(items):
    return {item.item_name: item for item in items}


def test_prime_uses_prime_prices_and_includes_prime_only_deals():
    items = _by_name(WholeFoodsConnector(prime=True)._parse_page(_page(PROMOTIONS)))

    assert set(items) == {
        "Rao's Pasta Sauces, 24 oz",
        "Organic Cosmic Crisp Apples",
        "Avocados From Mexico Medium Hass Avocados",
        "Amy's Soups, 14 oz",
        "Organic Rancher Organic NY Strip Steak",
        "365 brand Pork or Chicken Sausage",
        "Pizzolato Spumante Prosecco Brut, 750 ml",
        "All Live Oysters",
    }
    sauce = items["Rao's Pasta Sauces, 24 oz"]
    assert (sauce.price, sauce.unit, sauce.sale_type) == (5.99, "ea", "prime price")
    assert sauce.store == "whole_foods"
    assert sauce.category == ""
    assert (sauce.valid_from, sauce.valid_to) == (date(2026, 12, 2), date(2026, 12, 8))

    apples = items["Organic Cosmic Crisp Apples"]
    assert (apples.price, apples.unit) == (2.69, "lb")

    avocados = items["Avocados From Mexico Medium Hass Avocados"]
    assert (avocados.price, avocados.sale_type) == (1.25, "4 for $5 with Prime")

    assert items["Amy's Soups, 14 oz"].price == 3.69  # 4.79 * 0.77
    assert items["Organic Rancher Organic NY Strip Steak"].price == 11.19  # 15.99 * 0.7
    sausage = items["365 brand Pork or Chicken Sausage"]
    assert (sausage.price, sausage.sale_type) == (3.99, "Buy 2, Get 1 Free with Prime")

    wine = items["Pizzolato Spumante Prosecco Brut, 750 ml"]
    assert (wine.price, wine.sale_type) == (14.99, "$2 off")


def test_regular_uses_everyone_prices_and_drops_prime_only_deals():
    items = _by_name(WholeFoodsConnector(prime=False)._parse_page(_page(PROMOTIONS)))

    assert set(items) == {
        "Rao's Pasta Sauces, 24 oz",
        "Organic Cosmic Crisp Apples",
        "Avocados From Mexico Medium Hass Avocados",
        "Amy's Soups, 14 oz",
        "Pizzolato Spumante Prosecco Brut, 750 ml",
    }
    sauce = items["Rao's Pasta Sauces, 24 oz"]
    assert (sauce.price, sauce.sale_type) == (6.66, "sale")
    assert items["Avocados From Mexico Medium Hass Avocados"].price == 1.39
    assert items["Amy's Soups, 14 oz"].sale_type == "15% off"


def test_page_for_a_different_store_gives_no_items():
    page = _page(PROMOTIONS, store_id=10260)
    assert WholeFoodsConnector(location_id="10654")._parse_page(page) == []


def test_page_without_next_data_gives_no_items():
    assert WholeFoodsConnector()._parse_page("<html></html>") == []


@rsps_lib.activate
def test_fetch_reads_the_store_flyer():
    rsps_lib.add(
        rsps_lib.GET,
        FLYER_URL_TEMPLATE.format(location_id=DEFAULT_LOCATION_ID),
        body=_page(PROMOTIONS),
        status=200,
    )
    assert len(WholeFoodsConnector(prime=True).fetch()) == 8


@rsps_lib.activate
def test_lookup_location_returns_display_name():
    rsps_lib.add(
        rsps_lib.GET,
        STORE_SUMMARY_URL_TEMPLATE.format(location_id="10654"),
        json={"storeId": 10654, "displayName": "Lake Oswego", "status": "Open"},
        status=200,
    )
    assert WholeFoodsConnector.lookup_location("10654") == "Lake Oswego"


@rsps_lib.activate
def test_lookup_location_unknown_store_is_none():
    rsps_lib.add(
        rsps_lib.GET,
        STORE_SUMMARY_URL_TEMPLATE.format(location_id="99999"),
        body="Page Not Found",
        status=404,
    )
    assert WholeFoodsConnector.lookup_location("99999") is None


@rsps_lib.activate
def test_fetch_raises_on_http_error():
    import requests

    rsps_lib.add(
        rsps_lib.GET,
        FLYER_URL_TEMPLATE.format(location_id=DEFAULT_LOCATION_ID),
        status=503,
    )
    with pytest.raises(requests.HTTPError):
        WholeFoodsConnector().fetch()
