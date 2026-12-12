"""BACK-1514 结账链接服务接口（POST /checkout、GET /health）与 AES-256-GCM 跨语言互通测试。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from gss_api.main import create_app
from gss_api.routers import checkout_service as cs_router
from gss_api.routers.checkout_link import CheckoutLinkResponse
from gss_contracts import Plan
from gss_contracts.errors import DomainError, ErrorCode
from gss_core.checkout_crypto import decrypt_json, encrypt_json, generate_key_hex

TEST_KEY = "55" * 32
WIN_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
REPO_ROOT = Path(__file__).resolve().parents[2]
NODE_CRYPTO_JS = REPO_ROOT / "vendor" / "recharge" / "executor-mac" / "redeem-agent" / "lib" / "crypto.js"


def _sample_session(extra: Dict[str, Any] | None = None) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "user": {"email": "buyer@example.test", "id": "user-1"},
        "account": {"id": "acct-1", "planType": "free"},
        "accessToken": "eyJhbGciOiJub25lIn0.eyJleHAiOjIwOTk5OTk5OTl9.sig",
        "sessionToken": "sess-token-initial",
        "expires": "2026-12-31T00:00:00.000Z",
        "statsigContext": {"userAgent": WIN_UA},
    }
    if extra:
        base.update(extra)
    return base


def _make_envelope(
    req_overrides: Dict[str, Any] | None = None,
    *,
    ts: int | None = None,
    nonce: str | None = None,
) -> Dict[str, Any]:
    now_ms = int(time.time() * 1000)
    req: Dict[str, Any] = {
        "requestId": f"cks_{uuid.uuid4().hex}",
        "taskId": f"tsk_{uuid.uuid4().hex[:12]}",
        "cardType": "gpt_plus",
        "planName": "chatgptplusplan",
        "country": "PH",
        "currency": "PHP",
        "session": _sample_session(),
        "callbackUrl": "https://redeem.invalid/api/checkout-service/callback",
        "deadline": now_ms + 180_000,
    }
    if req_overrides:
        req.update(req_overrides)
    return {
        "ts": now_ms if ts is None else ts,
        "nonce": str(uuid.uuid4()) if nonce is None else nonce,
        "request": req,
    }


def _post_encrypted(client: TestClient, envelope: Dict[str, Any], key: str = TEST_KEY):
    body = encrypt_json(envelope, key)
    return client.post("/checkout", content=body, headers={"Content-Type": "text/plain"})


def _wait_background_tasks(timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while cs_router._background_tasks and time.monotonic() < deadline:
        time.sleep(0.01)


def _reset() -> None:
    cs_router._reset_runtime_state()


def test_crypto_interop_with_node_redeem_agent() -> None:
    assert NODE_CRYPTO_JS.is_file(), f"Missing {NODE_CRYPTO_JS}"
    key = generate_key_hex()
    payload = {"ts": 1797000000000, "nonce": "n-1", "msg": "你好 AES-GCM 🚀"}
    py_ct = encrypt_json(payload, key)

    js = (
        f"import {{ decryptJson, encryptJson }} from {json.dumps(NODE_CRYPTO_JS.as_uri())};"
        "const [key, ct] = process.argv.slice(1);"
        "const obj = decryptJson(ct, key);"
        "const back = encryptJson({ echo: obj, from: 'node' }, key);"
        "process.stdout.write(JSON.stringify({ obj, back }));"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js, key, py_ct],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr}"
    out = json.loads(proc.stdout)
    assert out["obj"] == payload
    decoded = decrypt_json(out["back"], key)
    assert decoded == {"echo": payload, "from": "node"}


def test_health_endpoint_unencrypted() -> None:
    _reset()
    client = TestClient(create_app())
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert isinstance(data["version"], str) and data["version"]
    assert data["queue"] == 0


def test_checkout_auth_and_replay_rejection() -> None:
    _reset()
    client = TestClient(create_app())

    # 1. Missing CHECKOUT_SERVICE_KEY -> 401
    with patch.dict(os.environ, {"CHECKOUT_SERVICE_KEY": ""}, clear=False):
        r = _post_encrypted(client, _make_envelope())
        assert r.status_code == 401

    with patch.dict(os.environ, {"CHECKOUT_SERVICE_KEY": TEST_KEY}, clear=False):
        # 2. Invalid ciphertext -> 401
        r = client.post("/checkout", content="not-valid-base64!!!", headers={"Content-Type": "text/plain"})
        assert r.status_code == 401

        # 3. Wrong key -> 401
        r = _post_encrypted(client, _make_envelope(), key="66" * 32)
        assert r.status_code == 401

        # 4. Expired timestamp (>5 min) -> 401
        old_ts = int(time.time() * 1000) - 6 * 60_000
        r = _post_encrypted(client, _make_envelope(ts=old_ts))
        assert r.status_code == 401

        # 5. Replayed nonce -> first 400 (bad cardType) still records nonce, second -> 401
        reused_nonce = f"replay-{uuid.uuid4().hex}"
        env = _make_envelope({"cardType": "unknown_card"}, nonce=reused_nonce)
        r1 = _post_encrypted(client, env)
        assert r1.status_code == 400
        r2 = _post_encrypted(client, env)
        assert r2.status_code == 401


def test_checkout_validation_errors() -> None:
    _reset()
    client = TestClient(create_app())
    with patch.dict(os.environ, {"CHECKOUT_SERVICE_KEY": TEST_KEY}, clear=False):
        for overrides in [
            {"cardType": "gpt_unknown"},
            {"planName": "unknownplan"},
            {"country": "ZZ"},
            {"callbackUrl": "ftp://invalid.example/cb"},
            {"session": "not-json"},
            {"requestId": ""},
            {"taskId": ""},
        ]:
            r = _post_encrypted(client, _make_envelope(overrides))
            assert r.status_code == 400, f"expected 400 for {overrides}, got {r.status_code}: {r.text}"
            assert r.json()["ok"] is False


def test_checkout_success_without_refresh_and_url_normalization() -> None:
    _reset()
    delivered: List[Dict[str, Any]] = []
    seen_plans: List[Plan] = []

    async def fake_execute(prepared):
        seen_plans.append(prepared.plan)
        return CheckoutLinkResponse(
            checkout_url="https://chatgpt.com/checkout/openai_llc/oaics_ABC123?foo=1#bar",
            checkout_session_id="oaics_ABC123",
            plan=str(prepared.plan),
            country=prepared.country,
            currency="PHP",
            session_refreshed=False,
            new_session=None,
        )

    async def fake_post(url: str, ciphertext: str) -> int:
        delivered.append({"url": url, "envelope": decrypt_json(ciphertext, TEST_KEY)})
        return 200

    env = _make_envelope()
    req_id = env["request"]["requestId"]
    task_id = env["request"]["taskId"]

    with (
        patch.dict(os.environ, {"CHECKOUT_SERVICE_KEY": TEST_KEY}, clear=False),
        patch.object(cs_router, "_execute_checkout_link", side_effect=fake_execute),
        patch.object(cs_router, "_post_encrypted_callback", side_effect=fake_post),
    ):
        client = TestClient(create_app())
        resp = _post_encrypted(client, env)
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "accepted": True}
        assert resp.headers.get("cache-control") == "no-store"

    assert seen_plans == [Plan.PLUS]
    assert len(delivered) == 1
    result = delivered[0]["envelope"]["result"]
    assert result == {
        "requestId": req_id,
        "taskId": task_id,
        "ok": True,
        "checkoutUrl": "https://chatgpt.com/checkout/openai_llc/oaics_ABC123",
    }
    assert "session" not in result


def test_checkout_free_trial_to_go_uses_plan_name_and_merges_refreshed_session() -> None:
    _reset()
    delivered: List[Dict[str, Any]] = []
    seen_plans: List[Plan] = []

    async def fake_execute(prepared):
        seen_plans.append(prepared.plan)
        return CheckoutLinkResponse(
            checkout_url="https://chatgpt.com/checkout/openai_llc/cs_live_GO999",
            checkout_session_id="cs_live_GO999",
            plan=str(prepared.plan),
            country=prepared.country,
            currency="PHP",
            session_refreshed=True,
            new_session={
                "accessToken": "new-access-token",
                "sessionToken": "new-session-token",
                "expires": "2027-01-15T00:00:00.000Z",
                "deviceId": "dev-1",
            },
        )

    async def fake_post(url: str, ciphertext: str) -> int:
        delivered.append(decrypt_json(ciphertext, TEST_KEY))
        return 200

    # Free-trial-to-Go: cardType is gpt_plus, planName is chatgptgoplan
    env = _make_envelope({"cardType": "gpt_plus", "planName": "chatgptgoplan"})

    with (
        patch.dict(os.environ, {"CHECKOUT_SERVICE_KEY": TEST_KEY}, clear=False),
        patch.object(cs_router, "_execute_checkout_link", side_effect=fake_execute),
        patch.object(cs_router, "_post_encrypted_callback", side_effect=fake_post),
    ):
        client = TestClient(create_app())
        resp = _post_encrypted(client, env)
        assert resp.status_code == 200

    assert seen_plans == [Plan.GO]
    assert len(delivered) == 1
    result = delivered[0]["result"]
    assert result["ok"] is True
    assert result["checkoutUrl"] == "https://chatgpt.com/checkout/openai_llc/cs_live_GO999"
    merged = result["session"]
    # Worker mergeServiceSession requirements preserved:
    assert merged["account"]["id"] == "acct-1"
    assert merged["user"]["email"] == "buyer@example.test"
    assert merged["statsigContext"] == {"userAgent": WIN_UA}
    # Refreshed credentials updated:
    assert merged["accessToken"] == "new-access-token"
    assert merged["sessionToken"] == "new-session-token"
    assert merged["expires"] == "2027-01-15T00:00:00.000Z"


def test_checkout_duplicate_request_id_is_idempotent() -> None:
    _reset()
    calls = 0

    async def fake_execute(prepared):
        nonlocal calls
        calls += 1
        return CheckoutLinkResponse(
            checkout_url="https://chatgpt.com/checkout/openai_llc/oaics_DUP1",
            plan=str(prepared.plan),
            country=prepared.country,
            currency="PHP",
        )

    async def fake_post(url: str, ciphertext: str) -> int:
        return 200

    req_id = f"cks_{uuid.uuid4().hex}"
    env1 = _make_envelope({"requestId": req_id})
    env2 = _make_envelope({"requestId": req_id})  # fresh nonce, same requestId

    with (
        patch.dict(os.environ, {"CHECKOUT_SERVICE_KEY": TEST_KEY}, clear=False),
        patch.object(cs_router, "_execute_checkout_link", side_effect=fake_execute),
        patch.object(cs_router, "_post_encrypted_callback", side_effect=fake_post),
    ):
        client = TestClient(create_app())
        assert _post_encrypted(client, env1).status_code == 200
        r2 = _post_encrypted(client, env2)
        assert r2.status_code == 200
        assert r2.json() == {"ok": True, "accepted": True}

    assert calls == 1


def test_checkout_busy_returns_503() -> None:
    _reset()
    cs_router._active_requests.add("cks_inflight_1")
    with patch.dict(
        os.environ,
        {
            "CHECKOUT_SERVICE_KEY": TEST_KEY,
            "CHECKOUT_SERVICE_MAX_CONCURRENCY": "1",
            "CHECKOUT_SERVICE_MAX_QUEUE": "0",
        },
        clear=False,
    ):
        client = TestClient(create_app())
        r = _post_encrypted(client, _make_envelope())
        assert r.status_code == 503
        assert r.json() == {"ok": False, "error": "busy"}
    _reset()


def test_checkout_failure_code_mapping_and_callback_retry_same_ciphertext() -> None:
    _reset()
    seen_ciphertexts: List[str] = []

    async def fake_execute(prepared):
        raise HTTPException(
            status_code=401,
            detail={"code": "invalid_session", "message": "session 已失效，无法登录"},
        )

    async def flaky_post(url: str, ciphertext: str) -> int:
        seen_ciphertexts.append(ciphertext)
        return 500 if len(seen_ciphertexts) < 3 else 200

    with (
        patch.dict(os.environ, {"CHECKOUT_SERVICE_KEY": TEST_KEY}, clear=False),
        patch.object(cs_router, "_execute_checkout_link", side_effect=fake_execute),
        patch.object(cs_router, "_post_encrypted_callback", side_effect=flaky_post),
        patch.object(cs_router, "_CALLBACK_RETRY_DELAYS", (0.01, 0.01, 0.01)),
    ):
        with TestClient(create_app()) as client:
            r = _post_encrypted(client, _make_envelope())
            assert r.status_code == 200
            _wait_background_tasks()

    assert len(seen_ciphertexts) == 3
    # Spec requires retrying with the exact same ciphertext:
    assert seen_ciphertexts[0] == seen_ciphertexts[1] == seen_ciphertexts[2]
    result = decrypt_json(seen_ciphertexts[0], TEST_KEY)["result"]
    assert result["ok"] is False
    assert result["code"] == "session_expired"


def test_checkout_callback_401_does_not_retry() -> None:
    _reset()
    attempts = 0

    async def fake_execute(prepared):
        raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "无法签发 ChatGPT 风控令牌（Sentinel）")

    async def reject_401(url: str, ciphertext: str) -> int:
        nonlocal attempts
        attempts += 1
        result = decrypt_json(ciphertext, TEST_KEY)["result"]
        assert result["code"] == "cloudflare_challenge"
        return 401

    with (
        patch.dict(os.environ, {"CHECKOUT_SERVICE_KEY": TEST_KEY}, clear=False),
        patch.object(cs_router, "_execute_checkout_link", side_effect=fake_execute),
        patch.object(cs_router, "_post_encrypted_callback", side_effect=reject_401),
        patch.object(cs_router, "_CALLBACK_RETRY_DELAYS", (0.01, 0.01, 0.01)),
    ):
        client = TestClient(create_app())
        assert _post_encrypted(client, _make_envelope()).status_code == 200

    assert attempts == 1


def test_checkout_expired_deadline_skips_execution() -> None:
    _reset()
    called = False

    async def fake_execute(prepared):
        nonlocal called
        called = True
        return CheckoutLinkResponse(
            checkout_url="https://chatgpt.com/checkout/openai_llc/oaics_LATE",
            plan=str(prepared.plan),
            country=prepared.country,
            currency="PHP",
        )

    async def fake_post(url: str, ciphertext: str) -> int:
        raise AssertionError("Should not callback for expired deadline")

    past_deadline = int(time.time() * 1000) - 5_000
    env = _make_envelope({"deadline": past_deadline})

    with (
        patch.dict(os.environ, {"CHECKOUT_SERVICE_KEY": TEST_KEY}, clear=False),
        patch.object(cs_router, "_execute_checkout_link", side_effect=fake_execute),
        patch.object(cs_router, "_post_encrypted_callback", side_effect=fake_post),
    ):
        client = TestClient(create_app())
        assert _post_encrypted(client, env).status_code == 200

    assert called is False


def test_subscription_active_error_code_mapping() -> None:
    from types import SimpleNamespace
    from gss_api.routers.orders import _from_domain
    from gss_core.chatgpt import ChatGPTClient

    # 1. 上游返回 "already paid" 时 chatgpt._raise 必须抛出 ErrorCode.SUBSCRIPTION_ACTIVE
    client = ChatGPTClient.__new__(ChatGPTClient)
    resp = SimpleNamespace(status_code=400, text='{"detail":"User has already paid for a subscription"}')
    raised: DomainError | None = None
    try:
        client._raise(ErrorCode.CHECKOUT_UPSTREAM_ERROR, resp, "创建结账会话")
    except DomainError as exc:
        raised = exc
    assert raised is not None
    assert raised.code == ErrorCode.SUBSCRIPTION_ACTIVE

    # 2. 经由 DomainError 或 _from_domain(HTTPException) 都能映射为 subscription_active
    code_from_domain, msg_from_domain = cs_router._map_failure(raised)
    assert code_from_domain == "subscription_active"
    assert "已是付费订阅" in msg_from_domain

    http_exc = _from_domain(raised)
    code_from_http, _ = cs_router._map_failure(http_exc)
    assert code_from_http == "subscription_active"

    # 3. 即使文案不含任何英文/中文关键词，只要错误码是 SUBSCRIPTION_ACTIVE 也能准确映射
    code_by_enum_only, _ = cs_router._map_failure(DomainError(ErrorCode.SUBSCRIPTION_ACTIVE, "custom message"))
    assert code_by_enum_only == "subscription_active"


if __name__ == "__main__":
    tests = [
        test_crypto_interop_with_node_redeem_agent,
        test_health_endpoint_unencrypted,
        test_checkout_auth_and_replay_rejection,
        test_checkout_validation_errors,
        test_checkout_success_without_refresh_and_url_normalization,
        test_checkout_free_trial_to_go_uses_plan_name_and_merges_refreshed_session,
        test_checkout_duplicate_request_id_is_idempotent,
        test_checkout_busy_returns_503,
        test_checkout_failure_code_mapping_and_callback_retry_same_ciphertext,
        test_checkout_callback_401_does_not_retry,
        test_checkout_expired_deadline_skips_execution,
        test_subscription_active_error_code_mapping,
    ]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"ALL {len(tests)} TESTS PASSED")
