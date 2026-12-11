"""无状态付款链接接口：POST /api/checkout-link。"""

from __future__ import annotations

import json
import os
from decimal import Decimal

os.environ["GSS_USE_FAKE"] = "1"

from fastapi.testclient import TestClient

from gss_api.main import create_app
from gss_api.routers import checkout_link as checkout_link_router
from gss_api.store import store
from gss_checkout.adapter import UpstreamCheckoutAdapter
from gss_contracts import BillingMode, CheckoutRequest, CheckoutResult, Plan
from gss_core.chatgpt import ChatGPTClient, CheckoutSession


def test_checkout_link_basic_without_refresh() -> None:
    store.clear()
    client = TestClient(create_app())

    res = client.post(
        "/api/checkout-link",
        json={
            "session": '{"accessToken":"fake-access-token"}',
            "country": "us",
            "plan": "plus",
        },
    )
    assert res.status_code == 200, res.text
    assert res.headers.get("cache-control") == "no-store"
    body = res.json()
    assert body["checkout_url"].startswith("https://chatgpt.com/checkout/")
    assert body["plan"] == "plus"
    assert body["country"] == "US"
    assert body["currency"] == "USD"
    assert body["amount"] == "20.00"
    assert body["session_refreshed"] is False
    assert body["new_session"] is None
    assert store.orders == {}


