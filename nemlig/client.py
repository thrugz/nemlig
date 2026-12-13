from __future__ import annotations

import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

BASE = "https://www.nemlig.com"
SEARCH = "https://webapi.prod.knl.nemlig.it/searchgateway/api/search"

# The website sends these. Do not add Content-Type to GET requests: the search gateway then
# tries to read the empty body as JSON and fails.
HEADERS = {"Device-Size": "desktop", "Platform": "web", "Version": "11.201.0", "Accept": "application/json"}

TOKEN_TTL = 280  # seconds; the bearer token appears to expire after about 300
PARAMS_TTL = 1800  # search parameters (timestamp, timeslot, delivery zone)


class NemligError(RuntimeError):
    pass


@dataclass
class Product:
    id: int
    name: str
    price: float | None
    unit_price: str
    labels: list[str] = field(default_factory=list)

    @property
    def organic(self) -> bool:
        return any("kologisk" in label.lower() for label in self.labels) or "øko" in self.name.lower()


class Nemlig:
    """A nemlig.com customer. Pass the email and password you log in with."""

    def __init__(self, username: str, password: str, timeout: float = 30.0):
        if not isinstance(username, str) or not username.strip():
            raise ValueError("username must be non-empty")
        if not isinstance(password, str) or not password.strip():
            raise ValueError("password must be non-empty")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be a positive number")
        self._login_data = {"Username": username, "Password": password}
        self._http = httpx.Client(base_url=BASE, timeout=timeout, follow_redirects=True)
        self._bearer = ""
        self._xsrf = ""
        self._auth_at = 0.0
        self._params: dict[str, str] = {}
        self._params_at = 0.0

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Nemlig:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- http ----

    def _send(self, method: str, url: str, what: str, **kwargs: Any) -> httpx.Response:
        try:
            return self._http.request(method, url, **kwargs)
        except httpx.HTTPError as e:
            raise NemligError(f"{what}: {e}") from e

    def _request(self, method: str, url: str, what: str, **kwargs: Any) -> httpx.Response:
        r = self._send(method, url, what, headers=self._headers(), **kwargs)
        if r.status_code == 401:
            self._bearer = ""
            self._login()
            r = self._send(method, url, what, headers=self._headers(), **kwargs)
        _check(r, what)
        return r

    # ---- login ----

    def _login(self) -> None:
        """Three steps: an anti-forgery token, a bearer token, then the login itself."""
        r = self._send("GET", "/webapi/AntiForgery", "anti-forgery token", headers=HEADERS)
        _check(r, "anti-forgery token")
        # The token comes in the body ({"Header": "X-XSRF-TOKEN", "Value": ...}); older
        # versions sent it as a plain string or only as a cookie.
        body = _json(r)
        if isinstance(body, dict):
            raw_xsrf = body.get("Value") or body.get("antiForgeryToken")
            xsrf = raw_xsrf if isinstance(raw_xsrf, str) else ""
        elif isinstance(body, str):
            xsrf = body
        else:
            xsrf = ""
        xsrf = xsrf or self._http.cookies.get("XSRF-COOKIE-TOKEN") or r.headers.get("X-XSRF-TOKEN", "")
        if not xsrf:
            raise NemligError("login: no anti-forgery token")

        r = self._send("GET", "/webapi/Token", "bearer token", headers={**HEADERS, "X-XSRF-TOKEN": xsrf})
        _check(r, "bearer token")
        body = _json(r)
        if isinstance(body, str):
            bearer = body
        elif isinstance(body, dict):
            raw_bearer = body.get("access_token") or body.get("token")
            bearer = raw_bearer if isinstance(raw_bearer, str) else ""
        else:
            bearer = ""
        if not bearer:
            raise NemligError("login: no bearer token")

        r = self._send(
            "POST",
            "/webapi/login",
            "login",
            headers={**HEADERS, "X-XSRF-TOKEN": xsrf, "Authorization": f"Bearer {bearer}"},
            json=self._login_data,
        )
        body = None
        if r.text:
            try:
                body = r.json()
            except ValueError as e:
                if r.status_code < 400:
                    raise NemligError(f"{r.request.url.path}: not JSON") from e
        if isinstance(body, dict):
            error_message = body.get("ErrorMessage") or body.get("Message")
            error_code = body.get("ErrorCode")
            if r.status_code >= 400 or body.get("IsLoggedIn") is False:
                details: list[str] = []
                if error_message:
                    details.append(str(error_message))
                if error_code is not None:
                    details.append(f"ErrorCode {error_code}")
                if details:
                    raise NemligError(f"login refused: {', '.join(details)}")
                if body.get("IsLoggedIn") is False:
                    raise NemligError("login refused: unknown reason")
        _check(r, "login")
        if body is not None and not isinstance(body, dict):
            raise NemligError("login: unexpected response")
        self._bearer, self._xsrf, self._auth_at = bearer, xsrf, time.monotonic()

    def _headers(self) -> dict[str, str]:
        if not self._bearer or time.monotonic() - self._auth_at > TOKEN_TTL:
            self._login()
        return {
            **HEADERS,
            "Authorization": f"Bearer {self._bearer}",
            "X-XSRF-TOKEN": self._xsrf,
            "X-Correlation-Id": str(uuid.uuid4()),
        }

    # ---- search ----

    def _search_params(self) -> dict[str, str]:
        """Search needs the catalogue timestamp, your delivery timeslot and delivery zone."""
        if self._params and time.monotonic() - self._params_at < PARAMS_TTL:
            return self._params
        r = self._request("GET", "/webapi/v2/AppSettings/Website", "app settings")
        app_data = _json(r)
        app_settings = app_data if isinstance(app_data, dict) else {}
        timestamp = _param_str(app_settings, "CombinedProductsAndSitecoreTimestamp")

        r = self._request("GET", "/?GetAsJson=1", "page settings")
        page_data = _json(r)
        page = page_data if isinstance(page_data, dict) else {}
        raw_settings = page.get("Settings")
        settings = raw_settings if isinstance(raw_settings, dict) else page
        params = {
            "timestamp": timestamp,
            "timeslotUtc": _param_str(settings, "TimeslotUtc"),
            "deliveryZoneId": _param_str(settings, "DeliveryZoneId"),
        }
        if not all(params.values()):
            raise NemligError("search parameters missing from the page settings")
        self._params, self._params_at = params, time.monotonic()
        return params

    def search(self, query: str, limit: int = 10) -> list[Product]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("limit must be a positive integer")
        r = self._request(
            "GET",
            SEARCH,
            f"search {query!r}",
            params={"query": query, "take": str(limit), **self._search_params()},
        )
        data = _json(r)
        if not isinstance(data, dict):
            return []
        raw = data.get("Products")
        if raw is None:
            raw = data.get("products")
        if isinstance(raw, dict):
            items = raw.get("Products")
            if items is None:
                items = raw.get("products")
        else:
            items = raw
        if not isinstance(items, list):
            return []
        return [_product(p) for p in items if isinstance(p, dict) and _product_id(p) is not None]

    # ---- basket ----

    def basket(self) -> dict[str, Any]:
        """The basket as nemlig returns it. `Lines` holds the items, `Total` the sum."""
        r = self._request("GET", "/webapi/basket/GetBasket", "basket")
        data = _json(r)
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise NemligError("basket: unexpected response")
        return data

    def basket_lines(self) -> list[dict[str, Any]]:
        b = self.basket()
        lines = b.get("Lines")
        if lines is None:
            lines = b.get("lines")
        if not isinstance(lines, list):
            return []
        return [line for line in lines if isinstance(line, dict)]

    def set_quantity(self, product_id: int, quantity: int) -> None:
        """Set how many of a product the basket holds. 0 removes it."""
        pid = _validate_product_id(product_id)
        qty = _validate_quantity(quantity)
        self._request(
            "POST",
            "/webapi/basket/AddToBasket",
            f"set quantity of {pid}",
            json={"ProductId": pid, "Quantity": qty},
        )

    def add(self, product_id: int, quantity: int = 1) -> None:
        """Add to what the basket already holds."""
        pid = _validate_product_id(product_id)
        qty = _validate_quantity(quantity)
        have = next((_qty(line) for line in self.basket_lines() if _pid(line) == pid), 0)
        self.set_quantity(pid, have + qty)

    def remove(self, product_id: int) -> None:
        self.set_quantity(product_id, 0)

    def clear(self) -> int:
        """Empty the basket. Returns how many product lines were removed."""
        removed = 0
        for line in self.basket_lines():
            pid = _pid(line)
            if pid is not None:
                self.remove(pid)
                removed += 1
        return removed


