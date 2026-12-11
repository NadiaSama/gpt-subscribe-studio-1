"""gpt-subscribe-studio 对外接口客户端（SDK + CLI + E2E 测试工具）。

既可作为 Python 模块导入集成，也可命令行直接调用并支持 `-o` 保存输出到文件：
  python client.py checkout-link --session-file session.json --country US --plan plus -o result.json
  python client.py checkout-link --session '{"accessToken":"..."}' --country JP --plan go --save-session session.json
  python client.py e2e --session-file tmp/session.json --country US --card-type gpt_plus -o tmp/e2e_result.json
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse

import httpx

_REPO_ROOT = Path(__file__).resolve().parent
_CORE_SRC = _REPO_ROOT / "packages" / "core" / "src"
if _CORE_SRC.is_dir() and str(_CORE_SRC) not in sys.path:
    sys.path.insert(0, str(_CORE_SRC))

from gss_core.checkout_crypto import decrypt_json, encrypt_json, generate_key_hex

DEFAULT_BASE_URL = os.environ.get("GSS_API_BASE_URL", "http://127.0.0.1:18120")
DEFAULT_TIMEOUT = 120.0
DEFAULT_WAIT_TIMEOUT = 180.0
CARD_TYPES = ("gpt_plus", "gpt_go", "gpt_pro_5x", "gpt_pro_20x", "gpt_pro_500")
_MAX_CALLBACK_BODY_BYTES = 5 * 1024 * 1024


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
        content: Optional[bytes] = None,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        url = path if self._client.base_url else f"{self.base_url}{path}"
        request_kwargs: Dict[str, Any] = {
            "params": params,
            "headers": headers,
            "timeout": self.timeout,
        }
        if content is not None:
            request_kwargs["content"] = content
        elif json_body is not None:
            request_kwargs["json"] = json_body
        response = self._client.request(method, url, **request_kwargs)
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
                elif isinstance(data.get("error"), str):
                    code = data["error"]
                    message = data["error"]
            elif isinstance(data, str) and data.strip():
                message = data.strip()[:300]
            raise StudioAPIError(response.status_code, message, code=code, body=data)
        return data

    def health(self) -> Dict[str, Any]:
        """检查服务端健康状态（GET /api/health）。"""
        return self._request("GET", "/api/health")

    def service_health(self) -> Dict[str, Any]:
        """检查结账服务接口健康状态（GET /health）。"""
        return self._request("GET", "/health")

    def checkout_service(
        self,
        *,
        session: Dict[str, Any],
        country: str,
        callback_url: str,
        service_key: str,
        card_type: str = "gpt_plus",
        plan_name: Optional[str] = None,
        currency: Optional[str] = None,
        request_id: Optional[str] = None,
        task_id: Optional[str] = None,
        deadline_ms: Optional[int] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """调用最新加密接口 POST /checkout，返回 ``(ack_response, request_payload)``。"""
        now_ms = int(time.time() * 1000)
        req_payload: Dict[str, Any] = {
            "requestId": request_id or f"cks_{uuid.uuid4().hex}",
            "taskId": task_id or f"tsk_{uuid.uuid4().hex[:12]}",
            "cardType": card_type,
            "country": country,
            "session": session,
            "callbackUrl": callback_url,
        }
        if plan_name:
            req_payload["planName"] = plan_name
        if currency:
            req_payload["currency"] = currency
        if deadline_ms is not None:
            req_payload["deadline"] = int(deadline_ms)

        envelope = {
            "ts": now_ms,
            "nonce": str(uuid.uuid4()),
            "request": req_payload,
        }
        ciphertext = encrypt_json(envelope, service_key)
        ack = self._request(
            "POST",
            "/checkout",
            content=ciphertext.encode("utf-8"),
            headers={"Content-Type": "text/plain"},
        )
        return ack, req_payload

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


class _CallbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class LocalCallbackServer:
    """本地 AES-256-GCM 回调接收器，用于 E2E 等待 POST /checkout 异步结果。"""

    def __init__(
        self,
        service_key: str,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        path: str = "/callback",
        expected_request_id: Optional[str] = None,
    ) -> None:
        self._service_key = service_key
        self._host = host
        self._port = int(port)
        self._path = path if path.startswith("/") else f"/{path}"
        self._expected_request_id = expected_request_id
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._envelope: Optional[Dict[str, Any]] = None
        self._errors: list[str] = []
        self._httpd: Optional[_CallbackHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        if self._httpd is None:
            raise RuntimeError("回调服务尚未启动")
        bound_port = self._httpd.server_address[1]
        return f"http://{self._host}:{bound_port}{self._path}"

    @property
    def errors(self) -> list[str]:
        with self._lock:
            return list(self._errors)

    def start(self) -> "LocalCallbackServer":
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                req_path = urlparse(self.path).path
                if req_path != owner._path:
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                    return
                if length <= 0 or length > _MAX_CALLBACK_BODY_BYTES:
                    self._send_json(400, {"ok": False, "error": "invalid_body_length"})
                    return
                raw = self.rfile.read(length)
                try:
                    envelope = decrypt_json(raw.decode("utf-8").strip(), owner._service_key)
                except Exception as exc:  # noqa: BLE001
                    with owner._lock:
                        owner._errors.append(f"回调解密失败: {exc}")
                    self._send_json(401, {"ok": False, "error": "decrypt_failed"})
                    return
                if not isinstance(envelope, dict) or not isinstance(envelope.get("result"), dict):
                    with owner._lock:
                        owner._errors.append("回调信封缺少 result 对象")
                    self._send_json(400, {"ok": False, "error": "invalid_envelope"})
                    return
                result_obj = envelope["result"]
                if owner._expected_request_id and result_obj.get("requestId") != owner._expected_request_id:
                    with owner._lock:
                        owner._errors.append(
                            f"忽略不匹配的 requestId: {result_obj.get('requestId')}"
                        )
                    self._send_json(200, {"ok": True, "ignored": True})
                    return
                with owner._lock:
                    owner._envelope = envelope
                owner._event.set()
                self._send_json(200, {"ok": True})

        self._httpd = _CallbackHTTPServer((self._host, self._port), _Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
            name="gss-e2e-callback",
        )
        self._thread.start()
        return self

    def wait(self, timeout: float) -> Optional[Dict[str, Any]]:
        if not self._event.wait(timeout=timeout):
            return None
        with self._lock:
            return self._envelope

    def close(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> "LocalCallbackServer":
        return self.start()

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


class _ManagedLocalServer:
    """按需拉起本地 run_local.py 并在退出时清理。"""

    def __init__(
        self,
        *,
        base_url: str,
        service_key: str,
        fake: bool = False,
        startup_timeout: float = 20.0,
    ) -> None:
        parsed = urlparse(base_url)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or (443 if parsed.scheme == "https" else 18120)
        self.base_url = f"http://{self.host}:{self.port}"
        self.service_key = service_key
        self.fake = fake
        self.startup_timeout = startup_timeout
        self._proc: Optional[subprocess.Popen[str]] = None

    def __enter__(self) -> "_ManagedLocalServer":
        cmd = [
            sys.executable,
            str(_REPO_ROOT / "run_local.py"),
            "--host",
            self.host,
            "--port",
            str(self.port),
        ]
        if self.fake:
            cmd.append("--fake")
        env = os.environ.copy()
        env["CHECKOUT_SERVICE_KEY"] = self.service_key
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(_REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.monotonic() + self.startup_timeout
        health_url = f"{self.base_url}/health"
        last_err = ""
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                output = (self._proc.stdout.read() if self._proc.stdout else "").strip()
                raise RuntimeError(
                    f"本地服务启动失败（exit={self._proc.returncode}）：{output[-500:]}"
                )
            try:
                resp = httpx.get(health_url, timeout=1.0)
                if resp.status_code == 200 and resp.json().get("ok") is True:
                    return self
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)
            time.sleep(0.2)
        self.__exit__(None, None, None)
        raise RuntimeError(f"等待本地服务就绪超时（{self.startup_timeout}s）：{last_err}")

    def __exit__(self, *exc_info: Any) -> None:
        if self._proc is None:
            return
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=2.0)
        if self._proc.stdout is not None:
            self._proc.stdout.close()
        self._proc = None


def run_e2e_checkout(
    *,
    client: StudioClient,
    session: Dict[str, Any],
    service_key: str,
    country: str = "US",
    card_type: str = "gpt_plus",
    plan_name: Optional[str] = None,
    currency: Optional[str] = None,
    request_id: Optional[str] = None,
    task_id: Optional[str] = None,
    callback_host: str = "127.0.0.1",
    callback_port: int = 0,
    wait_timeout: float = DEFAULT_WAIT_TIMEOUT,
) -> Dict[str, Any]:
    """执行完整 E2E：起本地回调服务 → 调加密 POST /checkout → 等回调解密并汇总结果。"""
    req_id = request_id or f"cks_{uuid.uuid4().hex}"
    tsk_id = task_id or f"tsk_{uuid.uuid4().hex[:12]}"
    started = time.monotonic()

    health = client.service_health()
    if not isinstance(health, dict) or health.get("ok") is not True:
        raise RuntimeError(f"服务端 /health 状态异常: {health!r}")

    with LocalCallbackServer(
        service_key,
        host=callback_host,
        port=callback_port,
        expected_request_id=req_id,
    ) as cb_server:
        deadline_ms = int(time.time() * 1000) + int(wait_timeout * 1000)
        ack, req_payload = client.checkout_service(
            session=session,
            country=country,
            callback_url=cb_server.url,
            service_key=service_key,
            card_type=card_type,
            plan_name=plan_name,
            currency=currency,
            request_id=req_id,
            task_id=tsk_id,
            deadline_ms=deadline_ms,
        )
        envelope = cb_server.wait(timeout=wait_timeout)
        elapsed = round(time.monotonic() - started, 3)

        if envelope is None:
            return {
                "ok": False,
                "requestId": req_payload["requestId"],
                "taskId": req_payload["taskId"],
                "cardType": card_type,
                "country": country,
                "callbackUrl": cb_server.url,
                "accepted": ack,
                "elapsedSeconds": elapsed,
                "checkoutUrl": None,
                "sessionRefreshed": False,
                "session": session,
                "error": {
                    "code": "callback_timeout",
                    "message": f"等待回调超时（{wait_timeout}s）",
                    "callbackErrors": cb_server.errors,
                },
            }

        cb_result = envelope.get("result") or {}
        refreshed_session = cb_result.get("session")
        session_refreshed = isinstance(refreshed_session, dict) and bool(refreshed_session)
        summary: Dict[str, Any] = {
            "ok": bool(cb_result.get("ok")),
            "requestId": cb_result.get("requestId", req_payload["requestId"]),
            "taskId": cb_result.get("taskId", req_payload["taskId"]),
            "cardType": card_type,
            "country": country,
            "callbackUrl": cb_server.url,
            "accepted": ack,
            "elapsedSeconds": elapsed,
            "checkoutUrl": cb_result.get("checkoutUrl"),
            "sessionRefreshed": session_refreshed,
            "session": refreshed_session if session_refreshed else session,
            "callbackMeta": {
                "ts": envelope.get("ts"),
                "nonce": envelope.get("nonce"),
            },
        }
        if not summary["ok"]:
            summary["error"] = {
                "code": cb_result.get("code"),
                "message": cb_result.get("message"),
            }
        return summary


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

    p_e2e = sub.add_parser(
        "e2e",
        parents=[sub_common],
        help="端到端测试最新加密接口 POST /checkout：起本地回调服务，等待结果并汇总 checkoutUrl 与 session JSON",
    )
    p_e2e.add_argument("--session", default=None, help="session JSON 字符串")
    p_e2e.add_argument("--session-file", default=None, help="从文件读取 session JSON（传 - 表示 stdin）")
    p_e2e.add_argument("--country", default="US", help="2 位国家代码（默认 US）")
    p_e2e.add_argument(
        "--card-type",
        default="gpt_plus",
        choices=list(CARD_TYPES),
        help="卡密/套餐类型（默认 gpt_plus）",
    )
    p_e2e.add_argument("--plan-name", default=None, help="可选，显式指定 planName（如 chatgptplusplan）")
    p_e2e.add_argument("--currency", default=None, help="可选，期望结账币种（如 USD）")
    p_e2e.add_argument(
        "--key",
        default=None,
        help="AES-256-GCM 共享密钥（默认读取 CHECKOUT_SERVICE_KEY；配合 --start-server 时若未指定则自动生成）",
    )
    p_e2e.add_argument("--request-id", default=None, help="可选，自定义 requestId")
    p_e2e.add_argument("--task-id", default=None, help="可选，自定义 taskId")
    p_e2e.add_argument("--callback-host", default="127.0.0.1", help="本地回调监听地址（默认 127.0.0.1）")
    p_e2e.add_argument("--callback-port", type=int, default=0, help="本地回调监听端口（默认 0 自动分配空闲端口）")
    p_e2e.add_argument(
        "--wait-timeout",
        type=float,
        default=DEFAULT_WAIT_TIMEOUT,
        help=f"等待回调的最大秒数（默认 {int(DEFAULT_WAIT_TIMEOUT)}）",
    )
    p_e2e.add_argument(
        "--start-server",
        action="store_true",
        help="自动在本地启动 run_local.py 进行测试并在结束后关闭",
    )
    p_e2e.add_argument(
        "--fake",
        action="store_true",
        help="配合 --start-server 使用，以离线模拟模式启动本地服务",
    )
    p_e2e.add_argument(
        "--save-session",
        default=None,
        help="将最终可用的 session JSON 单独写入该文件（若服务端有刷新则写入刷新后的 session）",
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
            elif args.command == "e2e":
                session_val = _load_session_arg(args.session, args.session_file)
                if not isinstance(session_val, dict):
                    raise ValueError("POST /checkout 要求 session 必须是 JSON 对象")
                service_key = (args.key or os.environ.get("CHECKOUT_SERVICE_KEY") or "").strip()
                if not service_key:
                    if args.start_server:
                        service_key = generate_key_hex()
                    else:
                        raise ValueError("请通过 --key 或环境变量 CHECKOUT_SERVICE_KEY 提供共享密钥（或使用 --start-server 自动生成）")

                if args.start_server:
                    with _ManagedLocalServer(
                        base_url=args.base_url,
                        service_key=service_key,
                        fake=args.fake,
                    ) as srv:
                        with StudioClient(srv.base_url, timeout=args.timeout, http_client=http_client) as managed_client:
                            result = run_e2e_checkout(
                                client=managed_client,
                                session=session_val,
                                service_key=service_key,
                                country=args.country,
                                card_type=args.card_type,
                                plan_name=args.plan_name,
                                currency=args.currency,
                                request_id=args.request_id,
                                task_id=args.task_id,
                                callback_host=args.callback_host,
                                callback_port=args.callback_port,
                                wait_timeout=args.wait_timeout,
                            )
                else:
                    result = run_e2e_checkout(
                        client=client,
                        session=session_val,
                        service_key=service_key,
                        country=args.country,
                        card_type=args.card_type,
                        plan_name=args.plan_name,
                        currency=args.currency,
                        request_id=args.request_id,
                        task_id=args.task_id,
                        callback_host=args.callback_host,
                        callback_port=args.callback_port,
                        wait_timeout=args.wait_timeout,
                    )
                if args.save_session and isinstance(result.get("session"), dict):
                    save_path = Path(args.save_session)
                    save_path.parent.mkdir(parents=True, exist_ok=True)
                    save_path.write_text(
                        json.dumps(result["session"], ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                _write_json(result, output=args.output, compact=args.compact)
                return 0 if result.get("ok") else 1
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
    except RuntimeError as exc:
        print(f"运行失败: {exc}", file=sys.stderr)
        return 1

    _write_json(result, output=args.output, compact=args.compact)
    return 0


__all__ = [
    "CARD_TYPES",
    "DEFAULT_BASE_URL",
    "LocalCallbackServer",
    "StudioAPIError",
    "StudioClient",
    "main",
    "run_e2e_checkout",
]


if __name__ == "__main__":
    raise SystemExit(main())
