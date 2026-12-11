"""gpt-subscribe-studio 对外接口客户端（SDK + CLI）。

既可作为 Python 模块导入集成，也可命令行直接调用并支持 `-o` 保存输出到文件：
  python client.py checkout-link --session-file session.json --country US --plan plus -o result.json
  python client.py checkout-link --session '{"accessToken":"..."}' --country JP --plan go --save-session session.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Union

import httpx

DEFAULT_BASE_URL = os.environ.get("GSS_API_BASE_URL", "http://127.0.0.1:18120")
DEFAULT_TIMEOUT = 120.0


class StudioAPIError(RuntimeError):
    """服务端返回非 2xx 响应时抛出。"""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        code: Optional[str] = None,
        body: Any = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.body = body
        detail = f"[{status_code}]"
        if code:
            detail += f" {code}:"
        super().__init__(f"{detail} {message}")


class StudioClient:
    """可扩展的 gpt-subscribe-studio HTTP 客户端。"""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "StudioClient":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        url = path if self._client.base_url else f"{self.base_url}{path}"
        response = self._client.request(
            method,
            url,
            json=json_body,
            params=params,
            headers=headers,
            timeout=self.timeout,
        )
        try:
            data = response.json()
        except ValueError:
            data = response.text

        if response.status_code >= 400:
            code = None
            message = response.reason_phrase or f"HTTP {response.status_code}"
            if isinstance(data, dict):
                detail = data.get("detail")
                if isinstance(detail, dict):
                    code = str(detail.get("code")) if detail.get("code") is not None else None
                    message = str(detail.get("message") or message)
                elif isinstance(detail, str):
                    message = detail
                elif isinstance(data.get("message"), str):
                    message = data["message"]
            elif isinstance(data, str) and data.strip():
                message = data.strip()[:300]
            raise StudioAPIError(response.status_code, message, code=code, body=data)
        return data

    def health(self) -> Dict[str, Any]:
        """检查服务端健康状态。"""
        return self._request("GET", "/api/health")

    def checkout_link(
        self,
        *,
        session: Union[str, Dict[str, Any]],
        country: str,
        plan: str,
        promo: bool = False,
        promo_code: str = "",
        promo_campaign_id: str = "",
        workspace_name: str = "",
        seat_quantity: Optional[int] = None,
        price_interval: str = "month",
        proxy: Optional[str] = None,
        callback_url: Optional[str] = None,
        callback_headers: Optional[Dict[str, str]] = None,
        callback_metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """调用 POST /api/checkout-link：未传 callback_url 时同步返回付款链接，传入时返回 202 任务受理信息。"""
        payload: Dict[str, Any] = {
            "session": session,
            "country": country,
            "plan": plan,
            "promo": promo,
            "promo_code": promo_code,
            "promo_campaign_id": promo_campaign_id,
            "workspace_name": workspace_name,
            "price_interval": price_interval,
        }
        if seat_quantity is not None:
            payload["seat_quantity"] = seat_quantity
        if proxy:
            payload["proxy"] = proxy
        if callback_url:
            payload["callback_url"] = callback_url
        if callback_headers:
            payload["callback_headers"] = callback_headers
        if callback_metadata is not None:
            payload["callback_metadata"] = callback_metadata
        return self._request("POST", "/api/checkout-link", json_body=payload)


def _load_session_arg(session_raw: Optional[str], session_file: Optional[str]) -> Union[str, Dict[str, Any]]:
    if session_raw and session_file:
        raise ValueError("--session 与 --session-file 只能二选一")
    if session_file:
        text = sys.stdin.read() if session_file == "-" else Path(session_file).read_text(encoding="utf-8")
    elif session_raw:
        text = session_raw
    else:
        raise ValueError("请提供 --session 或 --session-file")
    stripped = text.strip()
    if not stripped:
        raise ValueError("session 内容为空")
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return stripped


def _write_json(data: Any, *, output: Optional[str], compact: bool) -> None:
    rendered = json.dumps(
        data,
        ensure_ascii=False,
        indent=None if compact else 2,
        separators=(",", ":") if compact else None,
    )
    if output:
        out_path = Path(output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)


def _build_parser() -> argparse.ArgumentParser:
    root_common = argparse.ArgumentParser(add_help=False)
    root_common.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"服务地址（默认读取 GSS_API_BASE_URL 或 {DEFAULT_BASE_URL}）",
    )
    root_common.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="请求超时秒数（默认 120）")
    root_common.add_argument("-o", "--output", default=None, help="将 JSON 响应保存到指定文件（类似 curl -o）")
    root_common.add_argument("--compact", action="store_true", help="输出紧凑单行 JSON")

    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--base-url", default=argparse.SUPPRESS, help="服务地址")
    sub_common.add_argument("--timeout", type=float, default=argparse.SUPPRESS, help="请求超时秒数")
    sub_common.add_argument("-o", "--output", default=argparse.SUPPRESS, help="将 JSON 响应保存到指定文件（类似 curl -o）")
    sub_common.add_argument("--compact", action="store_true", default=argparse.SUPPRESS, help="输出紧凑单行 JSON")

    parser = argparse.ArgumentParser(
        prog="client.py",
        description="gpt-subscribe-studio 对外接口调用工具",
        parents=[root_common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("health", parents=[sub_common], help="检查服务健康状态 (GET /api/health)")

    p_link = sub.add_parser(
        "checkout-link",
        parents=[sub_common],
        help="生成付款链接并返回刷新后的 new_session (POST /api/checkout-link)",
    )
    p_link.add_argument("--session", default=None, help="session JSON 字符串或裸 token")
    p_link.add_argument("--session-file", default=None, help="从文件读取 session（传 - 表示 stdin）")
    p_link.add_argument("--country", required=True, help="2 位国家代码，如 US / JP / NG")
    p_link.add_argument(
        "--plan",
        required=True,
        choices=["plus", "go", "pro_lite", "pro", "pro_max", "team"],
        help="目标套餐",
    )
    p_link.add_argument("--promo", action="store_true", help="启用促销计费模式")
    p_link.add_argument("--promo-code", default="", help="优惠码")
    p_link.add_argument("--promo-campaign-id", default="", help="促销活动 ID")
    p_link.add_argument("--workspace-name", default="", help="Team 工作区名称")
    p_link.add_argument("--seat-quantity", type=int, default=None, help="席位数（Team 仅支持 1）")
    p_link.add_argument("--price-interval", choices=["month", "year"], default="month", help="计费周期")
    p_link.add_argument("--proxy", default=None, help="覆盖本次请求的出口代理")
    p_link.add_argument("--callback-url", default=None, help="异步回调 URL；传入后接口立即返回 202，完成后 POST 结果到该地址")
    p_link.add_argument(
        "--callback-header",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="回调时附带的自定义请求头，可重复传入（如 --callback-header Authorization='Bearer xxx'）",
    )
    p_link.add_argument(
        "--callback-metadata",
        default=None,
        help="回调时原样透传的 JSON 对象字符串（如 '{\"order_id\":\"123\"}'）",
    )
    p_link.add_argument(
        "--save-session",
        default=None,
        help="同步模式下若服务端刷新了 session，自动将 new_session（JSON 对象）写入该文件",
    )
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    http_client: Optional[httpx.Client] = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        with StudioClient(args.base_url, timeout=args.timeout, http_client=http_client) as client:
            if args.command == "health":
                result = client.health()
            elif args.command == "checkout-link":
                session_val = _load_session_arg(args.session, args.session_file)
                cb_headers: Optional[Dict[str, str]] = None
                if args.callback_header:
                    cb_headers = {}
                    for item in args.callback_header:
                        if "=" not in item:
                            raise ValueError(f"--callback-header 格式应为 KEY=VALUE: {item}")
                        k, v = item.split("=", 1)
                        cb_headers[k.strip()] = v.strip()
                cb_metadata: Optional[Dict[str, Any]] = None
                if args.callback_metadata:
                    try:
                        parsed_meta = json.loads(args.callback_metadata)
                    except json.JSONDecodeError as exc:
                        raise ValueError(f"--callback-metadata 不是有效 JSON: {exc}") from exc
                    if not isinstance(parsed_meta, dict):
                        raise ValueError("--callback-metadata 必须是 JSON 对象")
                    cb_metadata = parsed_meta
                result = client.checkout_link(
                    session=session_val,
                    country=args.country,
                    plan=args.plan,
                    promo=args.promo,
                    promo_code=args.promo_code,
                    promo_campaign_id=args.promo_campaign_id,
                    workspace_name=args.workspace_name,
                    seat_quantity=args.seat_quantity,
                    price_interval=args.price_interval,
                    proxy=args.proxy,
                    callback_url=args.callback_url,
                    callback_headers=cb_headers,
                    callback_metadata=cb_metadata,
                )
                if args.save_session and result.get("session_refreshed") and isinstance(result.get("new_session"), dict):
                    save_path = Path(args.save_session)
                    save_path.parent.mkdir(parents=True, exist_ok=True)
                    save_path.write_text(
                        json.dumps(result["new_session"], ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
            else:
                parser.error(f"未知子命令: {args.command}")
                return 2
    except ValueError as exc:
        print(f"参数错误: {exc}", file=sys.stderr)
        return 2
    except StudioAPIError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"请求失败: {exc}", file=sys.stderr)
        return 1

    _write_json(result, output=args.output, compact=args.compact)
    return 0


__all__ = ["DEFAULT_BASE_URL", "StudioAPIError", "StudioClient", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
