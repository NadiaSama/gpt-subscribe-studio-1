#!/usr/bin/env python3
"""同步与运维远程 Mac 上的 gpt-subscribe-studio (gss-api)。

常用命令：
    python scripts/gss_remote.py emanon check              # 只读检查：远端状态、/health、本地与远端文件差异
    python scripts/gss_remote.py emanon sync --dry-run     # 仅查看将同步哪些文件，不做修改
    python scripts/gss_remote.py emanon sync               # 备份旧文件 → 增量同步差异文件 → 重启并验收 /health
    python scripts/gss_remote.py emanon sync --build-web   # 先本地构建 apps/web，再增量同步
    python scripts/gss_remote.py emanon restart            # 重启远端 local.gss.api 并验收 /health
    python scripts/gss_remote.py emanon logs -n 80         # 查看远端 api.log / api.err.log 最近日志
    python scripts/gss_remote.py emanon test --session-file session.json  # 用本地 session 远程测 POST /checkout 能否出链接

连接配置：
    读取仓库根目录 `.env`（或 `.env.local`）中的 `[<主机名>]` 段：
        [emanon]
        host=10.31.31.112
        user=emanon
        port=22
        password=...          # 可选；不填则走 SSH 公钥（BatchMode=yes）
        proxy=...             # 可选；默认 Windows 用 Git 的 connect.exe -S 127.0.0.1:7897，POSIX 用 nc -X 5 -x 127.0.0.1:7897

安全边界：
    所有操作仅限远端 ~/gss/ 目录与 LaunchAgent `local.gss.api`，绝不覆盖远端 .env、config/、data/、logs/、
    .venv/、node_modules/、start.sh，也不触碰同机其他服务（cloudflared、redeem-agent、sub 等）。
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
ENV_CANDIDATES = (ROOT / ".env", ROOT / ".env.local")

REMOTE_GSS_ROOT = "/Users/emanon/gss"
REMOTE_APP_DIR = f"{REMOTE_GSS_ROOT}/app"
REMOTE_LOG_DIR = f"{REMOTE_GSS_ROOT}/logs"
REMOTE_BACKUP_DIR = f"{REMOTE_GSS_ROOT}/backups"
REMOTE_LAUNCHD_LABEL = "local.gss.api"
REMOTE_HEALTH_URL = "http://127.0.0.1:18120/health"

SKIP_PARTS = {"__pycache__", ".pytest_cache", ".venv", "node_modules", ".mypy_cache", ".DS_Store"}
SKIP_SUFFIXES = {".pyc", ".pyo"}

# 本地目录/文件 -> 远端 ~/gss/app 下的相对路径
SYNC_TREES: Tuple[Tuple[Path, str], ...] = (
    (ROOT / "packages", "packages"),
    (ROOT / "services", "services"),
    (ROOT / "apps" / "web" / "dist", "web"),
)
SYNC_FILES: Tuple[Tuple[Path, str], ...] = (
    (ROOT / "deploy" / "server" / "app.py", "app.py"),
    (ROOT / "deploy" / "server" / "login.html", "login.html"),
    (ROOT / "deploy" / "server" / "requirements.txt", "requirements.txt"),
)


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def die(msg: str, code: int = 1) -> None:
    print(f"✗ {msg}", file=sys.stderr)
    raise SystemExit(code)


def read_section(name: str) -> Dict[str, str]:
    conf: Dict[str, str] = {}
    found_file = False
    for path in ENV_CANDIDATES:
        if not path.is_file():
            continue
        found_file = True
        current: Optional[str] = None
        for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                current = line[1:-1].strip()
                continue
            if current == name and "=" in line:
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip()
    if not found_file:
        die("仓库根目录找不到 .env 或 .env.local")
    if not conf.get("host") or not conf.get("user"):
        die(f".env 中缺少 [{name}] 段的 host / user 配置")
    return conf


def _default_proxy_command() -> str:
    if os.name == "nt":
        for candidate in (
            r"C:/Progra~1/Git/mingw64/bin/connect.exe",
            r"C:/Program Files/Git/mingw64/bin/connect.exe",
        ):
            if Path(candidate).is_file():
                return f"{candidate} -S 127.0.0.1:7897 %h %p"
        connect_bin = shutil.which("connect")
        if connect_bin:
            return f"{connect_bin.replace(os.sep, '/')} -S 127.0.0.1:7897 %h %p"
    return "nc -X 5 -x 127.0.0.1:7897 %h %p"


class Remote:
    def __init__(self, name: str) -> None:
        self.name = name
        self.conf = read_section(name)
        self.user = self.conf["user"]
        self.host = self.conf["host"]
        self.port = self.conf.get("port", "22")
        self.password = self.conf.get("password", "")
        self.proxy = self.conf.get("proxy") or _default_proxy_command()
        self.target = f"{self.user}@{self.host}"

        self.gss_root = self.conf.get("gss_root", f"/Users/{self.user}/gss")
        self.app_dir = f"{self.gss_root}/app"
        self.log_dir = f"{self.gss_root}/logs"
        self.backup_dir = f"{self.gss_root}/backups"
        self.label = self.conf.get("launchd_label", REMOTE_LAUNCHD_LABEL)
        self.health_url = self.conf.get("health_url", REMOTE_HEALTH_URL)

        self._base = [
            "ssh",
            "-T",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=15",
            "-o", f"ProxyCommand={self.proxy}",
            "-p", self.port,
        ]
        if not self.password:
            self._base.extend(["-o", "BatchMode=yes"])
        self._base.append(self.target)

    def _run_with_auth(
        self,
        command: str,
        *,
        stdin: Optional[bytes] = None,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[bytes]:
        env = os.environ.copy()
        askpass_path: Optional[Path] = None
        try:
            if self.password:
                fd, tmp_name = tempfile.mkstemp(
                    prefix="gss_askpass_",
                    suffix=".cmd" if os.name == "nt" else ".sh",
                )
                askpass_path = Path(tmp_name)
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    if os.name == "nt":
                        # 用环境变量传密码，不把明文写进批处理文件
                        fh.write("@echo off\necho %GSS_SSH_PASS%\n")
                    else:
                        fh.write("#!/bin/sh\nprintf '%s\\n' \"$GSS_SSH_PASS\"\n")
                if os.name != "nt":
                    os.chmod(askpass_path, 0o700)
                env["GSS_SSH_PASS"] = self.password
                env["SSH_ASKPASS"] = str(askpass_path)
                env["SSH_ASKPASS_REQUIRE"] = "force"
                env["DISPLAY"] = "1"

            return subprocess.run(
                self._base + [command],
                input=stdin,
                capture_output=True,
                timeout=timeout,
                env=env,
            )
        finally:
            if askpass_path and askpass_path.exists():
                try:
                    askpass_path.unlink()
                except OSError:
                    pass

    def run(
        self,
        command: str,
        *,
        stdin: Optional[bytes] = None,
        timeout: int = 120,
        check: bool = True,
    ) -> str:
        res = self._run_with_auth(command, stdin=stdin, timeout=timeout)
        err_lines = [
            line
            for line in res.stderr.decode("utf-8", errors="replace").splitlines()
            if "xcode-select" not in line and "developer tools" not in line and line.strip()
        ]
        err = "\n".join(err_lines)
        if res.returncode == 255:
            die(f"连不上 {self.name}（{self.target}）：{err or 'SSH 连接失败（检查本地代理 127.0.0.1:7897 是否开启）'}")
        if check and res.returncode != 0:
            out_tail = res.stdout.decode("utf-8", errors="replace")[-500:]
            die(f"{self.name} 执行失败（exit {res.returncode}）：{err or out_tail}")
        return res.stdout.decode("utf-8", errors="replace")


def collect_local_files() -> Dict[str, Path]:
    """返回 {远端相对 app/ 的 POSIX 路径: 本地绝对路径}。"""
    mapping: Dict[str, Path] = {}
    for src_dir, arc_prefix in SYNC_TREES:
        if not src_dir.is_dir():
            die(f"本地缺少目录：{src_dir}")
        for p in sorted(src_dir.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(src_dir)
            if any(part in SKIP_PARTS for part in rel.parts):
                continue
            if p.suffix in SKIP_SUFFIXES:
                continue
            mapping[f"{arc_prefix}/{rel.as_posix()}"] = p
    for src_file, arc_name in SYNC_FILES:
        if not src_file.is_file():
            die(f"本地缺少文件：{src_file}")
        mapping[arc_name] = src_file
    return mapping


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_remote_hashes(remote: Remote, rel_paths: List[str]) -> Dict[str, Optional[str]]:
    py = f"{remote.app_dir}/.venv/bin/python"
    script = (
        "import hashlib, json, sys\n"
        "from pathlib import Path\n"
        "base = Path(sys.argv[1])\n"
        "rels = json.loads(sys.stdin.read())\n"
        "out = {}\n"
        "for r in rels:\n"
        "    p = base / r\n"
        "    if p.is_file():\n"
        "        out[r] = hashlib.sha256(p.read_bytes()).hexdigest()\n"
        "    else:\n"
        "        out[r] = None\n"
        "print(json.dumps(out))\n"
    )
    cmd = f"{shlex.quote(py)} -c {shlex.quote(script)} {shlex.quote(remote.app_dir)}"
    raw = remote.run(cmd, stdin=json.dumps(rel_paths).encode("utf-8"), timeout=60)
    return json.loads(raw)


def compute_diff(remote: Remote, local_files: Dict[str, Path]) -> Tuple[List[str], Dict[str, str]]:
    rels = sorted(local_files.keys())
    remote_hashes = fetch_remote_hashes(remote, rels)
    differ: List[str] = []
    reasons: Dict[str, str] = {}
    for rel in rels:
        local_hash = sha256_file(local_files[rel])
        remote_hash = remote_hashes.get(rel)
        if remote_hash is None:
            differ.append(rel)
            reasons[rel] = "新增"
        elif remote_hash != local_hash:
            differ.append(rel)
            reasons[rel] = "修改"
    return differ, reasons


def git_head_info() -> Tuple[str, List[str]]:
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "status", "--porcelain", "--", "packages", "services", "deploy/server", "apps/web/src"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        dirty = [line for line in status.splitlines() if line.strip()]
        return head, dirty
    except Exception:
        return "unknown", []


def build_web_locally() -> None:
    web_dir = ROOT / "apps" / "web"
    print("→ 正在本地构建前端 (apps/web)...")
    npm_cmd = "npm.cmd" if os.name == "nt" else "npm"
    res = subprocess.run([npm_cmd, "run", "build"], cwd=web_dir)
    if res.returncode != 0:
        die(f"前端构建失败（exit {res.returncode}）")
    print("✓ 前端构建完成")


def wait_for_health(remote: Remote, attempts: int = 12) -> Dict[str, object]:
    script = (
        "import json, sys, time, urllib.request\n"
        "url = sys.argv[1]\n"
        "attempts = int(sys.argv[2])\n"
        "last_err = ''\n"
        "for _ in range(attempts):\n"
        "    try:\n"
        "        with urllib.request.urlopen(url, timeout=3) as r:\n"
        "            body = r.read().decode('utf-8')\n"
        "            if r.status == 200:\n"
        "                print(body)\n"
        "                sys.exit(0)\n"
        "            last_err = f'HTTP {r.status}: {body}'\n"
        "    except Exception as e:\n"
        "        last_err = str(e)\n"
        "    time.sleep(1)\n"
        "print(json.dumps({'ok': False, 'error': last_err}))\n"
        "sys.exit(1)\n"
    )
    py = f"{remote.app_dir}/.venv/bin/python"
    cmd = f"{shlex.quote(py)} -c {shlex.quote(script)} {shlex.quote(remote.health_url)} {attempts}"
    raw = remote.run(cmd, timeout=attempts * 4 + 10, check=False).strip()
    try:
        return json.loads(raw.splitlines()[-1]) if raw else {"ok": False, "error": "无响应"}
    except json.JSONDecodeError:
        return {"ok": False, "error": raw or "响应解析失败"}


def restart_service(remote: Remote) -> None:
    print(f"→ 重启远端 {remote.label}...")
    remote.run(f'launchctl kickstart -k "gui/$(id -u)/{remote.label}"', timeout=30)
    health = wait_for_health(remote, attempts=12)
    if health.get("ok") is True:
        print(f"✓ 服务已就绪：{json.dumps(health, ensure_ascii=False)}")
    else:
        logs = remote.run(f"tail -n 25 {shlex.quote(remote.log_dir)}/api.err.log 2>/dev/null || true", check=False)
        die(f"重启后 /health 未通过：{health}\n--- 远端最近错误日志 ---\n{logs}")


def cmd_check(remote: Remote, _args: argparse.Namespace) -> None:
    head, dirty = git_head_info()
    print(f"[本地] commit={head}" + (f"（工作区有 {len(dirty)} 处未提交改动）" if dirty else "（工作区干净）"))

    info_cmd = (
        "echo HOST=$(hostname); "
        "echo OS=$(sw_vers -productVersion); "
        f"echo PID=$(pgrep -f 'uvicorn app:app' | head -n 1 || true); "
        f"echo HEALTH=$(curl -sS -m 3 {shlex.quote(remote.health_url)} 2>/dev/null || echo 'UNREACHABLE'); "
        f"echo API_HEALTH_CODE=$(curl -s -m 3 -o /dev/null -w '%{{http_code}}' http://127.0.0.1:18120/api/health 2>/dev/null || echo '000')"
    )
    out = remote.run(info_cmd, timeout=20)
    print(f"[远端 {remote.name} ({remote.target})]")
    for line in out.strip().splitlines():
        print(f"  {line}")

    local_files = collect_local_files()
    differ, reasons = compute_diff(remote, local_files)
    if not differ:
        print(f"[同步状态] ✓ 全部 {len(local_files)} 个文件与远端一致")
    else:
        print(f"[同步状态] 有 {len(differ)} / {len(local_files)} 个文件待同步：")
        for rel in differ:
            print(f"  [{reasons[rel]}] {rel}")


def cmd_sync(remote: Remote, args: argparse.Namespace) -> None:
    if args.build_web:
        build_web_locally()

    head, dirty = git_head_info()
    if dirty:
        print(f"⚠ 本地有 {len(dirty)} 处未提交改动，将按磁盘当前内容同步（HEAD={head}）：")
        for line in dirty[:10]:
            print(f"  {line}")

    local_files = collect_local_files()
    differ, reasons = compute_diff(remote, local_files)
    if not differ:
        print(f"✓ 全部 {len(local_files)} 个文件已与 {remote.name} 一致，无需同步")
        if args.install_deps:
            _install_remote_deps(remote)
            if not args.no_restart:
                restart_service(remote)
        return

    print(f"发现 {len(differ)} 个差异文件（共扫描 {len(local_files)} 个）：")
    for rel in differ:
        print(f"  [{reasons[rel]}] {rel}")

    if args.dry_run:
        print("（--dry-run 模式，未对远端做任何修改）")
        return

    # 打包仅包含差异文件的 tar.gz
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel in differ:
            src = local_files[rel]
            data = src.read_bytes()
            ti = tarfile.TarInfo(rel)
            st = src.stat()
            ti.size = len(data)
            ti.mode = 0o644
            ti.mtime = int(st.st_mtime)
            tf.addfile(ti, io.BytesIO(data))
    payload = buf.getvalue()

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_file = f"{remote.backup_dir}/sync-{stamp}.tar.gz"
    existing_rels = [r for r in differ if reasons[r] == "修改"]
    backup_cmd = f"mkdir -p {shlex.quote(remote.backup_dir)}; "
    if existing_rels:
        quoted_existing = " ".join(shlex.quote(r) for r in existing_rels)
        backup_cmd += f"(cd {shlex.quote(remote.app_dir)} && tar -czf {shlex.quote(backup_file)} {quoted_existing}); "

    print(f"→ 增量上传 {len(differ)} 个文件（{len(payload)} bytes）并备份旧文件...")
    remote.run(
        f"set -e; {backup_cmd} tar -xzf - -C {shlex.quote(remote.app_dir)}",
        stdin=payload,
        timeout=180,
    )

    still, _ = compute_diff(remote, local_files)
    if still:
        die("同步后仍有文件不一致：" + ", ".join(still))
    print(f"✓ 同步校验通过（{len(differ)} 个文件已更新）")
    if existing_rels:
        print(f"  备份位置：{backup_file}")
        print(f"  回滚命令：ssh {remote.target} 'tar -xzf {backup_file} -C {remote.app_dir} && launchctl kickstart -k gui/$(id -u)/{remote.label}'")

    need_deps = args.install_deps or ("requirements.txt" in differ)
    if need_deps:
        _install_remote_deps(remote)

    only_static_web = all(rel.startswith("web/") for rel in differ) and not need_deps
    if args.no_restart:
        print("（已传 --no-restart，跳过重启）")
    elif only_static_web:
        print("✓ 仅变更前端静态文件，无需重启 gss-api")
    else:
        restart_service(remote)


def _install_remote_deps(remote: Remote) -> None:
    print("→ 检测到 requirements.txt 变更，更新远端 Python 依赖...")
    cmd = (
        f"/Users/{remote.user}/.local/bin/uv pip install "
        f"--python {shlex.quote(remote.app_dir)}/.venv/bin/python "
        f"-r {shlex.quote(remote.app_dir)}/requirements.txt"
    )
    out = remote.run(cmd, timeout=180)
    if out.strip():
        print(out.strip())


def cmd_restart(remote: Remote, _args: argparse.Namespace) -> None:
    restart_service(remote)


def cmd_logs(remote: Remote, args: argparse.Namespace) -> None:
    n = max(1, int(args.lines))
    cmd = (
        f"echo '=== api.err.log (last {n}) ==='; "
        f"tail -n {n} {shlex.quote(remote.log_dir)}/api.err.log 2>/dev/null || true; "
        f"echo '=== api.log (last {n}) ==='; "
        f"tail -n {n} {shlex.quote(remote.log_dir)}/api.log 2>/dev/null || true"
    )
    print(remote.run(cmd, timeout=30))


_REMOTE_CHECKOUT_TEST_SCRIPT = r"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from gss_core.checkout_crypto import decrypt_json, encrypt_json


def read_env_key(env_path: Path) -> str:
    if not env_path.is_file():
        return ""
    for raw in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == "CHECKOUT_SERVICE_KEY":
            return v.strip().strip('"').strip("'")
    return ""


def main() -> None:
    cfg = json.loads(sys.stdin.read())
    key = (cfg.get("key") or "").strip() or read_env_key(Path(cfg["env_file"]))
    if not key:
        print(json.dumps({"stage": "init", "ok": False, "error": "远端 .env 未配置 CHECKOUT_SERVICE_KEY"}, ensure_ascii=False))
        sys.exit(2)

    received = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length).decode("utf-8", errors="replace").strip()
            try:
                envelope = decrypt_json(raw, key)
                received["envelope"] = envelope
                received["ok"] = True
            except Exception as exc:
                received["ok"] = False
                received["error"] = f"回调解密失败: {exc}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            done.set()

        def log_message(self, fmt, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    cb_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    started = time.monotonic()
    try:
        now_ms = int(time.time() * 1000)
        timeout_s = int(cfg.get("timeout") or 120)
        req_id = f"cks_test_{uuid.uuid4().hex[:12]}"
        task_id = f"tsk_test_{uuid.uuid4().hex[:8]}"
        req_body = {
            "requestId": req_id,
            "taskId": task_id,
            "cardType": cfg["card_type"],
            "country": cfg["country"],
            "session": cfg["session"],
            "callbackUrl": f"http://127.0.0.1:{cb_port}/callback",
            "deadline": now_ms + timeout_s * 1000,
        }
        if cfg.get("plan_name"):
            req_body["planName"] = cfg["plan_name"]
        if cfg.get("currency"):
            req_body["currency"] = cfg["currency"]

        envelope = {
            "ts": now_ms,
            "nonce": str(uuid.uuid4()),
            "request": req_body,
        }
        ciphertext = encrypt_json(envelope, key)

        url = cfg["url"]
        http_req = urllib.request.Request(
            url,
            data=ciphertext.encode("utf-8"),
            headers={"Content-Type": "text/plain"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(http_req, timeout=20) as resp:
                submit_status = resp.status
                submit_body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            submit_status = exc.code
            submit_body = exc.read().decode("utf-8", errors="replace")
        except Exception as exc:
            print(json.dumps({
                "stage": "submit",
                "ok": False,
                "requestId": req_id,
                "error": f"请求 {url} 失败: {exc}",
            }, ensure_ascii=False))
            sys.exit(1)

        if submit_status not in (200, 202):
            print(json.dumps({
                "stage": "submit",
                "ok": False,
                "requestId": req_id,
                "httpStatus": submit_status,
                "response": submit_body,
            }, ensure_ascii=False))
            sys.exit(1)

        if not done.wait(timeout=timeout_s):
            print(json.dumps({
                "stage": "callback",
                "ok": False,
                "requestId": req_id,
                "elapsedSec": round(time.monotonic() - started, 2),
                "error": f"等待回调超时（{timeout_s}s）",
            }, ensure_ascii=False))
            sys.exit(1)

        elapsed = round(time.monotonic() - started, 2)
        if not received.get("ok"):
            print(json.dumps({
                "stage": "callback",
                "ok": False,
                "requestId": req_id,
                "elapsedSec": elapsed,
                "error": received.get("error", "未知回调错误"),
            }, ensure_ascii=False))
            sys.exit(1)

        result = (received.get("envelope") or {}).get("result") or {}
        summary = {
            "stage": "done",
            "requestId": req_id,
            "elapsedSec": elapsed,
            "submitStatus": submit_status,
            "ok": bool(result.get("ok")),
            "checkoutUrl": result.get("checkoutUrl"),
            "code": result.get("code"),
            "message": result.get("message"),
            "sessionRefreshed": isinstance(result.get("session"), dict),
        }
        print(json.dumps(summary, ensure_ascii=False))
        sys.exit(0 if summary["ok"] and summary["checkoutUrl"] else 1)
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
"""


