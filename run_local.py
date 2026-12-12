#!/usr/bin/env python3
"""跨平台本地启动脚本（Windows / macOS / Linux）：自动切换 .venv、挂载前端并启动管理端服务。"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV_DIR = ROOT / ".venv"
SRC_DIRS = [
    ROOT / "packages" / "contracts" / "src",
    ROOT / "packages" / "core" / "src",
    ROOT / "services" / "account" / "src",
    ROOT / "services" / "checkout" / "src",
    ROOT / "services" / "payment" / "src",
    ROOT / "services" / "api" / "src",
    ROOT / "services" / "orchestrator" / "src",
]


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def _venv_python() -> Path:
    if os.name == "nt":
        return VENV_DIR / "Scripts" / "python.exe"
    for name in ("python", "python3"):
        candidate = VENV_DIR / "bin" / name
        if candidate.is_file():
            return candidate
    return VENV_DIR / "bin" / "python"


def _in_project_venv() -> bool:
    try:
        return Path(sys.prefix).resolve() == VENV_DIR.resolve()
    except OSError:
        return False


def _ensure_venv() -> None:
    """若当前不是项目 .venv 解释器，自动切入 .venv；无需外部 Shell 脚本包装。"""
    if _in_project_venv() or os.environ.get("GSS_VENV_REEXEC") == "1":
        return

    venv_py = _venv_python()
    if not venv_py.is_file():
        raise SystemExit(
            f"[gss] 未找到虚拟环境解释器：{venv_py}\n"
            "请先在项目根目录执行：uv sync --python 3.12"
        )

    env = os.environ.copy()
    env["GSS_VENV_REEXEC"] = "1"
    cmd = [str(venv_py), "-X", "utf8", str(Path(__file__).resolve()), *sys.argv[1:]]

    if os.name != "nt":
        # POSIX 原地替换当前进程，无父进程残留，Ctrl-C 直达 uvicorn。
        os.execve(str(venv_py), cmd, env)

    proc = subprocess.Popen(cmd, env=env)
    try:
        raise SystemExit(proc.wait())
    except KeyboardInterrupt:
        # Windows 控制台会将 CTRL_C_EVENT 同步投递给子进程，等待其优雅退出。
        try:
            raise SystemExit(proc.wait(timeout=5))
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                raise SystemExit(proc.wait(timeout=3))
            except subprocess.TimeoutExpired:
                proc.kill()
                raise SystemExit(130)


def _parse_dotenv_line(raw_line: str) -> tuple[str, str] | None:
    line = raw_line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("export "):
        line = line[7:].lstrip()
    if "=" not in line:
        return None

    key, raw_val = line.split("=", 1)
    key = key.strip()
    if not key:
        return None

    val = raw_val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
        quote = val[0]
        inner = val[1:-1]
        if quote == '"':
            inner = (
                inner.replace(r"\n", "\n")
                .replace(r"\r", "\r")
                .replace(r"\t", "\t")
                .replace(r"\"", '"')
                .replace(r"\\", "\\")
            )
        return key, inner

    # 未加引号的值允许行尾用 " #" 写注释
    comment_idx = val.find(" #")
    if comment_idx != -1:
        val = val[:comment_idx].rstrip()
    return key, val


def _load_dotenv(env_file: Path) -> int:
    """加载 .env 到当前进程环境；已存在的进程环境变量优先，不覆盖。"""
    if not env_file.is_file():
        return 0
    loaded = 0
    for raw_line in env_file.read_text(encoding="utf-8-sig").splitlines():
        parsed = _parse_dotenv_line(raw_line)
        if parsed is None:
            continue
        key, val = parsed
        if key not in os.environ:
            os.environ[key] = val
            loaded += 1
    return loaded


def _detect_local_ips() -> list[str]:
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if addr and not addr.startswith("127."):
                ips.add(addr)
    except OSError:
        pass
    return sorted(ips)


def _bootstrap_paths() -> None:
    for path in reversed(SRC_DIRS):
        text = str(path)
        if path.is_dir() and text not in sys.path:
            sys.path.insert(0, text)
    node_modules = ROOT / "node_modules"
    if node_modules.is_dir():
        existing = os.environ.get("NODE_PATH", "")
        parts = [p for p in existing.split(os.pathsep) if p]
        if str(node_modules) not in parts:
            os.environ["NODE_PATH"] = os.pathsep.join([str(node_modules), *parts])


def build_local_app(web_dir: Path):
    from fastapi.staticfiles import StaticFiles
    from gss_api.main import create_app

    app = create_app()
    if not (web_dir / "index.html").is_file():
        raise SystemExit(
            f"未找到前端构建产物：{web_dir / 'index.html'}\n"
            "请先在 apps/web 目录执行：npm run build"
        )
    app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")
    return app


def _print_access_urls(host: str, port: int) -> None:
    if host in {"0.0.0.0", "::"}:
        print(f"[gss] 本机访问: http://127.0.0.1:{port}", flush=True)
        for ip in _detect_local_ips():
            print(f"[gss] 局域网 / WSL 访问: http://{ip}:{port}", flush=True)
    else:
        print(f"[gss] 浏览器访问: http://{host}:{port}", flush=True)


def main() -> None:
    _ensure_utf8_stdio()
    _ensure_venv()

    parser = argparse.ArgumentParser(description="本地启动 gpt-subscribe-studio 管理端")
    parser.add_argument("--host", default=None, help="监听地址（默认读 GSS_BIND_HOST，否则 0.0.0.0）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认读 GSS_BIND_PORT，否则 18120）")
    parser.add_argument("--fake", action="store_true", help="启用离线模拟模式（不请求真实 ChatGPT）")
    parser.add_argument("--web-dir", default=str(ROOT / "apps" / "web" / "dist"), help="前端构建目录")
    parser.add_argument("--env-file", default=str(ROOT / ".env"), help="环境变量文件路径（默认项目根目录 .env）")
    args = parser.parse_args()

    env_file = Path(args.env_file)
    loaded_env_count = _load_dotenv(env_file)

    host = args.host or os.environ.get("GSS_BIND_HOST", "0.0.0.0")
    port = args.port if args.port is not None else int(os.environ.get("GSS_BIND_PORT", "18120"))

    if args.fake:
        os.environ["GSS_USE_FAKE"] = "1"
    os.environ.setdefault("GSS_BROWSER_IDENTITY_MODE", "permissive")

    os.chdir(ROOT)
    _bootstrap_paths()

    import uvicorn

    app = build_local_app(Path(args.web_dir))
    mode = "离线模拟模式 (--fake)" if os.environ.get("GSS_USE_FAKE", "").lower() in {"1", "true", "yes"} else "真实提链模式"
    print(f"[gss] {mode} | Python: {sys.executable}", flush=True)
    if loaded_env_count:
        print(f"[gss] 已加载环境文件: {env_file}（生效 {loaded_env_count} 项）", flush=True)
    print(f"[gss] 监听地址: {host}:{port}（按 Ctrl-C 停止）", flush=True)
    _print_access_urls(host, port)
    try:
        uvicorn.run(
            app,
            host=host,
            port=port,
            timeout_graceful_shutdown=3,
        )
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
