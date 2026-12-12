"""结账链接服务接口（BACK-1514）：AES-256-GCM 加密收单与回调。

对齐 ``vendor/recharge/docs/redeem-worker/checkout-service.md`` 与 Worker 侧：
- ``POST /checkout``：接收加密的 ``text/plain`` 请求体，验签/时间窗/防重放后异步生成结账链接并加密回调。
- ``GET /health``：明文健康检查，返回 ``{"ok": true, "version": ..., "queue": ...}``。
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse

from gss_contracts import BillingMode, Plan
from gss_contracts.errors import DomainError, ErrorCode
from gss_core.checkout_crypto import NonceReplayCache, decrypt_json, encrypt_json
from gss_core.countries import is_supported, normalize_country
from gss_core.proxies import align_proxy_region, configured_proxy, session_proxy
from gss_core.redaction import redact_sensitive
from gss_core.session_token import parse_session_bundle

from .checkout_link import _PreparedCheckoutLink, _execute_checkout_link
from .orders import _is_proxy_error

router = APIRouter(tags=["checkout-service"])
logger = logging.getLogger("gss.checkout_service")

_TS_WINDOW_MS = 5 * 60_000
_REQUEST_DEDUP_TTL_MS = 10 * 60_000
_CALLBACK_RETRY_DELAYS = (2.0, 5.0, 10.0)
_DEFAULT_CALLBACK_TIMEOUT_S = 15.0
_DEFAULT_MAX_CONCURRENCY = 4
_DEFAULT_MAX_QUEUE = 32
_CHECKOUT_URL_MAX = 512

_CHECKOUT_PATH_RE = re.compile(
    r"^/checkout/([A-Za-z0-9_-]+)/((?:cs_live|oaics)_[A-Za-z0-9_-]+)/?$"
)

CARD_TYPE_PLANS: Dict[str, Plan] = {
    "gpt_plus": Plan.PLUS,
    "gpt_go": Plan.GO,
    "gpt_pro_5x": Plan.PRO,
    "gpt_pro_20x": Plan.PRO,
    "gpt_pro_500": Plan.PRO_MAX,
}

PLAN_NAME_MAP: Dict[str, Plan] = {
    "chatgptplusplan": Plan.PLUS,
    "chatgptgoplan": Plan.GO,
    "chatgptpro": Plan.PRO,
    "chatgptpromax": Plan.PRO_MAX,
}

_nonce_cache = NonceReplayCache(window_ms=_TS_WINDOW_MS)
_active_requests: set[str] = set()
_recent_requests: Dict[str, int] = {}
_background_tasks: set[asyncio.Task[Any]] = set()
_semaphore: Optional[asyncio.Semaphore] = None
_semaphore_limit: int = 0


def _now_ms() -> int:
    return int(time.time() * 1000)


def _service_key() -> str:
    return os.environ.get("CHECKOUT_SERVICE_KEY", "").strip()


def _max_concurrency() -> int:
    raw = os.environ.get("CHECKOUT_SERVICE_MAX_CONCURRENCY", "").strip()
    try:
        val = int(raw)
        if val >= 1:
            return val
    except ValueError:
        pass
    return _DEFAULT_MAX_CONCURRENCY


def _max_queue() -> int:
    raw = os.environ.get("CHECKOUT_SERVICE_MAX_QUEUE", "").strip()
    try:
        val = int(raw)
        if val >= 0:
            return val
    except ValueError:
        pass
    return _DEFAULT_MAX_QUEUE


def _callback_timeout_s() -> float:
    raw = os.environ.get("CHECKOUT_SERVICE_CALLBACK_TIMEOUT", "").strip()
    try:
        val = float(raw)
        if val > 0:
            return val
    except ValueError:
        pass
    return _DEFAULT_CALLBACK_TIMEOUT_S


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore, _semaphore_limit
    limit = _max_concurrency()
    if _semaphore is None or _semaphore_limit != limit:
        _semaphore = asyncio.Semaphore(limit)
        _semaphore_limit = limit
    return _semaphore


def _prune_recent_requests(now_ms: int) -> None:
    cutoff = now_ms - _REQUEST_DEDUP_TTL_MS
    stale = [rid for rid, ts in _recent_requests.items() if ts < cutoff]
    for rid in stale:
        _recent_requests.pop(rid, None)


def _reset_runtime_state() -> None:
    """Reset in-memory replay/dedup/queue state (for isolated tests)."""

    global _semaphore, _semaphore_limit
    _nonce_cache.clear()
    _active_requests.clear()
    _recent_requests.clear()
    _semaphore = None
    _semaphore_limit = 0


def normalize_checkout_url(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """Validate and normalize URL per ``vendor/recharge/redeem-worker/src/shared/checkoutUrl.ts``."""

    text = str(raw or "").strip()
    if not text:
        return None, "结账链接为空"
    if len(text) > _CHECKOUT_URL_MAX:
        return None, "结账链接太长"
    parsed = urlparse(text)
    if parsed.scheme != "https" or parsed.hostname != "chatgpt.com":
        return None, "只接受 https://chatgpt.com/checkout/… 的结账链接"
    match = _CHECKOUT_PATH_RE.fullmatch(parsed.path or "")
    if not match:
        return None, "结账链接路径认不出，要是 /checkout/<主体>/<oaics_…|cs_live_…>"
    return f"https://chatgpt.com/checkout/{match.group(1)}/{match.group(2)}", None


def merge_refreshed_session(
    original: Dict[str, Any],
    refreshed: Dict[str, Any],
) -> Dict[str, Any]:
    """Merge refreshed credentials onto the original session dict.

    Preserves ``user``, ``account``, ``statsigContext`` and any other customer
    fields required by Worker's ``mergeServiceSession`` validation.
    """

    merged = copy.deepcopy(original)
    if isinstance(refreshed.get("accessToken"), str) and refreshed["accessToken"].strip():
        merged["accessToken"] = refreshed["accessToken"].strip()
    if isinstance(refreshed.get("sessionToken"), str) and refreshed["sessionToken"].strip():
        merged["sessionToken"] = refreshed["sessionToken"].strip()
    if isinstance(refreshed.get("expires"), str) and refreshed["expires"].strip():
        merged["expires"] = refreshed["expires"].strip()
    if isinstance(refreshed.get("deviceId"), str) and refreshed["deviceId"].strip():
        merged["deviceId"] = refreshed["deviceId"].strip()
    if isinstance(refreshed.get("sessionId"), str) and refreshed["sessionId"].strip():
        merged["sessionId"] = refreshed["sessionId"].strip()
    if isinstance(refreshed.get("cookies"), dict) and refreshed["cookies"]:
        merged["cookies"] = copy.deepcopy(refreshed["cookies"])
    if isinstance(refreshed.get("fingerprint"), dict) and refreshed["fingerprint"]:
        merged["fingerprint"] = copy.deepcopy(refreshed["fingerprint"])
    return merged


def _map_failure(exc: Exception) -> Tuple[str, str]:
    """Map an internal exception to BACK-1514 ``(code, message)``."""

    status_code = 0
    err_code = ""
    raw_msg = ""

    if isinstance(exc, HTTPException):
        status_code = int(exc.status_code)
        detail = exc.detail
        if isinstance(detail, dict):
            err_code = str(detail.get("code") or "")
            raw_msg = str(detail.get("message") or detail)
        else:
            raw_msg = str(detail)
    elif isinstance(exc, DomainError):
        err_code = str(exc.code)
        raw_msg = exc.message
    else:
        raw_msg = str(exc)

    safe_msg = redact_sensitive(raw_msg).strip()[:200]
    lower = safe_msg.lower()

    if (
        status_code == status.HTTP_401_UNAUTHORIZED
        or err_code in {str(ErrorCode.INVALID_SESSION), str(ErrorCode.SESSION_EXPIRED)}
        or any(k in lower for k in ("session_expired", "invalid_session", "accesstoken", "登录页", "已失效"))
    ):
        return "session_expired", safe_msg or "会话已失效，无法登录"

    if any(k in lower for k in ("billing.stripe.com", "billing portal", "delinquent", "unpaid invoice", "账单门户", "欠费")):
        return "redirect_to_portal", safe_msg or "账号跳转至账单门户（可能存在未结清欠费）"

    if (
        err_code == str(ErrorCode.SUBSCRIPTION_ACTIVE)
        or any(
            k in lower
            for k in (
                "already subscribed",
                "active subscription",
                "already have",
                "already paid",
                "已有订阅",
                "已是付费订阅",
                "subscription_active",
            )
        )
    ):
        return "subscription_active", safe_msg or "账号已有有效订阅"

    if any(k in lower for k in ("plan_unavailable", "plan not available", "套餐不可用", "找不到套餐")):
        return "plan_unavailable", safe_msg or "套餐页不可用或不支持该套餐"

    if any(k in lower for k in ("cloudflare", "turnstile", "sentinel", "captcha", "challenge", "风控", "人机")):
        return "cloudflare_challenge", safe_msg or "被 Cloudflare / 风控校验拦截"

    if isinstance(exc, (HTTPException, DomainError)) or _is_proxy_error(exc):
        return "checkout_failed", safe_msg or "生成结账链接失败"

    return "internal", safe_msg or "服务内部处理失败"


@dataclass(frozen=True)
class _ServiceJob:
    request_id: str
    task_id: str
    plan: Plan
    country: str
    currency: Optional[str]
    original_session: Dict[str, Any]
    callback_url: str
    deadline_ms: Optional[int]
    key: str


def _parse_service_request(
    req_obj: Any,
    *,
    key: str,
) -> Tuple[Optional[_ServiceJob], Optional[str]]:
    if not isinstance(req_obj, dict):
        return None, "request 必须是 JSON 对象"

    request_id = req_obj.get("requestId")
    if not isinstance(request_id, str) or not request_id.strip():
        return None, "缺少有效的 requestId"
    request_id = request_id.strip()

    task_id = req_obj.get("taskId")
    if not isinstance(task_id, str) or not task_id.strip():
        return None, "缺少有效的 taskId"
    task_id = task_id.strip()

    card_type = req_obj.get("cardType")
    if not isinstance(card_type, str) or card_type.strip() not in CARD_TYPE_PLANS:
        return None, f"不支持的 cardType: {card_type!r}"
    card_type = card_type.strip()

    plan_name_raw = req_obj.get("planName")
    if plan_name_raw is not None and str(plan_name_raw).strip() != "":
        if not isinstance(plan_name_raw, str):
            return None, "planName 必须是字符串"
        plan = PLAN_NAME_MAP.get(plan_name_raw.strip().lower())
        if plan is None:
            return None, f"不支持的 planName: {plan_name_raw!r}"
    else:
        plan = CARD_TYPE_PLANS[card_type]

    country_raw = req_obj.get("country")
    if not isinstance(country_raw, str) or not country_raw.strip():
        return None, "缺少有效的 country"
    country = normalize_country(country_raw)
    if not is_supported(country):
        return None, f"不支持的 country: {country_raw!r}"

    currency_raw = req_obj.get("currency")
    currency: Optional[str] = None
    if currency_raw is not None and str(currency_raw).strip() != "":
        if not isinstance(currency_raw, str):
            return None, "currency 必须是字符串"
        currency = currency_raw.strip().upper()

    session_raw = req_obj.get("session")
    if isinstance(session_raw, str):
        try:
            session_raw = json.loads(session_raw)
        except ValueError:
            return None, "session 不是有效的 JSON 对象"
    if not isinstance(session_raw, dict):
        return None, "缺少有效的 session 对象"

    callback_raw = req_obj.get("callbackUrl")
    if not isinstance(callback_raw, str) or not callback_raw.strip():
        return None, "缺少有效的 callbackUrl"
    callback_url = callback_raw.strip()
    parsed_cb = urlparse(callback_url)
    if parsed_cb.scheme not in {"http", "https"} or not parsed_cb.netloc:
        return None, "callbackUrl 必须是有效的 http:// 或 https:// URL"

    deadline_raw = req_obj.get("deadline")
    deadline_ms: Optional[int] = None
    if deadline_raw is not None:
        if isinstance(deadline_raw, bool) or not isinstance(deadline_raw, (int, float)):
            return None, "deadline 必须是毫秒时间戳"
        deadline_ms = int(deadline_raw)

    return (
        _ServiceJob(
            request_id=request_id,
            task_id=task_id,
            plan=plan,
            country=country,
            currency=currency,
            original_session=session_raw,
            callback_url=callback_url,
            deadline_ms=deadline_ms,
            key=key,
        ),
        None,
    )


async def _post_encrypted_callback(url: str, ciphertext: str) -> int:
    async with httpx.AsyncClient(timeout=_callback_timeout_s()) as client:
        resp = await client.post(
            url,
            content=ciphertext.encode("utf-8"),
            headers={"Content-Type": "text/plain"},
        )
        return resp.status_code


async def _deliver_encrypted_callback(
    *,
    request_id: str,
    task_id: str,
    url: str,
    key: str,
    result_body: Dict[str, Any],
) -> None:
    envelope = {
        "ts": _now_ms(),
        "nonce": str(uuid.uuid4()),
        "result": result_body,
    }
    ciphertext = encrypt_json(envelope, key)

    max_attempts = 1 + len(_CALLBACK_RETRY_DELAYS)
    for attempt in range(1, max_attempts + 1):
        try:
            http_status = await _post_encrypted_callback(url, ciphertext)
            if 200 <= http_status < 300:
                logger.info(
                    "checkout_service_callback_ok requestId=%s taskId=%s ok=%s http=%d",
                    request_id,
                    task_id,
                    result_body.get("ok"),
                    http_status,
                )
                return
            if http_status < 500:
                logger.warning(
                    "checkout_service_callback_rejected requestId=%s taskId=%s http=%d",
                    request_id,
                    task_id,
                    http_status,
                )
                return
            logger.warning(
                "checkout_service_callback_5xx requestId=%s taskId=%s attempt=%d http=%d",
                request_id,
                task_id,
                attempt,
                http_status,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "checkout_service_callback_err requestId=%s taskId=%s attempt=%d err=%s",
                request_id,
                task_id,
                attempt,
                redact_sensitive(str(exc))[:200],
            )
        if attempt < max_attempts:
            await asyncio.sleep(_CALLBACK_RETRY_DELAYS[attempt - 1])


async def _run_service_job(job: _ServiceJob) -> None:
    try:
        if job.deadline_ms is not None and _now_ms() > job.deadline_ms:
            logger.info(
                "checkout_service_job_expired_before_start requestId=%s taskId=%s",
                job.request_id,
                job.task_id,
            )
            return

        sem = _get_semaphore()
        async with sem:
            if job.deadline_ms is not None and _now_ms() > job.deadline_ms:
                logger.info(
                    "checkout_service_job_expired_in_queue requestId=%s taskId=%s",
                    job.request_id,
                    job.task_id,
                )
                return

            result_body = await _execute_service_job(job)

        if job.deadline_ms is not None and _now_ms() > job.deadline_ms:
            logger.info(
                "checkout_service_job_expired_before_callback requestId=%s taskId=%s",
                job.request_id,
                job.task_id,
            )
            return

        await _deliver_encrypted_callback(
            request_id=job.request_id,
            task_id=job.task_id,
            url=job.callback_url,
            key=job.key,
            result_body=result_body,
        )
    finally:
        _active_requests.discard(job.request_id)


async def _execute_service_job(job: _ServiceJob) -> Dict[str, Any]:
    raw_session = json.dumps(job.original_session, ensure_ascii=False)
    try:
        bundle = parse_session_bundle(raw_session)
    except ValueError as exc:
        return {
            "requestId": job.request_id,
            "taskId": job.task_id,
            "ok": False,
            "code": "session_expired",
            "message": redact_sensitive(str(exc))[:200] or "会话无效或已过期",
        }

    base_proxy = session_proxy("checkout", job.country) or configured_proxy("checkout")
    exit_proxy = align_proxy_region(base_proxy, job.country)

    prepared = _PreparedCheckoutLink(
        plan=job.plan,
        country=job.country,
        billing_mode=BillingMode.STANDARD,
        seats=5,
        raw_session=raw_session,
        bundle=bundle,
        exit_proxy=exit_proxy,
        promo_code="",
        promo_campaign_id="",
        workspace_name="",
        price_interval="month",
        callback_url=None,
        callback_headers={},
        callback_metadata=None,
    )

    try:
        res = await _execute_checkout_link(prepared)
    except Exception as exc:  # noqa: BLE001
        code, message = _map_failure(exc)
        logger.warning(
            "checkout_service_job_failed requestId=%s taskId=%s code=%s",
            job.request_id,
            job.task_id,
            code,
        )
        return {
            "requestId": job.request_id,
            "taskId": job.task_id,
            "ok": False,
            "code": code,
            "message": message,
        }

    raw_url = str(res.checkout_url or "")
    normalized_url, url_err = normalize_checkout_url(raw_url)
    if not normalized_url:
        lower_url = raw_url.lower()
        code = "redirect_to_portal" if ("billing.stripe.com" in lower_url or "/billing" in lower_url) else "checkout_failed"
        return {
            "requestId": job.request_id,
            "taskId": job.task_id,
            "ok": False,
            "code": code,
            "message": url_err or "生成的结账链接格式不符合要求",
        }

    if job.currency and res.currency and res.currency.strip().upper() != job.currency:
        return {
            "requestId": job.request_id,
            "taskId": job.task_id,
            "ok": False,
            "code": "checkout_failed",
            "message": f"结账币种不符：期望 {job.currency}，实际 {res.currency.strip().upper()}",
        }

    body: Dict[str, Any] = {
        "requestId": job.request_id,
        "taskId": job.task_id,
        "ok": True,
        "checkoutUrl": normalized_url,
    }
    if res.session_refreshed and isinstance(res.new_session, dict):
        body["session"] = merge_refreshed_session(job.original_session, res.new_session)
    return body


@router.get("/health")
async def checkout_service_health() -> Dict[str, Any]:
    from ..main import __version__

    return {
        "ok": True,
        "version": __version__,
        "queue": len(_active_requests),
    }


@router.post("/checkout")
async def checkout_service_request(request: Request) -> JSONResponse:
    key = _service_key()
    if not key:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"ok": False, "error": "unauthorized"},
            headers={"Cache-Control": "no-store"},
        )

    raw_bytes = await request.body()
    try:
        ciphertext = raw_bytes.decode("utf-8").strip()
        envelope = decrypt_json(ciphertext, key)
    except Exception:  # noqa: BLE001
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"ok": False, "error": "unauthorized"},
            headers={"Cache-Control": "no-store"},
        )

    if not isinstance(envelope, dict):
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"ok": False, "error": "unauthorized"},
            headers={"Cache-Control": "no-store"},
        )

    ts = envelope.get("ts")
    nonce = envelope.get("nonce")
    now_ms = _now_ms()
    if (
        isinstance(ts, bool)
        or not isinstance(ts, (int, float))
        or abs(now_ms - int(ts)) > _TS_WINDOW_MS
        or not isinstance(nonce, str)
        or not nonce.strip()
    ):
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"ok": False, "error": "unauthorized"},
            headers={"Cache-Control": "no-store"},
        )

    if not _nonce_cache.check_and_record(nonce.strip(), now_ms=now_ms):
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"ok": False, "error": "unauthorized"},
            headers={"Cache-Control": "no-store"},
        )

    job, err = _parse_service_request(envelope.get("request"), key=key)
    if err or job is None:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"ok": False, "error": err or "invalid request"},
            headers={"Cache-Control": "no-store"},
        )

    _prune_recent_requests(now_ms)
    if job.request_id in _active_requests or job.request_id in _recent_requests:
        logger.info(
            "checkout_service_duplicate_accepted requestId=%s taskId=%s",
            job.request_id,
            job.task_id,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"ok": True, "accepted": True},
            headers={"Cache-Control": "no-store"},
        )

    capacity = _max_concurrency() + _max_queue()
    if len(_active_requests) >= capacity:
        logger.warning(
            "checkout_service_busy requestId=%s taskId=%s queue=%d capacity=%d",
            job.request_id,
            job.task_id,
            len(_active_requests),
            capacity,
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"ok": False, "error": "busy"},
            headers={"Cache-Control": "no-store"},
        )

    _active_requests.add(job.request_id)
    _recent_requests[job.request_id] = now_ms
    task = asyncio.create_task(_run_service_job(job))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    logger.info(
        "checkout_service_accepted requestId=%s taskId=%s plan=%s country=%s queue=%d",
        job.request_id,
        job.task_id,
        job.plan,
        job.country,
        len(_active_requests),
    )
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"ok": True, "accepted": True},
        headers={"Cache-Control": "no-store"},
    )


__all__ = [
    "CARD_TYPE_PLANS",
    "PLAN_NAME_MAP",
    "merge_refreshed_session",
    "normalize_checkout_url",
    "router",
]
