#!/usr/bin/env python3
"""豆包剪贴板同步桥接服务（给岛仔插件用）。

架构：
    岛仔插件 ── GET /status (2s 预算, 只读内存) ──▶ 桥接服务 ──后台同步──▶ 豆包超级互传
             ── POST /action (入队即回) ────────▶

安全：
- 只监听 127.0.0.1，不跟随任何重定向，永不返回豆包凭据或 Cookie。
- 默认强制校验 Bearer 配对凭据（自动读取/生成同目录 token.txt），且开机自启重启后保持鉴权模式。
- 同时拒绝带浏览器 Origin / Sec-Fetch-Site 头及非本机 Host 头的跨站/DNS 重绑定请求。
"""

import argparse
import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
TOKEN_FILE = SCRIPT_DIR / "token.txt"
DEFAULT_PORT = 18732
DEFAULT_DATA_DIR = os.path.join(os.environ.get("APPDATA", str(SCRIPT_DIR)), "DaozaiDoubaoSync")
AUTOSTART_NAME = "DaozaiDoubaoSync.lnk"

sys.path.insert(0, str(SCRIPT_DIR))

from sync_engine import SyncEngine, VERSION  # noqa: E402


def load_or_create_token(explicit: str = "") -> str:
    if explicit:
        return explicit.strip()
    try:
        if TOKEN_FILE.exists():
            tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
            if tok and all(c.isalnum() or c in "._~+/-=" for c in tok):
                return tok
    except OSError:
        pass
    tok = secrets.token_hex(24)
    tmp = str(TOKEN_FILE) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(tok)
    os.replace(tmp, TOKEN_FILE)
    return tok


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, engine: SyncEngine, token: str):
        super().__init__(addr, handler)
        self.engine = engine
        self.token = token


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "DaozaiDoubaoSync/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # 访问日志静默（引擎自己写去内容的事件日志）
        pass

    def _is_safe_loopback_request(self) -> bool:
        # 拒绝浏览器跨站请求（防 CSRF）
        if self.headers.get("Origin") or self.headers.get("Sec-Fetch-Site"):
            return False
        # 校验 Host 头，防 DNS Rebinding
        host = (self.headers.get("Host") or "").strip().lower()
        if host:
            port = self.server.server_port
            allowed = {
                "127.0.0.1", "localhost", "[::1]",
                f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}",
            }
            if host not in allowed:
                return False
        return True

    def _authorized(self) -> bool:
        if not self.server.token:
            return True
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Bearer "):
            return False
        token = hdr[len("Bearer "):].strip()
        return secrets.compare_digest(token, self.server.token)

    def _json(self, status: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_GET(self):
        if self.path.split("?", 1)[0] != "/status":
            self._json(404, {"ok": False, "message": "not found"})
            return
        if not self._is_safe_loopback_request():
            self._json(403, {"ok": False, "message": "拒绝非本机或浏览器跨站请求"})
            return
        if not self._authorized():
            self._json(401, {"ok": False, "message": "配对凭据无效，请查看桥接目录下的 token.txt"})
            return
        t0 = time.monotonic()
        snap = self.server.engine.snapshot()
        snap["http_ms"] = round((time.monotonic() - t0) * 1000, 2)
        self._json(200, snap)

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/action":
            self._json(404, {"ok": False, "message": "not found"})
            return
        if not self._is_safe_loopback_request():
            self._json(403, {"ok": False, "message": "拒绝非本机或浏览器跨站请求"})
            return
        if not self._authorized():
            self._json(401, {"ok": False, "message": "配对凭据无效，请查看桥接目录下的 token.txt"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 0 or length > 8192:
            self._json(413, {"ok": False, "message": "请求体过大"})
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            self._json(400, {"ok": False, "message": "请求不是有效 JSON"})
            return
        result = self.server.engine.submit_action(payload)
        self._json(200, result)


def install_autostart(pythonw: str = None, script_path: str = None, port: int = DEFAULT_PORT,
                      data_dir: str = DEFAULT_DATA_DIR, no_auth: bool = False):
    """在 Windows「启动」文件夹创建指向 pythonw.exe 的快捷方式，保持默认 Bearer 鉴权模式。"""
    startup = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    startup.mkdir(parents=True, exist_ok=True)
    lnk = startup / AUTOSTART_NAME

    pythonw = pythonw or sys.executable.replace("python.exe", "pythonw.exe")
    if not os.path.isfile(pythonw):
        pythonw = sys.executable
    script_path = script_path or str(SCRIPT_DIR / "doubao_bridge.py")

    # 用 PowerShell 创建 WScript.Shell 快捷方式，参数带 --minimized；重启后默认仍保持 Bearer 鉴权
    extra = " --no-auth" if no_auth else ""
    args = f'"{script_path}" --port {int(port)} --data-dir "{data_dir}" --background{extra}'
    ps = (
        f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{str(lnk).replace(chr(39), chr(39)*2)}');"
        f"$s.TargetPath='{pythonw}';"
        f"$s.Arguments='{args.replace(chr(39), chr(39)*2)}';"
        f"$s.WorkingDirectory='{str(SCRIPT_DIR)}';"
        f"$s.WindowStyle=7;"
        f"$s.Save()"
    )
    import subprocess
    subprocess.check_call(
        ["powershell", "-NoProfile", "-Command", ps],
        stdin=subprocess.DEVNULL,
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return str(lnk)


def remove_autostart():
    startup = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    lnk = startup / AUTOSTART_NAME
    removed = False
    if lnk.exists():
        lnk.unlink()
        removed = True
    return removed


def is_running(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _say(msg: str):
    """安全输出：pythonw.exe 后台运行时 sys.stdout 为 None，改为写日志文件。"""
    try:
        if sys.stdout is not None:
            print(msg, flush=True)
            return
    except Exception:
        pass


def _log_file_line(data_dir: str, msg: str):
    try:
        from datetime import datetime
        p = Path(data_dir) / "bridge.log"
        if p.exists() and p.stat().st_size > 256 * 1024:
            open(p, "w").close()
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except OSError:
        pass


def stop_running_bridges():
    """结束本机正在运行的其他 doubao_bridge.py 进程（不伤及当前进程）。"""
    import subprocess
    my_pid = os.getpid()
    ps = (
        f"Get-CimInstance Win32_Process | Where-Object {{ $_.ProcessId -ne {my_pid} -and "
        "$_.Name -like 'python*.exe' -and $_.CommandLine -like '*doubao_bridge.py*' } "
        "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        stdin=subprocess.DEVNULL,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def main():
    ap = argparse.ArgumentParser(description="岛仔 · 豆包剪贴板同步桥接服务")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    ap.add_argument("--require-token", action="store_true", help="（兼容参数）默认已强制开启 Bearer 配对凭据校验")
    ap.add_argument("--no-auth", action="store_true", help="仅限本机临时调试：关闭 Bearer 凭据校验（不推荐）")
    ap.add_argument("--token", default="", help="显式指定 Bearer 配对凭据（默认自动读/写同目录 token.txt）")
    ap.add_argument("--background", action="store_true", help="后台模式（日志写入 data-dir/bridge.log）")
    ap.add_argument("--install-autostart", action="store_true", help="创建开机自启快捷方式并立即（重）启后台服务")
    ap.add_argument("--remove-autostart", action="store_true", help="删除开机自启快捷方式并停止后台桥接进程")
    args = ap.parse_args()

    use_auth = not args.no_auth or bool(args.require_token or args.token)

    if args.install_autostart:
        tok = load_or_create_token(args.token) if use_auth else ""
        if args.token and use_auth:
            tmp = str(TOKEN_FILE) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(tok)
            os.replace(tmp, TOKEN_FILE)
        lnk = install_autostart(port=args.port, data_dir=args.data_dir, no_auth=not use_auth)
        _say(f"已创建开机自启：{lnk}")
        if is_running(args.port):
            _say("检测到旧版桥接正在运行，正在重启为最新版本…")
            stop_running_bridges()
            for _ in range(15):
                if not is_running(args.port):
                    break
                time.sleep(0.2)
        if not is_running(args.port):
            pythonw = sys.executable.replace("python.exe", "pythonw.exe")
            if not os.path.isfile(pythonw):
                pythonw = sys.executable
            import subprocess
            cmd = [pythonw, str(SCRIPT_DIR / "doubao_bridge.py"), "--port", str(args.port), "--data-dir", args.data_dir, "--background"]
            if not use_auth:
                cmd.append("--no-auth")
            subprocess.Popen(
                cmd,
                cwd=str(SCRIPT_DIR), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        for _ in range(25):
            if is_running(args.port):
                break
            time.sleep(0.3)
        if is_running(args.port):
            _say(f"桥接服务已在后台运行：http://127.0.0.1:{args.port}/status")
            if use_auth:
                _say(f"Bearer 配对凭据文件：{TOKEN_FILE}")
                _say(f"配对凭据值：{tok}")
                _say("请在岛仔插件详情「授权数据源」中填写上述地址与配对凭据（重启后自动保持认证）。")
            else:
                _say("警告：当前以 --no-auth 调试模式运行，建议默认开启 Bearer 凭据认证。")
        else:
            _say("桥接服务未能启动，请检查端口占用（日志见 data-dir/bridge.log）")
        return

    if args.remove_autostart:
        removed = remove_autostart()
        _say("已移除开机自启快捷方式" if removed else "未找到开机自启快捷方式")
        stop_running_bridges()
        _say("已尝试停止后台桥接进程")
        return

    if is_running(args.port):
        _say(f"端口 {args.port} 已有桥接服务在运行，不重复启动。")
        return

    Path(args.data_dir).mkdir(parents=True, exist_ok=True)
    try:
        token = load_or_create_token(args.token) if use_auth else ""
        engine = SyncEngine(args.data_dir)
        server = BridgeServer(("127.0.0.1", args.port), BridgeHandler, engine, token)
        engine.start()

        mode = "Bearer 凭据模式" if token else "无凭据调试模式"
        _log_file_line(args.data_dir, f"桥接启动 v{VERSION} http://127.0.0.1:{args.port}/status（{mode}）")
        _say(f"豆包剪贴板同步桥接 v{VERSION} 已启动：http://127.0.0.1:{args.port}/status（{mode}）")
        if token:
            _say(f"配对凭据（Bearer Token）保存在：{TOKEN_FILE}")
        try:
            server.serve_forever(poll_interval=0.5)
        except KeyboardInterrupt:
            pass
        finally:
            engine.stop()
            server.server_close()
    except Exception as exc:
        import traceback
        _log_file_line(args.data_dir, f"启动失败：{type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        raise


if __name__ == "__main__":
    main()
