from __future__ import annotations

import json
import time

import httpx
import pytest

from nemlig import Nemlig, NemligError, Product


def make_client(handler) -> Nemlig:
    client = Nemlig("user@example.dk", "secret-pass")
    client._http.close()
    client._http = httpx.Client(
        base_url="https://www.nemlig.com",
        transport=httpx.MockTransport(handler),
    )
    return client


def test_product_organic_detection() -> None:
    assert Product(1, "Letmælk", 14.95, "14,95 kr/L", ["Økologisk"]).organic is True
    assert Product(2, "Øko rugbrød", 22.0, "22 kr/stk", []).organic is True
    assert Product(3, "Almindelig mælk", 11.95, "11,95 kr/L", ["Nøglehul"]).organic is False


def test_three_step_login_and_search_caching() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/webapi/AntiForgery":
            return httpx.Response(200, json={"Header": "X-XSRF-TOKEN", "Value": "xsrf-1"})
        if request.url.path == "/webapi/Token":
            assert request.headers["X-XSRF-TOKEN"] == "xsrf-1"
            return httpx.Response(200, json="bearer-1")
        if request.url.path == "/webapi/login":
            assert request.headers["Authorization"] == "Bearer bearer-1"
            body = json.loads(request.content)
            assert body == {"Username": "user@example.dk", "Password": "secret-pass"}
            return httpx.Response(200, json={"IsLoggedIn": True})
        if request.url.path == "/webapi/v2/AppSettings/Website":
            return httpx.Response(200, json={"CombinedProductsAndSitecoreTimestamp": "ts-123"})
        if request.url.path == "/" and request.url.params.get("GetAsJson") == "1":
            return httpx.Response(
                200,
                json={"Settings": {"TimeslotUtc": "2026121210-60-60", "DeliveryZoneId": "42"}},
            )
        if request.url.host == "webapi.prod.knl.nemlig.it":
            assert "content-type" not in {k.lower() for k in request.headers}
            assert request.url.params["query"] == "mælk"
            assert request.url.params["deliveryZoneId"] == "42"
            return httpx.Response(
                200,
                json={
                    "Products": {
                        "Products": [
                            {
                                "Id": 5001,
                                "Name": "Arla Øko Letmælk",
                                "Price": 15.95,
                                "UnitPrice": "15,95 kr./l",
                                "Labels": [{"Name": "Økologisk"}],
                            },
                            {
                                "Id": 5002,
                                "Name": "Konventionel Letmælk",
                                "Price": 12.5,
                                "UnitPrice": "12,50 kr./l",
                                "Labels": [],
                            },
                        ]
                    }
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    with make_client(handler) as n:
        hits = n.search("mælk", limit=5)
        assert len(hits) == 2
        assert hits[0].id == 5001
        assert hits[0].organic is True
        assert hits[1].organic is False

        # Second search should reuse cached bearer token and search params
        hits2 = n.search("mælk", limit=5)
        assert len(hits2) == 2

    assert calls.count("POST /webapi/login") == 1
    assert calls.count("GET /webapi/v2/AppSettings/Website") == 1


def test_login_refused_raises_nemlig_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/webapi/AntiForgery":
            return httpx.Response(200, json={"Value": "xsrf-1"})
        if request.url.path == "/webapi/Token":
            return httpx.Response(200, json={"access_token": "tok-1"})
        if request.url.path == "/webapi/login":
            return httpx.Response(200, json={"IsLoggedIn": False, "ErrorMessage": "Wrong password"})
        raise AssertionError(f"Unexpected {request.url}")

    with make_client(handler) as n, pytest.raises(NemligError, match="Wrong password"):
        n.basket()


def test_basket_add_remove_clear_and_errors() -> None:
    basket_state: dict[int, int] = {101: 2}
    posted: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/webapi/AntiForgery":
            return httpx.Response(200, json={"Value": "xsrf-2"})
        if request.url.path == "/webapi/Token":
            return httpx.Response(200, json="bearer-2")
        if request.url.path == "/webapi/login":
            return httpx.Response(200, json={"IsLoggedIn": True})
        if request.url.path == "/webapi/basket/GetBasket":
            return httpx.Response(
                200,
                json={
                    "Lines": [{"ProductId": pid, "Quantity": qty} for pid, qty in basket_state.items()],
                    "Total": 49.0,
                },
            )
        if request.url.path == "/webapi/basket/AddToBasket":
            payload = json.loads(request.content)
            posted.append(payload)
            pid, qty = payload["ProductId"], payload["Quantity"]
            if qty == 0:
                basket_state.pop(pid, None)
            else:
                basket_state[pid] = qty
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(500, text="boom")

    with make_client(handler) as n:
        n.add(101, 3)  # existing 2 + 3 = 5
        assert posted[-1] == {"ProductId": 101, "Quantity": 5}

        n.add(202, 1)
        assert posted[-1] == {"ProductId": 202, "Quantity": 1}

        removed_count = n.clear()
        assert removed_count == 2
        assert basket_state == {}

        # Expired token triggers re-login
        n._auth_at = time.time() - 999
        assert n.basket_lines() == []
