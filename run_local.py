"""本地一键启动脚本：自动配置模块路径、挂载前端产物并启动管理端服务。"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC_DIRS = [
    ROOT / "packages" / "contracts" / "src",
    ROOT / "packages" / "core" / "src",
    ROOT / "services" / "account" / "src",
    ROOT / "services" / "checkout" / "src",
    ROOT / "services" / "payment" / "src",
    ROOT / "services" / "api" / "src",
    ROOT / "services" / "orchestrator" / "src",
]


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


def main() -> None:
    parser = argparse.ArgumentParser(description="本地启动 gpt-subscribe-studio 管理端")
    parser.add_argument("--host", default=os.environ.get("GSS_BIND_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GSS_BIND_PORT", "18120")))
    parser.add_argument("--fake", action="store_true", help="启用离线模拟模式（不请求真实 ChatGPT）")
    parser.add_argument("--web-dir", default=str(ROOT / "apps" / "web" / "dist"), help="前端构建目录")
    args = parser.parse_args()

    if args.fake:
        os.environ["GSS_USE_FAKE"] = "1"
    os.environ.setdefault("GSS_BROWSER_IDENTITY_MODE", "permissive")

    os.chdir(ROOT)
    _bootstrap_paths()

    import uvicorn

    app = build_local_app(Path(args.web_dir))
    mode = "离线模拟模式 (--fake)" if os.environ.get("GSS_USE_FAKE", "").lower() in {"1", "true", "yes"} else "真实提链模式"
    print(f"[gss] {mode}")
    print(f"[gss] 浏览器访问: http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
