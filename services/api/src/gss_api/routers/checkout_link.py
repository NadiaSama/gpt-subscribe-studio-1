"""无状态付款链接生成接口：支持同步返回或通过 callback_url 异步回调。"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Literal, Optional, Union
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Response, status
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from gss_contracts import AccountSource, BillingMode, CardSource, Mode, Plan
from gss_contracts.errors import DomainError, ErrorCode
from gss_core.chatgpt import ChatGPTClient
from gss_core.config import load_settings
from gss_core.countries import is_supported, normalize_country
from gss_core.proxies import align_proxy_region, configured_proxy, session_proxy
from gss_core.redaction import redact_sensitive
from gss_core.session_token import SessionBundle, parse_session_bundle

from ..runtime import build_pipeline
from ..schemas import ErrorOut
from .orders import _create_checkout_with_retry, _error, _from_domain, _is_proxy_error

router = APIRouter(prefix="/api", tags=["checkout-link"])
logger = logging.getLogger("gss.checkout_link")

_CALLBACK_TIMEOUT_SECONDS = 30.0
_CALLBACK_MAX_ATTEMPTS = 3
_CALLBACK_BACKOFF_SECONDS = (1.0, 3.0)
_background_tasks: set[asyncio.Task[Any]] = set()


class CheckoutLinkRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    session: Union[str, Dict[str, Any]] = Field(..., repr=False)
    country: str = Field(
        ...,
        min_length=2,
        max_length=16,
        validation_alias=AliasChoices("country", "billing_country"),
    )
    plan: str = Field(..., min_length=1, max_length=32)
    promo: bool = False
    promo_code: str = ""
    promo_campaign_id: str = ""
    workspace_name: str = ""
    seat_quantity: Optional[int] = None
    price_interval: Literal["month", "year"] = "month"
    proxy: Optional[str] = Field(default=None, max_length=300, repr=False)
    callback_url: Optional[str] = Field(default=None, max_length=2048)
    callback_headers: Optional[Dict[str, str]] = Field(default=None, repr=False)
    callback_metadata: Optional[Dict[str, Any]] = None


class CheckoutLinkResponse(BaseModel):
    checkout_url: str
    checkout_session_id: Optional[str] = None
    checkout_kind: str = "custom"
    plan: str
    country: str
    amount: Optional[str] = None
    currency: Optional[str] = None
    session_refreshed: bool = False
    new_session: Optional[Dict[str, Any]] = Field(default=None, repr=False)


class CheckoutLinkAcceptedResponse(BaseModel):
    job_id: str
    status: Literal["pending"] = "pending"
    callback_url: str
    plan: str
    country: str


class CheckoutLinkCallbackError(BaseModel):
    status_code: int
    code: str
    message: str


class CheckoutLinkCallbackPayload(BaseModel):
    job_id: str
    status: Literal["succeeded", "failed"]
    result: Optional[CheckoutLinkResponse] = None
    error: Optional[CheckoutLinkCallbackError] = None
    metadata: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class _PreparedCheckoutLink:
    plan: Plan
    country: str
    billing_mode: BillingMode
    seats: int
    raw_session: str
    bundle: SessionBundle
    exit_proxy: Optional[str]
    promo_code: str
    promo_campaign_id: str
    workspace_name: str
    price_interval: str
    callback_url: Optional[str]
    callback_headers: Dict[str, str]
    callback_metadata: Optional[Dict[str, Any]]


def _session_object(raw: str) -> Dict[str, Any]:
    parsed = json.loads(raw)
    if isinstance(parsed, dict):
        return parsed
    raise ValueError("刷新后的 session 不是有效的 JSON 对象")


def _validate_callback_url(url: Optional[str]) -> Optional[str]:
    if url is None:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise _error(
            status.HTTP_400_BAD_REQUEST,
            ErrorCode.COMPLIANCE_BLOCKED,
            "callback_url 必须是有效的 http:// 或 https:// URL",
        )
    return cleaned


def _prepare_request(payload: CheckoutLinkRequest) -> _PreparedCheckoutLink:
    raw_plan = payload.plan.strip().lower()
    try:
        plan = Plan(raw_plan)
    except ValueError:
        raise _error(status.HTTP_400_BAD_REQUEST, ErrorCode.COMPLIANCE_BLOCKED, f"未知套餐: {payload.plan}")

    country = normalize_country(payload.country)
    if not is_supported(country):
        raise _error(status.HTTP_400_BAD_REQUEST, ErrorCode.COMPLIANCE_BLOCKED, f"不支持的地区: {payload.country}")

    billing_mode = BillingMode.PROMO if payload.promo else BillingMode.STANDARD
    if billing_mode is BillingMode.PROMO and not load_settings().enable_promo_mode:
        raise _error(status.HTTP_400_BAD_REQUEST, ErrorCode.COMPLIANCE_BLOCKED, "促销模式尚未启用")

    seats = payload.seat_quantity if payload.seat_quantity is not None else (1 if plan is Plan.TEAM else 5)
    if plan is Plan.TEAM and seats != 1:
        raise _error(
            status.HTTP_400_BAD_REQUEST,
            ErrorCode.TEAM_SINGLE_SEAT_ONLY,
            "Team 付款只允许单席位，请按 1 席位下单",
        )

    callback_url = _validate_callback_url(payload.callback_url)
    callback_headers: Dict[str, str] = {}
    if payload.callback_headers:
        for k, v in payload.callback_headers.items():
            key = str(k).strip()
            if key and key.lower() != "content-type":
                callback_headers[key] = str(v)

    if isinstance(payload.session, dict):
        raw_session = json.dumps(payload.session, ensure_ascii=False)
    else:
        raw_session = (payload.session or "").strip()

    try:
        bundle = parse_session_bundle(raw_session)
    except ValueError as exc:
        raise _error(status.HTTP_401_UNAUTHORIZED, ErrorCode.INVALID_SESSION, str(exc))

    base_proxy = (payload.proxy or "").strip() or session_proxy("checkout", country) or configured_proxy("checkout")
    exit_proxy = align_proxy_region(base_proxy, country)

    return _PreparedCheckoutLink(
        plan=plan,
        country=country,
        billing_mode=billing_mode,
        seats=seats,
        raw_session=raw_session,
        bundle=bundle,
        exit_proxy=exit_proxy,
        promo_code=payload.promo_code.strip(),
        promo_campaign_id=payload.promo_campaign_id.strip(),
        workspace_name=payload.workspace_name.strip(),
        price_interval=payload.price_interval,
        callback_url=callback_url,
        callback_headers=callback_headers,
        callback_metadata=payload.callback_metadata,
    )


async def _execute_checkout_link(prepared: _PreparedCheckoutLink) -> CheckoutLinkResponse:
    raw_session = prepared.raw_session
    access_token = prepared.bundle.access_token
    exchanged_session = False

    if not access_token and prepared.bundle.session_token:
        client = ChatGPTClient.from_raw_session(raw_session, proxy=prepared.exit_proxy)
        try:
            client.apply_region_defaults(prepared.country)
            await asyncio.to_thread(client.preflight_browser)
            refreshed = await asyncio.to_thread(client.refresh_session)
        except DomainError as exc:
            raise _from_domain(exc)
        except Exception as exc:
            logger.warning("checkout_link session token 换取失败: %s", redact_sensitive(str(exc))[:200])
            refreshed = False
        finally:
            client.close()
        if not refreshed or not client.access_token:
            raise _error(
                status.HTTP_401_UNAUTHORIZED,
                ErrorCode.INVALID_SESSION,
                "session token 已失效或无法换取 accessToken，请重新导出 session",
            )
        access_token = client.access_token
        raw_session = client.export_session()
        exchanged_session = True

    if not access_token:
        raise _error(status.HTTP_401_UNAUTHORIZED, ErrorCode.INVALID_SESSION, "JSON 中没有 accessToken")

    mode = Mode(
        account_source=AccountSource.CUSTOMER_SESSION,
        card_source=CardSource.CUSTOMER,
        billing_mode=prepared.billing_mode,
        risk_acknowledged=prepared.billing_mode is BillingMode.PROMO,
    )
    pipeline = build_pipeline()
    try:
        checkout, _ = await _create_checkout_with_retry(
            pipeline,
            proxy=prepared.exit_proxy or "",
            max_proxy_attempts=1 if prepared.plan is Plan.TEAM else 3,
            session=raw_session,
            plan=prepared.plan,
            billing_country=prepared.country,
            mode=mode,
            promo_code=prepared.promo_code,
            promo_campaign_id=prepared.promo_campaign_id,
            workspace_name=prepared.workspace_name,
            seat_quantity=prepared.seats,
            price_interval=prepared.price_interval,
        )
    except DomainError as exc:
        raise _from_domain(exc)

    did_refresh = exchanged_session or bool(checkout.session_refreshed)
    new_session_raw = (checkout.refreshed_session or raw_session) if did_refresh else None
    new_session = _session_object(new_session_raw) if new_session_raw else None

    logger.info(
        "checkout_link_created plan=%s country=%s kind=%s session_refreshed=%s",
        prepared.plan,
        prepared.country,
        checkout.checkout_kind,
        did_refresh,
    )
    return CheckoutLinkResponse(
        checkout_url=checkout.checkout_url,
        checkout_session_id=checkout.checkout_session_id,
        checkout_kind=checkout.checkout_kind or "custom",
        plan=str(prepared.plan),
        country=prepared.country,
        amount=str(checkout.amount) if checkout.amount is not None else None,
        currency=checkout.currency,
        session_refreshed=did_refresh,
        new_session=new_session,
    )


async def _post_callback(
    url: str,
    payload: Dict[str, Any],
    headers: Dict[str, str],
) -> int:
    async with httpx.AsyncClient(timeout=_CALLBACK_TIMEOUT_SECONDS) as client:
        resp = await client.post(url, json=payload, headers=headers)
        return resp.status_code


async def _deliver_callback(
    *,
    job_id: str,
    url: str,
    payload: CheckoutLinkCallbackPayload,
    extra_headers: Dict[str, str],
) -> None:
    headers = {
        "Content-Type": "application/json",
        "X-GSS-Job-Id": job_id,
        **extra_headers,
    }
    body = payload.model_dump()
    for attempt in range(1, _CALLBACK_MAX_ATTEMPTS + 1):
        try:
            code = await _post_callback(url, body, headers)
            if 200 <= code < 300:
                logger.info("checkout_link_callback_delivered job_id=%s status=%s http=%d", job_id, payload.status, code)
                return
            retryable = code >= 500 or code == 429
            logger.warning(
                "checkout_link_callback_http_error job_id=%s attempt=%d http=%d retryable=%s",
                job_id,
                attempt,
                code,
                retryable,
            )
            if not retryable:
                return
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "checkout_link_callback_error job_id=%s attempt=%d err=%s",
                job_id,
                attempt,
                redact_sensitive(str(exc))[:200],
            )
        if attempt < _CALLBACK_MAX_ATTEMPTS:
            delay = _CALLBACK_BACKOFF_SECONDS[min(attempt - 1, len(_CALLBACK_BACKOFF_SECONDS) - 1)]
            await asyncio.sleep(delay)


def _error_from_exception(exc: Exception) -> CheckoutLinkCallbackError:
    from fastapi import HTTPException

    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            return CheckoutLinkCallbackError(
                status_code=exc.status_code,
                code=str(detail.get("code") or "error"),
                message=str(detail.get("message") or detail),
            )
        return CheckoutLinkCallbackError(
            status_code=exc.status_code,
            code="error",
            message=str(detail),
        )
    if _is_proxy_error(exc):
        return CheckoutLinkCallbackError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="proxy_error",
            message="出口代理连接 chatgpt.com 失败（住宅代理断连），请重试或更换代理线路。",
        )
    return CheckoutLinkCallbackError(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        code="internal_error",
        message=redact_sensitive(str(exc))[:300] or "内部处理失败",
    )


async def _run_callback_job(job_id: str, prepared: _PreparedCheckoutLink) -> None:
    try:
        result = await _execute_checkout_link(prepared)
        callback_payload = CheckoutLinkCallbackPayload(
            job_id=job_id,
            status="succeeded",
            result=result,
            error=None,
            metadata=prepared.callback_metadata,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("checkout_link_job_failed job_id=%s err=%s", job_id, redact_sensitive(str(exc))[:200])
        callback_payload = CheckoutLinkCallbackPayload(
            job_id=job_id,
            status="failed",
            result=None,
            error=_error_from_exception(exc),
            metadata=prepared.callback_metadata,
        )

    assert prepared.callback_url is not None
    await _deliver_callback(
        job_id=job_id,
        url=prepared.callback_url,
        payload=callback_payload,
        extra_headers=prepared.callback_headers,
    )


@router.post(
    "/checkout-link",
    response_model=Union[CheckoutLinkResponse, CheckoutLinkAcceptedResponse],
    responses={
        200: {"model": CheckoutLinkResponse},
        202: {"model": CheckoutLinkAcceptedResponse},
        400: {"model": ErrorOut},
        401: {"model": ErrorOut},
        503: {"model": ErrorOut},
    },
)
async def create_checkout_link(
    payload: CheckoutLinkRequest,
    response: Response,
) -> Union[CheckoutLinkResponse, JSONResponse]:
    prepared = _prepare_request(payload)

    if prepared.callback_url:
        job_id = str(uuid.uuid4())
        task = asyncio.create_task(_run_callback_job(job_id, prepared))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        logger.info(
            "checkout_link_job_accepted job_id=%s plan=%s country=%s",
            job_id,
            prepared.plan,
            prepared.country,
        )
        accepted = CheckoutLinkAcceptedResponse(
            job_id=job_id,
            status="pending",
            callback_url=prepared.callback_url,
            plan=str(prepared.plan),
            country=prepared.country,
        )
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content=accepted.model_dump(),
            headers={"Cache-Control": "no-store"},
        )

    result = await _execute_checkout_link(prepared)
    response.headers["Cache-Control"] = "no-store"
    return result


__all__ = [
    "CheckoutLinkAcceptedResponse",
    "CheckoutLinkCallbackError",
    "CheckoutLinkCallbackPayload",
    "CheckoutLinkRequest",
    "CheckoutLinkResponse",
    "router",
]
