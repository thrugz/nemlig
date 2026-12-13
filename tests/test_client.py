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

        # Expired token triggers re-login (using monotonic clock)
        n._auth_at = time.monotonic() - 999
        assert n.basket_lines() == []


def _login_ok(request: httpx.Request, token: str = "tok-1") -> httpx.Response | None:
    if request.url.path == "/webapi/AntiForgery":
        return httpx.Response(200, json={"Value": "xsrf-1"})
    if request.url.path == "/webapi/Token":
        return httpx.Response(200, json=token)
    if request.url.path == "/webapi/login":
        return httpx.Response(200, json={"IsLoggedIn": True})
    return None


@pytest.mark.parametrize(
    ("app_settings", "page_settings"),
    [
        ({"CombinedProductsAndSitecoreTimestamp": None}, {"Settings": {"TimeslotUtc": "t", "DeliveryZoneId": "1"}}),
        ({"CombinedProductsAndSitecoreTimestamp": "ts"}, {"Settings": None}),
        ({"CombinedProductsAndSitecoreTimestamp": "ts"}, {"Settings": {"TimeslotUtc": None, "DeliveryZoneId": "1"}}),
        ({"CombinedProductsAndSitecoreTimestamp": "ts"}, {"Settings": {"TimeslotUtc": "t", "DeliveryZoneId": None}}),
    ],
)
def test_search_params_rejects_null_values_without_caching(
    app_settings: dict,
    page_settings: dict,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if resp := _login_ok(request):
            return resp
        if request.url.path == "/webapi/v2/AppSettings/Website":
            return httpx.Response(200, json=app_settings)
        if request.url.path == "/" and request.url.params.get("GetAsJson") == "1":
            return httpx.Response(200, json=page_settings)
        raise AssertionError(f"Unexpected {request.url}")

    with make_client(handler) as n:
        with pytest.raises(NemligError, match="search parameters missing"):
            n.search("mælk")
        assert n._params == {}


def test_login_http_400_surfaces_error_message_and_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/webapi/AntiForgery":
            return httpx.Response(200, json={"Value": "xsrf-1"})
        if request.url.path == "/webapi/Token":
            return httpx.Response(200, json="tok-1")
        if request.url.path == "/webapi/login":
            return httpx.Response(
                400,
                json={"ErrorCode": 4, "ErrorMessage": "Wrong username or password"},
            )
        raise AssertionError(f"Unexpected {request.url}")

    with make_client(handler) as n, pytest.raises(NemligError, match=r"Wrong username or password.*ErrorCode 4"):
        n.basket()


def test_login_http_400_error_code_only() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/webapi/AntiForgery":
            return httpx.Response(200, json={"Value": "xsrf-1"})
        if request.url.path == "/webapi/Token":
            return httpx.Response(200, json="tok-1")
        if request.url.path == "/webapi/login":
            return httpx.Response(400, json={"ErrorCode": 4})
        raise AssertionError(f"Unexpected {request.url}")

    with make_client(handler) as n, pytest.raises(NemligError, match="ErrorCode 4"):
        n.basket()


@pytest.mark.parametrize(
    ("step", "payload", "status"),
    [
        ("/webapi/AntiForgery", [1, 2, 3], 200),
        ("/webapi/Token", ["not", "a", "dict"], 200),
        ("/webapi/Token", 12345, 200),
        ("/webapi/login", ["unexpected"], 200),
        ("/webapi/login", ["bad"], 400),
    ],
)
def test_login_handles_non_dict_json_gracefully(step: str, payload: object, status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == step:
            return httpx.Response(status, json=payload)
        if request.url.path == "/webapi/AntiForgery":
            return httpx.Response(200, json={"Value": "xsrf-1"})
        if request.url.path == "/webapi/Token":
            return httpx.Response(200, json="tok-1")
        if request.url.path == "/webapi/login":
            return httpx.Response(200, json={"IsLoggedIn": True})
        raise AssertionError(f"Unexpected {request.url}")

    with make_client(handler) as n, pytest.raises(NemligError):
        n.basket()


def test_basket_null_lines_and_non_product_lines() -> None:
    removed_ids: list[int] = []
    added_payloads: list[dict] = []
    basket_response: dict = {"Lines": None}

    def handler(request: httpx.Request) -> httpx.Response:
        if resp := _login_ok(request):
            return resp
        if request.url.path == "/webapi/basket/GetBasket":
            return httpx.Response(200, json=basket_response)
        if request.url.path == "/webapi/basket/AddToBasket":
            payload = json.loads(request.content)
            added_payloads.append(payload)
            if payload["Quantity"] == 0:
                removed_ids.append(payload["ProductId"])
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"Unexpected {request.url}")

    with make_client(handler) as n:
        assert n.basket_lines() == []

        basket_response = {
            "Lines": [
                {"ProductId": None, "Name": "Levering"},
                {"Name": "Posegebyr"},
                {"ProductId": "pant-fee", "Id": "pant", "Name": "Pant"},
                {"ProductId": 0, "Name": "Rabat"},
                {"ProductId": 101, "Quantity": 2},
                {"ProductId": "202", "Quantity": 1},
            ]
        }
        n.add(101, 1)
        assert added_payloads[-1] == {"ProductId": 101, "Quantity": 3}

        count = n.clear()
        assert count == 2
        assert removed_ids == [101, 202]


@pytest.mark.parametrize(
    "search_body",
    [
        {"Products": None},
        {"Products": {"Products": None}},
        {"products": None},
    ],
)
def test_search_handles_null_products(search_body: dict) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if resp := _login_ok(request):
            return resp
        if request.url.path == "/webapi/v2/AppSettings/Website":
            return httpx.Response(200, json={"CombinedProductsAndSitecoreTimestamp": "ts-1"})
        if request.url.path == "/" and request.url.params.get("GetAsJson") == "1":
            return httpx.Response(200, json={"Settings": {"TimeslotUtc": "slot-1", "DeliveryZoneId": "42"}})
        if request.url.host == "webapi.prod.knl.nemlig.it":
            return httpx.Response(200, json=search_body)
        raise AssertionError(f"Unexpected {request.url}")

    with make_client(handler) as n:
        assert n.search("mælk") == []


def test_search_rejects_bool_prices() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if resp := _login_ok(request):
            return resp
        if request.url.path == "/webapi/v2/AppSettings/Website":
            return httpx.Response(200, json={"CombinedProductsAndSitecoreTimestamp": "ts-1"})
        if request.url.path == "/" and request.url.params.get("GetAsJson") == "1":
            return httpx.Response(200, json={"Settings": {"TimeslotUtc": "slot-1", "DeliveryZoneId": "42"}})
        if request.url.host == "webapi.prod.knl.nemlig.it":
            return httpx.Response(
                200,
                json={
                    "Products": [
                        {"Id": 1, "Name": "Bool True", "Price": True},
                        {"Id": 2, "Name": "Bool False", "Price": False},
                        {"Id": 3, "Name": "Zero Price", "Price": 0},
                        {"Id": 4, "Name": "Float Price", "Price": 19.95},
                    ]
                },
            )
        raise AssertionError(f"Unexpected {request.url}")

    with make_client(handler) as n:
        hits = n.search("test")
        assert [p.price for p in hits] == [None, None, 0.0, 19.95]


def test_input_validation() -> None:
    for bad_user, bad_pass, bad_timeout in [
        ("", "secret", 30.0),
        ("   ", "secret", 30.0),
        ("user@example.dk", "", 30.0),
        ("user@example.dk", "   ", 30.0),
        ("user@example.dk", "secret", 0),
        ("user@example.dk", "secret", -5.0),
        ("user@example.dk", "secret", float("nan")),
        ("user@example.dk", "secret", float("inf")),
        ("user@example.dk", "secret", True),
    ]:
        with pytest.raises(ValueError):
            Nemlig(bad_user, bad_pass, timeout=bad_timeout)  # type: ignore[arg-type]

    def fail_on_http(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Should not make HTTP request: {request.url}")

    with make_client(fail_on_http) as n:
        with pytest.raises(ValueError):
            n.search("mælk", limit=0)
        with pytest.raises(ValueError):
            n.search("mælk", limit=-1)
        with pytest.raises(ValueError):
            n.search("mælk", limit=True)
        with pytest.raises(ValueError):
            n.set_quantity(0, 1)
        with pytest.raises(ValueError):
            n.set_quantity(-10, 1)
        with pytest.raises(ValueError):
            n.set_quantity(True, 1)
        with pytest.raises(ValueError):
            n.set_quantity(101, -1)
        with pytest.raises(ValueError):
            n.set_quantity(101, False)
        with pytest.raises(ValueError):
            n.add(0, 1)
        with pytest.raises(ValueError):
            n.add(101, -2)
        with pytest.raises(ValueError):
            n.remove(0)


def test_httpx_errors_wrapped_in_nemlig_error() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    with make_client(timeout_handler) as n, pytest.raises(NemligError, match="timed out"):
        n.basket()

    def network_handler(request: httpx.Request) -> httpx.Response:
        if resp := _login_ok(request):
            return resp
        raise httpx.ConnectError("network down", request=request)

    with make_client(network_handler) as n, pytest.raises(NemligError, match="network down"):
        n.basket()


def test_monotonic_clock_used_for_ttls(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    login_calls = 0
    settings_calls = 0

    monkeypatch.setattr("nemlig.client.time.monotonic", lambda: now[0])

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal login_calls, settings_calls
        if request.url.path == "/webapi/AntiForgery":
            return httpx.Response(200, json={"Value": "xsrf-1"})
        if request.url.path == "/webapi/Token":
            return httpx.Response(200, json=f"tok-{login_calls + 1}")
        if request.url.path == "/webapi/login":
            login_calls += 1
            return httpx.Response(200, json={"IsLoggedIn": True})
        if request.url.path == "/webapi/v2/AppSettings/Website":
            settings_calls += 1
            return httpx.Response(200, json={"CombinedProductsAndSitecoreTimestamp": "ts-1"})
        if request.url.path == "/" and request.url.params.get("GetAsJson") == "1":
            return httpx.Response(200, json={"Settings": {"TimeslotUtc": "slot-1", "DeliveryZoneId": "42"}})
        if request.url.host == "webapi.prod.knl.nemlig.it":
            return httpx.Response(200, json={"Products": []})
        raise AssertionError(f"Unexpected {request.url}")

    with make_client(handler) as n:
        n.search("mælk")
        assert login_calls == 1
        assert settings_calls == 1

        # Advance past TOKEN_TTL (280s) but under PARAMS_TTL (1800s)
        now[0] += 300.0
        n.search("mælk")
        assert login_calls == 2
        assert settings_calls == 1

        # Advance past PARAMS_TTL (1800s)
        now[0] += 1900.0
        n.search("mælk")
        assert login_calls == 3
        assert settings_calls == 2


def test_authenticated_401_retries_once_with_fresh_login() -> None:
    login_count = 0
    basket_auths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal login_count
        if request.url.path == "/webapi/AntiForgery":
            return httpx.Response(200, json={"Value": f"xsrf-{login_count + 1}"})
        if request.url.path == "/webapi/Token":
            return httpx.Response(200, json=f"tok-{login_count + 1}")
        if request.url.path == "/webapi/login":
            login_count += 1
            return httpx.Response(200, json={"IsLoggedIn": True})
        if request.url.path == "/webapi/basket/GetBasket":
            auth = request.headers["Authorization"]
            basket_auths.append(auth)
            if auth == "Bearer tok-1":
                return httpx.Response(401, text="expired")
            return httpx.Response(200, json={"Lines": []})
        raise AssertionError(f"Unexpected {request.url}")

    with make_client(handler) as n:
        assert n.basket_lines() == []

    assert login_count == 2
    assert basket_auths == ["Bearer tok-1", "Bearer tok-2"]


def test_authenticated_401_only_retries_once() -> None:
    login_count = 0
    basket_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal login_count, basket_calls
        if request.url.path == "/webapi/AntiForgery":
            return httpx.Response(200, json={"Value": "xsrf"})
        if request.url.path == "/webapi/Token":
            return httpx.Response(200, json=f"tok-{login_count + 1}")
        if request.url.path == "/webapi/login":
            login_count += 1
            return httpx.Response(200, json={"IsLoggedIn": True})
        if request.url.path == "/webapi/basket/GetBasket":
            basket_calls += 1
            return httpx.Response(401, text="still unauthorized")
        raise AssertionError(f"Unexpected {request.url}")

    with make_client(handler) as n, pytest.raises(NemligError, match="HTTP 401"):
        n.basket()

    assert login_count == 2
    assert basket_calls == 2
