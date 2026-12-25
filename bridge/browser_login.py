"""豆包浏览器扫码/账号登录（参考 BrimDeck Native/DoubaoBrowserLogin.cs）。

用本机已安装的 Edge 或 Chrome 配合全新的临时 --user-data-dir 启动独立窗口，
通过 --remote-debugging-port=0 与 CDP WebSocket（Storage.getCookies）读取 .doubao.com 的登录 Cookie。
只读取本次临时窗口里的 Cookie，不读取用户普通浏览器配置或已安装输入法的私有账号文件。
拿到 Cookie 后先交给 validate 回调验证豆包服务端是否接受（未接受时保留窗口继续等 20 秒），
验证通过、窗口被用户关闭、被取消或超时后，关闭这个独立窗口并清理临时目录。
"""

import base64
import json
import os
import secrets
import shutil
import socket
import struct
import subprocess
import time
from pathlib import Path

DOUBAO_LOGIN_URL = "https://www.doubao.com/chat/"
KEEP_COOKIES = ("sessionid", "sessionid_ss", "passport_csrf_token", "passport_csrf_token_default")


class SignInCancelled(Exception):
    pass


class SignInClosedError(Exception):
    pass


def find_browser() -> str | None:
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        os.path.join(pf86, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(pf, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(local, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(pf, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(pf86, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(local, r"Google\Chrome\Application\chrome.exe"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


class _CdpWebSocket:
    """最小 RFC 6455 客户端（仅连本机 127.0.0.1 的 DevTools）。"""

    def __init__(self, host: str, port: int, path: str, timeout: float = 15.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self.sock.sendall(req)
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise SignInClosedError("浏览器调试连接被关闭")
            resp += chunk
            if len(resp) > 16384:
                raise SignInClosedError("握手响应异常")
        head = resp.split(b"\r\n\r\n", 1)[0].decode("latin1")
        if " 101 " not in head.split("\r\n", 1)[0]:
            raise SignInClosedError(f"WebSocket 握手失败：{head.splitlines()[0]}")
        self._buf = b""

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def _send_frame(self, opcode: int, payload: bytes):
        mask = secrets.token_bytes(4)
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack(">H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack(">Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text: str):
        self._send_frame(0x1, text.encode("utf-8"))

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise SignInClosedError("WebSocket 连接断开")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def recv_message(self, max_bytes: int = 2 * 1024 * 1024) -> bytes:
        data = bytearray()
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            payload = self._recv_exact(length)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise SignInClosedError("浏览器关闭了 WebSocket")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode in (0x1, 0x0):
                data.extend(payload)
                if len(data) > max_bytes:
                    raise ValueError("CDP 响应过大")
            if fin and data:
                return bytes(data)

    def call(self, call_id: int, method: str, params: dict | None = None) -> dict:
        self.send_text(json.dumps({"id": call_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            raw = self.recv_message()
            msg = json.loads(raw.decode("utf-8"))
            if msg.get("id") != call_id:
                continue
            if "error" in msg:
                raise RuntimeError(f"浏览器拒绝调试请求：{msg['error'].get('message')}")
            return msg.get("result") or {}
        raise TimeoutError("等待浏览器响应超时")


def extract_cookies(cdp_cookies: list) -> dict:
    found = {}
    for c in cdp_cookies:
        if not isinstance(c, dict):
            continue
        domain = str(c.get("domain") or "")
        if domain not in (".doubao.com", "www.doubao.com", "doubao.com"):
            continue
        name = str(c.get("name") or "")
        value = str(c.get("value") or "")
        if name in KEEP_COOKIES and 0 < len(value) < 8192 and not any(ch in value for ch in ("\r", "\n", ";")):
            found[name] = value
    return found


def browser_sign_in(work_dir: str, validate=None, should_stop=None, on_status=None,
                    timeout_seconds: float = 600.0, accept_timeout_seconds: float = 20.0, diag_log=None) -> dict:
    """执行一次交互式登录；成功返回 {cookies: {...}, browser: 'Edge'|'Chrome'}。

    validate(cookies) -> (True, "") 表示服务端已接受；返回 (False, "原因") 表示继续等 Cookie 刷新或重试。
    """
    _write_diag = diag_log
    browser = find_browser()
    if not browser:
        raise RuntimeError("未找到 Edge 或 Chrome 浏览器，无法打开登录窗口")

    root = Path(work_dir) / "browser-login"
    root.mkdir(parents=True, exist_ok=True)
    profile = root / ("login-" + secrets.token_hex(8))
    profile.mkdir(parents=True, exist_ok=False)
    args = [
        browser,
        f"--user-data-dir={profile}",
        "--remote-debugging-port=0",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        "--no-service-autorun",
        "--disable-sync",
        "--disable-session-crashed-bubble",
        "--disable-features=msEdgeSignIn,msEdgeOneAuth,OneAuth,SigninPromo,SigninInterception,EdgeIdentityInfo",
        "--disable-background-mode",
        "--new-window",
        DOUBAO_LOGIN_URL,
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=flags)
    ws = None
    deadline = time.monotonic() + timeout_seconds
    try:
        if on_status:
            on_status("登录窗口已打开，请用豆包 App 扫码或账号登录…")
        port_file = profile / "DevToolsActivePort"
        port_deadline = min(deadline, time.monotonic() + 35)
        ws_url = None
        while time.monotonic() < port_deadline:
            if should_stop and should_stop():
                raise SignInCancelled("已取消登录")
            if proc.poll() is not None:
                raise SignInClosedError("登录窗口已关闭")
            try:
                lines = port_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                if len(lines) >= 2 and lines[0].strip().isdigit() and lines[1].strip().startswith("/devtools/browser/"):
                    ws_url = (int(lines[0].strip()), lines[1].strip())
                    break
            except OSError:
                pass
            time.sleep(0.25)
        if not ws_url:
            raise RuntimeError("浏览器没有打开登录窗口或调试端口未就绪")

        port, ws_path = ws_url
        ws = _CdpWebSocket("127.0.0.1", port, ws_path, timeout=15)
        rejected_since = None
        last_reason = ""
        call_id = 0
        last_diag = ""
        cookie_polls = 0
        while time.monotonic() < deadline:
            if should_stop and should_stop():
                raise SignInCancelled("已取消登录")
            if proc.poll() is not None:
                raise SignInClosedError("登录窗口已关闭")
            time.sleep(1.5)
            call_id += 1
            try:
                result = ws.call(call_id, "Storage.getCookies")
            except SignInClosedError:
                raise
            except Exception as e:
                if proc.poll() is not None:
                    raise SignInClosedError("登录窗口已关闭")
                diag = f"读取 Cookie 异常：{type(e).__name__}: {e}"
                if diag != last_diag and on_status:
                    on_status(diag[:40])
                last_diag = diag
                if _write_diag:
                    _write_diag(diag)
                continue
            all_cookies = result.get("cookies") or []
            cookies = extract_cookies(all_cookies)
            cookie_polls += 1
            if cookie_polls % 8 == 1 and on_status:
                on_status(f"已连上登录窗口，当前会话 Cookie {len(all_cookies)} 个，等待扫码…")
            if "sessionid" not in cookies:
                continue
            if on_status:
                on_status("已取得登录凭据，正在连接豆包互传服务…")
            if validate is None:
                return {"cookies": cookies, "browser": "Edge" if "msedge" in browser.lower() else "Chrome"}
            ok, reason = validate(cookies)
            if ok:
                return {"cookies": cookies, "browser": "Edge" if "msedge" in browser.lower() else "Chrome"}
            last_reason = reason or last_reason
            now = time.monotonic()
            rejected_since = rejected_since or now
            if now - rejected_since > accept_timeout_seconds:
                raise RuntimeError(f"豆包没有接受这次登录：{last_reason}")
        raise TimeoutError("等待登录超时（10 分钟）")
    finally:
        if ws:
            ws.close()
        _terminate_only_our_browser(proc, str(profile))
        _cleanup_profile(root, profile)


def _terminate_only_our_browser(proc, profile_str: str):
    """只结束命令行里带有本次临时 user-data-dir 的浏览器进程，绝不动用户的普通浏览器。"""
    pids = _proc_cmdlines_for(profile_str)
    for pid in pids:
        _kill_pid(pid)
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=4)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _proc_cmdlines_for(profile_str: str):
    if not profile_str:
        return []
    try:
        safe = profile_str.replace("'", "''")
        cmd = [
            "powershell", "-NoProfile", "-Command",
            f"Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like '*{safe}*' }} | Select-Object -ExpandProperty ProcessId",
        ]
        out = subprocess.check_output(
            cmd,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return [int(x) for x in out.decode("utf-8", errors="ignore").split() if x.strip().isdigit()]
    except Exception:
        return []


def _kill_pid(pid: int):
    if not pid or pid == os.getpid():
        return
    # 优先使用 Win32 TerminateProcess，零子进程、不闪命令行黑窗
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
        if h:
            try:
                if k32.TerminateProcess(h, 0):
                    return
            finally:
                k32.CloseHandle(h)
    except Exception:
        pass
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


def _cleanup_profile(root: Path, profile: Path):
    root_full = str(root.resolve()) + os.sep
    prof_full = str(profile.resolve())
    if not prof_full.startswith(root_full):
        return
    for pid in _proc_cmdlines_for(str(profile)):
        _kill_pid(pid)
    for _ in range(10):
        try:
            if profile.exists():
                shutil.rmtree(profile)
            return
        except OSError:
            time.sleep(0.4)
