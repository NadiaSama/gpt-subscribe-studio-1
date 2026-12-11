"""无状态付款链接生成接口：传入 session、国家、套餐，返回付款链接及刷新后的 new_session。"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, Literal, Optional, Union

from fastapi import APIRouter, Response, status
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from gss_contracts import AccountSource, BillingMode, CardSource, Mode, Plan
from gss_contracts.errors import DomainError, ErrorCode
from gss_core.chatgpt import ChatGPTClient
from gss_core.config import load_settings
from gss_core.countries import is_supported, normalize_country
from gss_core.proxies import align_proxy_region, configured_proxy, session_proxy
from gss_core.redaction import redact_sensitive
from gss_core.session_token import parse_session_bundle

from ..runtime import build_pipeline
from ..schemas import ErrorOut
from .orders import _create_checkout_with_retry, _error, _from_domain

router = APIRouter(prefix="/api", tags=["checkout-link"])
logger = logging.getLogger("gss.checkout_link")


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


def _session_object(raw: str) -> Dict[str, Any]:
    parsed = json.loads(raw)
    if isinstance(parsed, dict):
        return parsed
    raise ValueError("刷新后的 session 不是有效的 JSON 对象")


@router.post(
    "/checkout-link",
    response_model=CheckoutLinkResponse,
    responses={400: {"model": ErrorOut}, 401: {"model": ErrorOut}, 503: {"model": ErrorOut}},
)
async def create_checkout_link(
    payload: CheckoutLinkRequest,
    response: Response,
) -> CheckoutLinkResponse:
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

    exchanged_session = False
    if not bundle.access_token and bundle.session_token:
        client = ChatGPTClient.from_raw_session(raw_session, proxy=exit_proxy)
        try:
            client.apply_region_defaults(country)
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
        bundle.access_token = client.access_token
        raw_session = client.export_session()
        exchanged_session = True

    if not bundle.access_token:
        raise _error(status.HTTP_401_UNAUTHORIZED, ErrorCode.INVALID_SESSION, "JSON 中没有 accessToken")

    mode = Mode(
        account_source=AccountSource.CUSTOMER_SESSION,
        card_source=CardSource.CUSTOMER,
        billing_mode=billing_mode,
        risk_acknowledged=billing_mode is BillingMode.PROMO,
    )
    pipeline = build_pipeline()
    try:
        checkout, _ = await _create_checkout_with_retry(
            pipeline,
            proxy=exit_proxy or "",
            max_proxy_attempts=1 if plan is Plan.TEAM else 3,
            session=raw_session,
            plan=plan,
            billing_country=country,
            mode=mode,
            promo_code=payload.promo_code.strip(),
            promo_campaign_id=payload.promo_campaign_id.strip(),
            workspace_name=payload.workspace_name.strip(),
            seat_quantity=seats,
            price_interval=payload.price_interval,
        )
    except DomainError as exc:
        raise _from_domain(exc)

    did_refresh = exchanged_session or bool(checkout.session_refreshed)
    new_session_raw = (checkout.refreshed_session or raw_session) if did_refresh else None
    new_session = _session_object(new_session_raw) if new_session_raw else None

    logger.info(
        "checkout_link_created plan=%s country=%s kind=%s session_refreshed=%s",
        plan,
        country,
        checkout.checkout_kind,
        did_refresh,
    )
    response.headers["Cache-Control"] = "no-store"
    return CheckoutLinkResponse(
        checkout_url=checkout.checkout_url,
        checkout_session_id=checkout.checkout_session_id,
        checkout_kind=checkout.checkout_kind or "custom",
        plan=str(plan),
        country=country,
        amount=str(checkout.amount) if checkout.amount is not None else None,
        currency=checkout.currency,
        session_refreshed=did_refresh,
        new_session=new_session,
    )


__all__ = ["CheckoutLinkRequest", "CheckoutLinkResponse", "router"]