def test_checkout_link_accepts_dict_session_and_billing_country_alias() -> None:
    store.clear()
    client = TestClient(create_app())

    res = client.post(
        "/api/checkout-link",
        json={
            "session": {"accessToken": "fake-access-token"},
            "billing_country": "JP",
            "plan": "go",
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["country"] == "JP"
    assert body["plan"] == "go"
    assert body["session_refreshed"] is False
    assert body["new_session"] is None


def test_checkout_link_returns_new_session_when_refreshed(monkeypatch=None) -> None:
    store.clear()
    refreshed_json = json.dumps({
        "accessToken": "fresh-access-token",
        "sessionToken": "fresh-session-token",
        "deviceId": "dev-1",
        "sessionId": "sid-1",
        "cookies": {"__Secure-next-auth.session-token": "fresh-session-token"},
        "fingerprint": {},
    })

    class _Pipeline:
        async def create_checkout(self, **kwargs):
            return CheckoutResult(
                checkout_url="https://chatgpt.com/checkout/openai_llc/oaics_live_123",
                plan=kwargs["plan"],
                currency="USD",
                amount=Decimal("20.00"),
                checkout_session_id="oaics_live_123",
                checkout_kind="custom",
                refreshed_session=refreshed_json,
                session_refreshed=True,
            )

    orig_build = checkout_link_router.build_pipeline
    checkout_link_router.build_pipeline = lambda: _Pipeline()
    try:
        client = TestClient(create_app())
        res = client.post(
            "/api/checkout-link",
            json={
                "session": '{"accessToken":"old-access-token","sessionToken":"old-session-token"}',
                "country": "US",
                "plan": "plus",
            },
        )
        assert res.status_code == 200, res.text
        assert res.headers.get("cache-control") == "no-store"
        body = res.json()
        assert body["checkout_url"] == "https://chatgpt.com/checkout/openai_llc/oaics_live_123"
        assert body["checkout_session_id"] == "oaics_live_123"
        assert body["session_refreshed"] is True
        assert isinstance(body["new_session"], dict)
        assert body["new_session"] == json.loads(refreshed_json)
        assert body["new_session"]["accessToken"] == "fresh-access-token"
        assert body["new_session"]["sessionToken"] == "fresh-session-token"
    finally:
        checkout_link_router.build_pipeline = orig_build


def test_checkout_link_returns_new_session_on_session_token_exchange() -> None:
    store.clear()
    jwe_token = "eyJhbGciOiJkaXIiLCJlbmMiOiJBMjU2R0NNIn0..iv.ciphertext.tag"

    class _FakeClient:
        def __init__(self) -> None:
            self.access_token = ""
            self.session_token = jwe_token
            self.device_id = "dev-ex"
            self.oai_session_id = "sid-ex"
            self.extra_cookies = {"__Secure-next-auth.session-token": "rotated-jwe"}
            self.browser_identity = {}

        def apply_region_defaults(self, country: str) -> None:
            pass

        def preflight_browser(self) -> dict:
            return {}

        def refresh_session(self) -> bool:
            self.access_token = "exchanged-access-token"
            self.session_token = "rotated-jwe"
            return True

        def export_session(self) -> str:
            return json.dumps({
                "accessToken": self.access_token,
                "sessionToken": self.session_token,
                "deviceId": self.device_id,
                "sessionId": self.oai_session_id,
                "cookies": self.extra_cookies,
                "fingerprint": self.browser_identity,
            })

        def close(self) -> None:
            pass

    orig_from_raw = ChatGPTClient.from_raw_session
    ChatGPTClient.from_raw_session = staticmethod(lambda raw, proxy=None: _FakeClient())  # type: ignore[assignment]
    try:
        client = TestClient(create_app())
        res = client.post(
            "/api/checkout-link",
            json={
                "session": jwe_token,
                "country": "US",
                "plan": "plus",
            },
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["session_refreshed"] is True
        assert isinstance(body["new_session"], dict)
        assert body["new_session"]["accessToken"] == "exchanged-access-token"
        assert body["new_session"]["sessionToken"] == "rotated-jwe"
    finally:
        ChatGPTClient.from_raw_session = orig_from_raw  # type: ignore[assignment]


def test_checkout_link_validation_errors() -> None:
    client = TestClient(create_app())

    bad_plan = client.post(
        "/api/checkout-link",
        json={"session": '{"accessToken":"tok"}', "country": "US", "plan": "enterprise"},
    )
    assert bad_plan.status_code == 400

    bad_country = client.post(
        "/api/checkout-link",
        json={"session": '{"accessToken":"tok"}', "country": "XX", "plan": "plus"},
    )
    assert bad_country.status_code == 400

    bad_session = client.post(
        "/api/checkout-link",
        json={"session": "{}", "country": "US", "plan": "plus"},
    )
    assert bad_session.status_code == 401

    bad_team_seats = client.post(
        "/api/checkout-link",
        json={"session": '{"accessToken":"tok"}', "country": "US", "plan": "team", "seat_quantity": 3},
    )
    assert bad_team_seats.status_code == 400


def test_chatgpt_client_and_adapter_propagate_session_refreshed() -> None:
    class _Resp:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict:
            return self._payload

    class _Http:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.headers: dict = {}
            self.cookies: dict = {}
            self._status = status_code
            self._payload = payload

        def get(self, url: str, **kwargs):
            return _Resp(self._status, self._payload)

    c_fail = ChatGPTClient.from_raw_session('{"accessToken":"a.b.c","sessionToken":"st"}')
    c_fail._http = _Http(500, {})
    assert c_fail.refresh_session() is False
    assert c_fail.session_refreshed is False

    c_ok = ChatGPTClient.from_raw_session('{"accessToken":"a.b.c","sessionToken":"st"}')
    c_ok._http = _Http(200, {"accessToken": "new.b.c"})
    assert c_ok.refresh_session() is True
    assert c_ok.session_refreshed is True

    req = CheckoutRequest(
        session='{"accessToken":"a.b.c"}',
        plan=Plan.PLUS,
        billing_country="US",
        billing_mode=BillingMode.STANDARD,
    )
    created_refreshed = CheckoutSession(
        checkout_session_id="oaics_1",
        publishable_key="pk_live_1",
        account_id="acct-1",
        checkout_url="https://chatgpt.com/checkout/openai_llc/oaics_1",
        currency="USD",
        amount=Decimal("20.00"),
        refreshed_session='{"accessToken":"new.b.c"}',
        session_refreshed=True,
    )
    result = UpstreamCheckoutAdapter._result(req, created_refreshed, None)
    assert result.session_refreshed is True
    assert result.refreshed_session == '{"accessToken":"new.b.c"}'

    created_not_refreshed = CheckoutSession(
        checkout_session_id="oaics_2",
        publishable_key="pk_live_1",
        account_id="acct-1",
        checkout_url="https://chatgpt.com/checkout/openai_llc/oaics_2",
        currency="USD",
        amount=Decimal("20.00"),
        refreshed_session='{"accessToken":"a.b.c"}',
        session_refreshed=False,
    )
    result2 = UpstreamCheckoutAdapter._result(req, created_not_refreshed, None)
    assert result2.session_refreshed is False