def _validate_product_id(product_id: int) -> int:
    if isinstance(product_id, bool) or not isinstance(product_id, int) or product_id <= 0:
        raise ValueError("product_id must be a positive integer")
    return product_id


def _validate_quantity(quantity: int) -> int:
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
        raise ValueError("quantity must be a non-negative integer")
    return quantity


def _param_str(mapping: dict[str, Any], key: str) -> str:
    value = mapping.get(key)
    return "" if value is None else str(value)


def _check(r: httpx.Response, what: str) -> None:
    if r.status_code >= 400:
        raise NemligError(f"{what}: HTTP {r.status_code}")


def _json(r: httpx.Response) -> Any:
    try:
        return r.json() if r.text else None
    except ValueError as e:
        raise NemligError(f"{r.request.url.path}: not JSON") from e


def _pid(line: dict[str, Any]) -> int | None:
    for key in ("ProductId", "productId", "Id"):
        raw = line.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            pid = int(raw)
        except (TypeError, ValueError):
            continue
        if pid > 0:
            return pid
    return None


def _product_id(p: dict[str, Any]) -> int | None:
    for key in ("Id", "ProductId", "productId"):
        raw = p.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            pid = int(raw)
        except (TypeError, ValueError):
            continue
        if pid > 0:
            return pid
    return None


def _qty(line: dict[str, Any]) -> int:
    for key in ("Quantity", "quantity"):
        raw = line.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            continue
    return 0


def _product(p: dict[str, Any]) -> Product:
    labels = []
    raw_labels = p.get("Labels")
    if isinstance(raw_labels, list):
        for label in raw_labels:
            name = label.get("Name") if isinstance(label, dict) else label
            if name:
                labels.append(str(name))
    price = p.get("Price")
    pid = _product_id(p)
    if pid is None:
        raise NemligError("product missing valid id")
    return Product(
        id=pid,
        name=str(p.get("Name") or ""),
        price=float(price) if isinstance(price, (int, float)) and not isinstance(price, bool) else None,
        unit_price=str(p.get("UnitPrice") or ""),
        labels=labels,
    )
