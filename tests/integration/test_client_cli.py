"""client.py SDK 与 CLI 端到端测试（不依赖外网，直连 FastAPI TestClient）。"""

from __future__ import annotations

import json
import os
import tempfile
from decimal import Decimal
from pathlib import Path

os.environ["GSS_USE_FAKE"] = "1"

from fastapi.testclient import TestClient

import client as studio_client_mod
from client import StudioAPIError, StudioClient
from gss_api.main import create_app
from gss_api.routers import checkout_link as checkout_link_router
from gss_api.store import store
from gss_contracts import CheckoutResult


def test_sdk_health_and_checkout_link_without_refresh() -> None:
    store.clear()
    app_client = TestClient(create_app())
    sdk = StudioClient(http_client=app_client)

    health = sdk.health()
    assert health["status"] == "ok"

    res = sdk.checkout_link(
        session={"accessToken": "fake-token"},
        country="US",
        plan="plus",
    )
    assert res["checkout_url"].startswith("https://chatgpt.com/checkout/")
    assert res["plan"] == "plus"
    assert res["country"] == "US"
    assert res["session_refreshed"] is False
    assert res["new_session"] is None


def test_sdk_raises_structured_error_on_400_and_401() -> None:
    app_client = TestClient(create_app())
    sdk = StudioClient(http_client=app_client)

    try:
        sdk.checkout_link(session="{}", country="US", plan="plus")
        raise AssertionError("expected StudioAPIError for 401")
    except StudioAPIError as exc:
        assert exc.status_code == 401
        assert exc.code == "invalid_session"

    try:
        sdk.checkout_link(session={"accessToken": "tok"}, country="XX", plan="plus")
        raise AssertionError("expected StudioAPIError for 400")
    except StudioAPIError as exc:
        assert exc.status_code == 400


def test_cli_output_file_and_save_session_when_refreshed() -> None:
    store.clear()
    refreshed_obj = {
        "accessToken": "fresh-at",
        "sessionToken": "fresh-st",
        "deviceId": "dev-cli",
        "sessionId": "sid-cli",
        "cookies": {"__Secure-next-auth.session-token": "fresh-st"},
        "fingerprint": {},
    }

    class _Pipeline:
        async def create_checkout(self, **kwargs):
            return CheckoutResult(
                checkout_url="https://chatgpt.com/checkout/openai_llc/oaics_cli_1",
                plan=kwargs["plan"],
                currency="USD",
                amount=Decimal("20.00"),
                checkout_session_id="oaics_cli_1",
                checkout_kind="custom",
                refreshed_session=json.dumps(refreshed_obj),
                session_refreshed=True,
            )

    orig_build = checkout_link_router.build_pipeline
    checkout_link_router.build_pipeline = lambda: _Pipeline()
    try:
        app_client = TestClient(create_app())
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            session_in = tmp / "in_session.json"
            out_file = tmp / "nested" / "result.json"
            saved_session = tmp / "updated_session.json"
            session_in.write_text(json.dumps({"accessToken": "old-at", "sessionToken": "old-st"}), encoding="utf-8")

            rc = studio_client_mod.main(
                [
                    "checkout-link",
                    "--session-file",
                    str(session_in),
                    "--country",
                    "US",
                    "--plan",
                    "plus",
                    "-o",
                    str(out_file),
                    "--save-session",
                    str(saved_session),
                ],
                http_client=app_client,
            )
            assert rc == 0
            assert out_file.is_file()
            out_data = json.loads(out_file.read_text(encoding="utf-8"))
            assert out_data["checkout_url"] == "https://chatgpt.com/checkout/openai_llc/oaics_cli_1"
            assert out_data["session_refreshed"] is True
            assert out_data["new_session"] == refreshed_obj

            assert saved_session.is_file()
            assert json.loads(saved_session.read_text(encoding="utf-8")) == refreshed_obj
    finally:
        checkout_link_router.build_pipeline = orig_build


def test_cli_save_session_not_written_when_not_refreshed() -> None:
    store.clear()
    app_client = TestClient(create_app())
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        out_file = tmp / "out.json"
        saved_session = tmp / "should_not_exist.json"

        rc = studio_client_mod.main(
            [
                "-o",
                str(out_file),
                "checkout-link",
                "--session",
                '{"accessToken":"fake-token"}',
                "--country",
                "JP",
                "--plan",
                "go",
                "--save-session",
                str(saved_session),
            ],
            http_client=app_client,
        )
        assert rc == 0
        out_data = json.loads(out_file.read_text(encoding="utf-8"))
        assert out_data["session_refreshed"] is False
        assert out_data["new_session"] is None
        assert not saved_session.exists()