def cmd_test(remote: Remote, args: argparse.Namespace) -> None:
    session_path = Path(args.session_file)
    if not session_path.is_file():
        die(f"找不到本地 session 文件：{session_path}")
    try:
        session_obj = json.loads(session_path.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        die(f"session 文件不是合法 JSON：{exc}")
    if not isinstance(session_obj, dict):
        die("session 文件顶层必须是 JSON 对象")

    email = ((session_obj.get("user") or {}).get("email") if isinstance(session_obj.get("user"), dict) else None) or "未知邮箱"
    url = args.url or "http://127.0.0.1:18120/checkout"
    print(
        f"→ 在 {remote.name} 上发起远程 /checkout 测试 | 账号: {email} | "
        f"cardType={args.card_type} country={args.country}"
        + (f" currency={args.currency}" if args.currency else "")
        + f" | 目标: {url}"
    )

    payload = {
        "env_file": f"{remote.app_dir}/.env",
        "key": args.key or "",
        "url": url,
        "card_type": args.card_type,
        "plan_name": args.plan_name or "",
        "country": args.country,
        "currency": args.currency or "",
        "timeout": int(args.timeout),
        "session": session_obj,
    }
    py = f"{remote.app_dir}/.venv/bin/python"
    cmd = (
        f"PYTHONPATH={shlex.quote(remote.app_dir + '/packages/core/src')} "
        f"{shlex.quote(py)} -c {shlex.quote(_REMOTE_CHECKOUT_TEST_SCRIPT)}"
    )
    raw = remote.run(
        cmd,
        stdin=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        timeout=int(args.timeout) + 35,
        check=False,
    ).strip()

    if not raw:
        die("远端测试脚本未返回任何输出")
    last_line = raw.splitlines()[-1]
    try:
        res = json.loads(last_line)
    except json.JSONDecodeError:
        die(f"远端输出解析失败：\n{raw}")

    if res.get("ok") and res.get("checkoutUrl"):
        print(f"✓ 提链成功（耗时 {res.get('elapsedSec')}s，requestId={res.get('requestId')}）")
        print(f"  checkoutUrl: {res['checkoutUrl']}")
        if res.get("sessionRefreshed"):
            print("  session: 服务端已刷新会话凭据")
        return

    print(f"✗ 提链失败（stage={res.get('stage')}，耗时 {res.get('elapsedSec', '?')}s）", file=sys.stderr)
    if res.get("code") or res.get("message"):
        print(f"  code={res.get('code')} | message={res.get('message')}", file=sys.stderr)
    if res.get("error"):
        print(f"  error={res.get('error')}", file=sys.stderr)
    if res.get("httpStatus"):
        print(f"  httpStatus={res.get('httpStatus')} | response={res.get('response')}", file=sys.stderr)
    raise SystemExit(1)


def main() -> None:
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="同步与运维远程 Mac 上的 gpt-subscribe-studio (gss-api)")
    parser.add_argument("host", help="主机名，对应 .env 中的 [<host>] 段（例如 emanon）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check", help="只读检查远端状态与文件差异")

    p_sync = sub.add_parser("sync", help="增量同步变更文件到远端并自动重启")
    p_sync.add_argument("--dry-run", action="store_true", help="仅列出差异文件，不修改远端")
    p_sync.add_argument("--no-restart", action="store_true", help="同步后不自动重启服务")
    p_sync.add_argument("--build-web", action="store_true", help="同步前先本地执行 apps/web 的 npm run build")
    p_sync.add_argument("--install-deps", action="store_true", help="强制在远端重新执行 uv pip install")

    sub.add_parser("restart", help="重启远端 local.gss.api 并验收 /health")

    p_logs = sub.add_parser("logs", help="查看远端运行日志")
    p_logs.add_argument("-n", "--lines", type=int, default=50, help="显示最近多少行（默认 50）")

    p_test = sub.add_parser("test", help="用本地 session 文件在远端发起一次真实 POST /checkout 提链测试")
    p_test.add_argument("--session-file", required=True, help="本地 session JSON 文件路径（不落盘到远端）")
    p_test.add_argument("--card-type", default="gpt_plus",
                        choices=["gpt_plus", "gpt_go", "gpt_pro_5x", "gpt_pro_20x", "gpt_pro_500"],
                        help="卡型（默认 gpt_plus）")
    p_test.add_argument("--plan-name", default="", help="可选，显式指定 planName（默认按 card-type 推导）")
    p_test.add_argument("--country", default="PH", help="国家码（默认 PH）")
    p_test.add_argument("--currency", default="", help="可选，校验期望币种（如 PHP / USD）")
    p_test.add_argument("--url", default="", help="可选，目标接口地址（默认 http://127.0.0.1:18120/checkout）")
    p_test.add_argument("--key", default="", help="可选，覆盖远端 .env 中的 CHECKOUT_SERVICE_KEY")
    p_test.add_argument("--timeout", type=int, default=120, help="等待异步回调超时秒数（默认 120）")

    args = parser.parse_args()
    remote = Remote(args.host)

    dispatch = {
        "check": cmd_check,
        "sync": cmd_sync,
        "restart": cmd_restart,
        "logs": cmd_logs,
        "test": cmd_test,
    }
    dispatch[args.cmd](remote, args)


if __name__ == "__main__":
    main()