def test_cli_callback_mode_returns_202_payload() -> None:
    import threading

    store.clear()
    done = threading.Event()
    captured: list[dict] = []

    async def _fake_post(url: str, payload: dict, headers: dict) -> int:
        captured.append({"url": url, "payload": payload, "headers": headers})
        done.set()
        return 200

    orig_post = checkout_link_router._post_callback
    checkout_link_router._post_callback = _fake_post
    try:
        with TestClient(create_app()) as app_client:
            with tempfile.TemporaryDirectory() as tmpdir:
                out_file = Path(tmpdir) / "accepted.json"
                rc = studio_client_mod.main(
                    [
                        "checkout-link",
                        "--session",
                        '{"accessToken":"fake-token"}',
                        "--country",
                        "US",
                        "--plan",
                        "plus",
                        "--callback-url",
                        "https://worker.example.com/cb",
                        "--callback-header",
                        "X-Secret=abc",
                        "--callback-metadata",
                        '{"biz_id":"b-1"}',
                        "-o",
                        str(out_file),
                    ],
                    http_client=app_client,
                )
                assert rc == 0
                accepted = json.loads(out_file.read_text(encoding="utf-8"))
                assert accepted["status"] == "pending"
                assert accepted["job_id"]
                assert accepted["callback_url"] == "https://worker.example.com/cb"

                assert done.wait(timeout=5.0), "callback not delivered"
                assert captured[0]["headers"]["X-Secret"] == "abc"
                assert captured[0]["payload"]["status"] == "succeeded"
                assert captured[0]["payload"]["metadata"] == {"biz_id": "b-1"}
    finally:
        checkout_link_router._post_callback = orig_post


def test_cli_e2e_encrypted_checkout_service_with_local_callback() -> None:
    from gss_api.routers import checkout_service as cs_router

    store.clear()
    cs_router._reset_runtime_state()
    test_key = "ab" * 32
    orig_key = os.environ.get("CHECKOUT_SERVICE_KEY")
    os.environ["CHECKOUT_SERVICE_KEY"] = test_key

    refreshed_obj = {
        "accessToken": "fresh-e2e-at",
        "sessionToken": "fresh-e2e-st",
        "deviceId": "dev-e2e",
        "sessionId": "sid-e2e",
        "cookies": {"__Secure-next-auth.session-token": "fresh-e2e-st"},
        "fingerprint": {},
    }

    class _Pipeline:
        async def create_checkout(self, **kwargs):
            return CheckoutResult(
                checkout_url="https://chatgpt.com/checkout/openai_llc/oaics_e2e_test_1",
                plan=kwargs["plan"],
                currency="USD",
                amount=Decimal("20.00"),
                checkout_session_id="oaics_e2e_test_1",
                checkout_kind="custom",
                refreshed_session=json.dumps(refreshed_obj),
                session_refreshed=True,
            )

    orig_build = checkout_link_router.build_pipeline
    checkout_link_router.build_pipeline = lambda: _Pipeline()
    try:
        with TestClient(create_app()) as app_client:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp = Path(tmpdir)
                session_in = tmp / "in_session.json"
                out_file = tmp / "e2e_result.json"
                saved_session = tmp / "e2e_session.json"
                orig_session = {
                    "user": {"email": "e2e@example.test"},
                    "account": {"id": "acct-e2e"},
                    "accessToken": "old-at",
                    "sessionToken": "old-st",
                }
                session_in.write_text(json.dumps(orig_session), encoding="utf-8")

                rc = studio_client_mod.main(
                    [
                        "e2e",
                        "--session-file",
                        str(session_in),
                        "--country",
                        "US",
                        "--card-type",
                        "gpt_plus",
                        "--key",
                        test_key,
                        "--wait-timeout",
                        "10",
                        "-o",
                        str(out_file),
                        "--save-session",
                        str(saved_session),
                    ],
                    http_client=app_client,
                )
                assert rc == 0
                assert out_file.is_file()
                summary = json.loads(out_file.read_text(encoding="utf-8"))
                assert summary["ok"] is True
                assert summary["checkoutUrl"] == "https://chatgpt.com/checkout/openai_llc/oaics_e2e_test_1"
                assert summary["sessionRefreshed"] is True
                assert summary["session"]["accessToken"] == "fresh-e2e-at"
                assert summary["session"]["user"] == {"email": "e2e@example.test"}
                assert saved_session.is_file()
                assert json.loads(saved_session.read_text(encoding="utf-8"))["accessToken"] == "fresh-e2e-at"
    finally:
        checkout_link_router.build_pipeline = orig_build
        cs_router._reset_runtime_state()
        if orig_key is None:
            os.environ.pop("CHECKOUT_SERVICE_KEY", None)
        else:
            os.environ["CHECKOUT_SERVICE_KEY"] = orig_key
