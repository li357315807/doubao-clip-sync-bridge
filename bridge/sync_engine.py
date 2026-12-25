"""剪贴板同步核心引擎（后台线程负责联网与登录，HTTP 读取只读内存快照）。

线程模型：
- HTTP 服务线程：GET /status 只做内存读快照（毫秒级），POST /action 只把动作放进队列（毫秒级返回）。
- 同步工作线程 (_worker_loop)：轮询豆包 /pull、消费本地待发送队列、检查设备状态。
- 动作工作线程 (_action_loop)：串行执行登录（可耗时数分钟）、退出登录、设备开关切换、删除其他设备、手动发送等。
- 剪贴板监听线程 (ClipboardWatcher)：只处理 WM_CLIPBOARDUPDATE，把本地新复制放进 _pending 并唤醒同步线程。
"""

import hashlib
import json
import os
import queue
import socket
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from browser_login import SignInCancelled, SignInClosedError, browser_sign_in, find_browser
from clipboard_win import (
    ClipboardWatcher,
    read_clipboard_current,
    register_toast_identity,
    write_clipboard_image,
    write_clipboard_text,
)
from doubao_client import (
    DoubaoAuthError,
    DoubaoClient,
    DoubaoDeviceUnavailableError,
    DoubaoError,
    DoubaoImageTooLargeError,
    DoubaoRequestError,
    clean_cookies,
    make_device_id,
)
from dpapi_store import load_encrypted_json, save_encrypted_json

VERSION = "1.1.0"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_HTML_CHARS = 512 * 1024
LOG_LIMIT_BYTES = 256 * 1024
LOCAL_COPY_WINDOW = 120.0  # 本机最近复制去重窗口（秒），与 BrimDeck RecentCopies 一致
DEFAULT_EXCLUDED = "Keepass,keepassxc,1password,bitwarden,dashlane,lastpass,enpass,roppe,bitswim"


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _looks_like_secret(text: str) -> bool:
    s = text.strip()
    if s.startswith("sk-") and len(s) >= 24 and all(c.isalnum() or c in "-_" for c in s):
        return True
    return False


def _short_preview(text: str, limit: int = 28) -> str:
    if _looks_like_secret(text):
        return "已隐藏（疑似密钥）"
    cleaned = " ".join(text.split())
    if len(cleaned) > limit:
        return cleaned[:limit] + "…"
    return cleaned


def _local_hhmmss(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time()).strftime("%H:%M:%S")


class SyncEngine:
    def __init__(self, data_dir: str):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.identity_file = self.data_dir / "identity.dat"
        self.settings_file = self.data_dir / "config.json"
        self.log_file = self.data_dir / "events.log"

        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._commands = queue.Queue()

        self.settings = {
            "device_name": f"岛仔-{os.environ.get('COMPUTERNAME', 'PC')[:20]}",
            "local_sync": False,         # 默认关闭，由用户登录并确认同步范围后主动开启
            "sync_images": True,
            "send_rich": True,           # 复制带格式文字时同步富文本
            "show_preview": False,       # 隐私默认：/status 与通知仅显示时间与类型，不回传剪贴板正文
            "poll_seconds": 2,           # 远端拉取间隔（秒）
            "excluded_apps": DEFAULT_EXCLUDED,
        }
        self.identity = None  # {device_id, device_name, cookies}
        self._load_state()

        # 运行时状态（内存）
        self.level = "idle"           # idle | running | paused | error | attention
        self.status_label = "未登录豆包账号"
        self.alert = ""
        self.auth_expired = False
        self.device_state = {"sync_state": 0, "supports_copy": True, "can_sync": False}
        self.devices = []
        self._devices_fetched_at = 0.0
        self._last_poll_at = 0.0
        self.ime_running = False
        self._ime_check_at = 0.0
        self._browser_found = bool(find_browser())
        self.login_in_progress = False
        self.login_status = ""
        self._login_thread = None
        self._login_cancel = threading.Event()
        self._logging_out = False

        self.stats = {"sent_total": 0, "recv_total": 0, "sent_today": 0, "recv_today": 0, "day": datetime.now().date().isoformat()}
        self.recent = deque(maxlen=8)   # {time, dir, kind, preview, source}
        self.last_activity = None
        self._boot_id = f"{int(time.time())}"
        self._recv_seq = 0
        self._last_recv = None          # {id, seq, time, kind, preview, source}
        self._daozai_plugins_dir = Path(os.environ.get("APPDATA", "")) / "Daozai" / "local-plugins"
        self._daozai_plugin_file = self._daozai_plugins_dir / "local-local.doubao-clip-sync.json"
        self._daozai_cfg_mtime = -1
        self._daozai_notice_on_receive = False

        # 去重/回声抑制
        self._local_hashes = deque(maxlen=64)   # (hash, monotonic_ts) 本机剪贴板出现的文字哈希
        self._received_hashes = deque(maxlen=64)  # (hash, monotonic_ts) 我们从远端写入剪贴板的哈希
        self._last_sent_hash = ""
        self._last_sent_time = 0.0
        self._sending_hashes = set()
        self._pending = None                    # 最新一条待发送（快速连续复制时合并为最新）
        self._pending_lock = threading.Lock()
        self._recent_send_reqs = {}             # request_id -> {ts, status, message} 防超时重试重复发送

        # 解析豆包互传接口的 NetworkChange 唤醒与启动
        self._network_event = threading.Event()
        self._watcher = ClipboardWatcher(self._on_local_clipboard)
        self._worker_thread = threading.Thread(target=self._worker_loop, name="doubao-sync", daemon=True)
        self._action_thread = threading.Thread(target=self._action_loop, name="doubao-actions", daemon=True)
        self._started = False
        self._log_lock = threading.Lock()

    # ---------------- 持久化与日志 ----------------

    def _load_state(self):
        try:
            saved = load_encrypted_json(str(self.identity_file), None)
            if isinstance(saved, dict) and saved.get("device_id") and isinstance(saved.get("cookies"), dict):
                if "sessionid" in clean_cookies(saved["cookies"]):
                    saved["cookies"] = clean_cookies(saved["cookies"])
                    self.identity = saved
                    self.logged_in_init = True
        except Exception as e:
            self.log(f"凭据文件读取失败（已忽略）：{type(e).__name__}")
            try:
                os.replace(self.identity_file, str(self.identity_file) + ".unreadable")
            except OSError:
                pass
        try:
            if self.settings_file.exists():
                saved_cfg = json.loads(self.settings_file.read_text(encoding="utf-8"))
                if isinstance(saved_cfg, dict):
                    self.settings.update({k: v for k, v in saved_cfg.items() if k in self.settings})
        except Exception as e:
            self.log(f"配置文件读取失败（使用默认）：{type(e).__name__}")
        if not self.identity and not self.settings["local_sync"]:
            pass

    def _save_settings(self):
        tmp = str(self.settings_file) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.settings, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.settings_file)

    def _save_identity(self):
        if self.identity:
            save_encrypted_json(str(self.identity_file), self.identity)
        elif self.identity_file.exists():
            try:
                self.identity_file.unlink()
            except OSError:
                pass

    def log(self, message: str):
        """写事件日志，只记录时间、类型、大小、来源与错误码，绝不记录复制的具体内容。"""
        line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n"
        with self._log_lock:
            try:
                if self.log_file.exists() and self.log_file.stat().st_size > LOG_LIMIT_BYTES:
                    lines = self.log_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                    self.log_file.write_text("\n".join(lines[len(lines) // 2:]) + "\n", encoding="utf-8")
                with open(self.log_file, "a", encoding="utf-8") as f:
                    f.write(line)
            except OSError:
                pass

    # ---------------- 生命周期 ----------------

    def start(self):
        with self.lock:
            if self._started:
                return
            self._started = True
        self.ime_running = self._detect_local_ime_running()
        self._ime_check_at = time.time()
        register_toast_identity(str(self.data_dir))
        self._watcher.start()
        self._worker_thread.start()
        self._action_thread.start()
        self._log_daemon_stop = False
        threading.Thread(target=self._network_watch_loop, name="network-watch", daemon=True).start()
        self.log(f"桥接服务启动 v{VERSION}，设备名={self.settings['device_name']}，已登录={self.is_logged_in()}")
        # 登录后后台先拉一次设备列表和开关状态
        if self.is_logged_in():
            self._enqueue_command({"action": "refresh_status"})

    def stop(self):
        self.stop_event.set()
        self._login_cancel.set()
        self._wake_event.set()
        self._commands.put({"action": "_stop"})
        self._watcher.stop()
        for t in (self._worker_thread, self._action_thread):
            t.join(timeout=4)

    def _network_watch_loop(self):
        """监听 Windows 网络地址变化（断网恢复后缩短重试等待）。"""
        try:
            # 简单可靠的事件触发：定期探测路由可达性变化（非敏感、只连系统网关查询）
            prev = self._active_ip()
            while not self.stop_event.wait(30):
                if time.time() - self._ime_check_at > 55:
                    self.ime_running = self._detect_local_ime_running()
                    self._ime_check_at = time.time()
                cur = self._active_ip()
                if prev is not None and cur != prev:
                    self.log("检测到网络地址变化，唤醒重连")
                    self._wake_event.set()
                prev = cur
        except Exception:
            pass

    @staticmethod
    def _active_ip():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.settimeout(0.2)
                s.connect(("223.5.5.5", 53))  # 不发送数据，只让系统选择出口网卡
                return s.getsockname()[0]
            finally:
                s.close()
        except OSError:
            return None

    @staticmethod
    def _detect_local_ime_running() -> bool:
        """用 Toolhelp 快照枚举进程名（纯内存系统调用，几毫秒完成，不起子进程）。"""
        import ctypes
        import ctypes.wintypes as wt

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wt.BOOL
        k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.restype = wt.BOOL

        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snap or snap == wt.HANDLE(-1).value:
            return False
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                name = (entry.szExeFile or "").lower()
                if "doubaoime" in name or "doubao_ime" in name:
                    return True
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
            return False
        finally:
            k32.CloseHandle(snap)

    # ---------------- 状态查询（供 HTTP GET 快速返回） ----------------

    def is_logged_in(self) -> bool:
        with self.lock:
            return bool(self.identity and self.identity.get("cookies", {}).get("sessionid"))

    def _tick_day(self):
        today = datetime.now().date().isoformat()
        if self.stats["day"] != today:
            self.stats.update({"sent_today": 0, "recv_today": 0, "day": today})

    def snapshot(self) -> dict:
        with self.lock:
            self._tick_day()
            im_running = self.ime_running
            local_sync = bool(self.settings.get("local_sync", False))
            show_preview = bool(self.settings.get("show_preview", False))
            sync_state = self.device_state.get("sync_state", 0)
            supports_copy = bool(self.device_state.get("supports_copy", True))
            level, label = self.level, self.status_label
            alert = self.alert or None

            # 状态页汇总文案（1–120 字，单行无控制字符）
            if self.login_in_progress:
                label = self.login_status or "正在登录…"
                level = "running"
            summary = ""
            if not self.is_logged_in():
                level, label = "idle", "未登录豆包账号"
                if self._logging_out or (alert and "未登录" in alert):
                    alert = None
                summary = "点击「登录」打开浏览器扫码登录豆包账号，开启超级互传。"
            elif self.auth_expired:
                level, label = "error", "登录已过期"
                summary = "豆包登录态已失效，请点击「重新登录」。"
            elif not local_sync:
                level = "paused"
                if label in ("未登录豆包账号", "已连接 · 同步中", ""):
                    label = "已登录 · 自动同步未开启"
                summary = "本地自动同步未开启；开启后将通过豆包云端同步文字、富文本与图片。"
            elif sync_state != 1:
                level = "attention"
                summary = "豆包服务端的本机互传开关未开启；可点「开启互传开关」，或在其他设备的超级互传页开启本机。"
            elif level in ("running", "paused", "attention", "error"):
                pass

            recent_out = []
            for r in list(self.recent)[-6:][::-1]:
                arrow = "↑" if r["dir"] == "sent" else "↓"
                if show_preview and r.get("preview"):
                    kind_txt = "图" if r["kind"] == "image" else "字"
                    rec_label = f"{r['time']} {arrow}{kind_txt} · {r['preview']}"[:28]
                else:
                    rec_label = f"{r['time']} {arrow}{r.get('meta') or ('图片' if r['kind'] == 'image' else '文字')}"[:28]
                recent_out.append({
                    "time": r["time"],
                    "label": rec_label,
                    "detail": r["source"][:80],
                })

            last_recv_out = None
            if self._last_recv:
                lr = self._last_recv
                last_recv_out = {
                    "id": lr["id"],
                    "seq": lr["seq"],
                    "time": lr["time"],
                    "kind": lr["kind"],
                    "summary": lr["preview"] if (show_preview and lr.get("preview")) else lr.get("meta", "剪贴板内容"),
                    "source": lr["source"],
                }

            devices_out = []
            for d in self.devices[:24]:
                devices_out.append({
                    "id": str(d["device_id"]),
                    "name": str(d.get("device_name") or "未命名设备")[:40],
                    "current": bool(d.get("is_current_device")),
                    "sync_enabled": int(d.get("sync_enabled") or 0),
                    "support_copy": bool(d.get("is_support_copy")),
                })

            note_lines = [
                f"设备名：{self.identity['device_name'] if self.identity else self.settings['device_name']}",
                f"本地自动同步：{'开' if local_sync else '关'} ｜ 豆包互传开关：{('开' if sync_state == 1 else '关')} ｜ 支持剪贴板互传：{'是' if supports_copy else '否'}",
                f"累计发送 {self.stats['sent_total']} 次、接收 {self.stats['recv_total']} 次（今日 {self.stats['sent_today']} / {self.stats['recv_today']}）",
            ]
            if im_running:
                note_lines.append("提示：本机正在运行豆包输入法且已开超级互传时，输入法自己也会同步，无需重复开启本桥接。")
            note_lines.append("安全提示：连接信息已用 Windows 当前用户加密保存（DPAPI），日志不记录剪贴板正文。")
            note = "\n".join(note_lines)[:290]

            return {
                "ok": True,
                "version": VERSION,
                "level": level,
                "label": label,
                "summary": summary[:120],
                "alert": alert[:120] if alert else None,
                "note": note,
                "logged_in": self.is_logged_in(),
                "auth_expired": self.auth_expired,
                "local_sync": local_sync,
                "device_sync_state": sync_state,
                "supports_copy": supports_copy,
                "login_in_progress": self.login_in_progress,
                "login_status": self.login_status,
                "device_name": (self.identity or {}).get("device_name") or self.settings["device_name"],
                "stats": dict(self.stats),
                "recent": recent_out,
                "last_recv": last_recv_out,
                "show_preview": show_preview,
                "devices": devices_out[:8],
                "ime_running": im_running,
                "browser_found": self._browser_found,
            }

    def _refresh_ime_flag(self) -> bool:
        self.ime_running = self._detect_local_ime_running()
        self._ime_check_at = time.time()
        return self.ime_running

    def _set_status(self, level: str, label: str, alert: str = ""):
        with self.lock:
            self.level = level
            self.status_label = label[:40] or label[:10]
            self.alert = alert

    # ---------------- 本地剪贴板变化 ----------------

    def _excluded_process(self, name: str) -> bool:
        if not name:
            return False
        entries = [e.strip().lower().replace(".exe", "") for e in str(self.settings.get("excluded_apps", "")).split(",") if e.strip()]
        return name.lower() in entries

    def _on_local_clipboard(self, copy: dict, seq: int):
        try:
            proc_name, proc_path = ("", "")
            # 排除豆包输入法自身写入的剪贴板（否则会和官方客户端互发成环）
            try:
                from clipboard_win import clipboard_owner_process
                proc_name, proc_path = clipboard_owner_process()
            except Exception:
                pass
            if proc_path and "\\doubaoime\\" in proc_path.lower():
                self.log("忽略本地复制：来源是豆包输入法自身")
                return
            if proc_name and self._excluded_process(proc_name):
                self.log(f"忽略本地复制：来源 {proc_name} 在不记录列表内")
                return

            if copy["kind"] == "text":
                h = _hash_text(copy["text"])
                now = time.monotonic()
            else:
                if not self.settings.get("sync_images", True):
                    return
                h = "PNG:" + _hash_bytes(copy["png"])
                now = time.monotonic()

            with self.lock:
                self._local_hashes.append((h, now))
                self._local_hashes = deque([(x, t) for x, t in self._local_hashes if now - t < LOCAL_COPY_WINDOW], maxlen=64)
                if any(x == h and now - t < 20.0 for x, t in self._received_hashes):
                    self.log("忽略本地复制：与刚接收的远端内容相同")
                    return
                if (h == self._last_sent_hash and now - self._last_sent_time < 8.0) or h in self._sending_hashes:
                    self.log("忽略本地复制：8 秒内重复复制刚发送/正在发送的内容")
                    return
                if not (self.settings.get("local_sync") and self.is_logged_in() and not self.auth_expired and not self.login_in_progress):
                    return

            item = dict(copy)
            item["hash"] = h
            item["source_app"] = proc_name or "本机"
            with self._pending_lock:
                self._pending = item
            self._wake_event.set()
        except Exception as e:
            self.log(f"处理本地剪贴板异常：{type(e).__name__}")

    # ---------------- 后台同步循环 ----------------

    def _client(self) -> DoubaoClient:
        if not self.identity:
            raise DoubaoAuthError("未登录")
        return DoubaoClient(self.identity, timeout=12)

    def _worker_loop(self):
        initialized = False
        last_id = None
        last_signature = None
        failures = 0
        last_device_poll = 0.0
        wait = 2

        while not self.stop_event.is_set():
            poll_seconds = max(1.0, min(15.0, float(self.settings.get("poll_seconds", 2))))
            need_login = (self.is_logged_in() and not self._logging_out
                          and self.settings.get("local_sync", True)
                          and not self.auth_expired and not self.login_in_progress)
            if not need_login:
                if self.level != "idle" and not self.login_in_progress:
                    if not self.is_logged_in():
                        self._set_status("idle", "未登录豆包账号")
                self._wait_event(2.0)
                continue

            try:
                if not initialized:
                    self._set_status("running", "正在连接…")
                    client = self._client()
                    state = client.read_current_device_state()
                    with self.lock:
                        self.device_state = state
                    if not state["can_sync"]:
                        if state["supports_copy"] and state["sync_state"] != 1:
                            self._set_status("attention", "此设备的互传开关未开启")
                            # 未开启时每 15 秒重查一次（其他设备打开后自动恢复，与 BrimDeck 一致）
                            self._refresh_devices_if_due(force=False)
                            self._wait_event(15)
                            continue
                        raise DoubaoDeviceUnavailableError(state["sync_state"], state["supports_copy"], "当前设备不支持剪贴板互传")
                    last_id = client.peek_id()
                    self._refresh_devices_if_due(force=True)
                    last_device_poll = time.monotonic()
                    initialized = True
                    failures = 0
                    self._set_status("running", "已连接 · 同步中")
                    self.log("已连接豆包超级互传")

                if self._refresh_devices_if_due(force=False):
                    last_device_poll = time.monotonic()

                # 1. 发送本地待发送内容
                sent_something = False
                while True:
                    with self._pending_lock:
                        copy = self._pending
                        self._pending = None
                    if copy is None:
                        break
                    sent_something = True
                    try:
                        client = self._client()
                        with self.lock:
                            self._sending_hashes.add(copy["hash"])
                        try:
                            self._send_copy(client, copy)
                        finally:
                            with self.lock:
                                self._sending_hashes.discard(copy["hash"])
                                self._last_sent_hash = copy["hash"]
                                self._last_sent_time = time.monotonic()
                    except DoubaoImageTooLargeError as e:
                        self._set_status("running", "已连接 · 图片过大未发送", alert=str(e))
                        self.log(f"图片未发送：{e}")
                    except DoubaoAuthError:
                        raise
                    except DoubaoRequestError as e:
                        # 单条发送被服务端拒绝不应断开拉取通道，记录并继续
                        self._set_status("running", f"已连接 · 上次发送被拒({e.code})", alert=f"发送被服务端拒绝（code {e.code}），下一条复制不受影响")
                        self.log(f"发送失败（code {e.code}），保留拉取通道")
                    except DoubaoError as e:
                        raise

                # 2. 拉取远端最新内容
                self._last_poll_at = time.time()
                client = self._client()
                data = client.latest()
                if data is not None:
                    seq = str(data.get("version_seq"))
                    if seq != last_id:
                        last_id = seq
                        item = client.decode_item(data)
                        if item is not None:
                            sig = _hash_bytes(item["image"]) if item["kind"] == "image" else _hash_text(item["text"])
                            if sig != last_signature:
                                last_signature = sig
                                self._accept_remote(item)
                wait = 1
            except DoubaoAuthError as e:
                initialized = False
                if not self.is_logged_in() or self._logging_out:
                    if not self.login_in_progress:
                        self._set_status("idle", "未登录豆包账号")
                    continue
                self.auth_expired = True
                self._set_status("error", "登录已过期，请重新登录", alert=str(e))
                self.log(f"登录态失效：{e}")
                self._wait_event(30)
            except DoubaoDeviceUnavailableError as e:
                initialized = False
                if not self.is_logged_in() or self._logging_out:
                    if not self.login_in_progress:
                        self._set_status("idle", "未登录豆包账号")
                    continue
                self._set_status("attention", "当前设备不支持互传", alert=str(e))
                self.log(f"设备不可用：{e}")
                self._wait_event(15)
            except DoubaoError as e:
                failures = min(failures + 1, 5)
                initialized = False
                if not self.is_logged_in() or self._logging_out:
                    if not self.login_in_progress:
                        self._set_status("idle", "未登录豆包账号")
                    continue
                code_hint = f"(code {e.code})" if getattr(e, "code", None) else ""
                self._set_status("error", "连接中断，正在重试…", alert=f"{e}"[:110])
                self.log(f"连接异常{code_hint}：{e}，{min(60, 3 * (1 << failures))} 秒后重试")
                self._wait_event(min(60, 3 * (1 << failures)))
            except Exception as e:
                failures = min(failures + 1, 5)
                initialized = False
                if not self.is_logged_in() or self._logging_out:
                    if not self.login_in_progress:
                        self._set_status("idle", "未登录豆包账号")
                    continue
                self._set_status("error", "运行异常，正在重试…", alert=f"{type(e).__name__}: {str(e)[:80]}")
                self.log(f"未知异常：{type(e).__name__}: {e}")
                self._wait_event(min(60, 3 * (1 << failures)))

            # 如果还有本地待发送内容，立即继续而不等待
            with self._pending_lock:
                has_pending = self._pending is not None
            if not has_pending:
                self._wait_event(poll_seconds)

    def _wait_event(self, seconds: float):
        # 将等待拆成小段以便快速响应 stop_event
        deadline = time.monotonic() + seconds
        while not self.stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self._wake_event.wait(timeout=min(remaining, 0.5)):
                self._wake_event.clear()
                # 网络恢复唤醒之外，本地新复制也会唤醒
                return

    def _refresh_devices_if_due(self, force: bool = False) -> bool:
        now = time.monotonic()
        if not force and now - self._devices_fetched_at < 60:
            return False
        try:
            devices = self._client().read_devices()
            with self.lock:
                if not self.is_logged_in() or self._logging_out:
                    return False
                self.devices = devices
                self._devices_fetched_at = time.monotonic()
            return True
        except DoubaoError as e:
            self.log(f"刷新设备列表失败：{e}")
            return False

    def _send_copy(self, client: DoubaoClient, copy: dict):
        if copy["kind"] == "text":
            text, html = copy["text"], copy.get("html") or ""
            sent_rich = False
            if self.settings.get("send_rich", True) and html and len(html) <= MAX_HTML_CHARS:
                try:
                    client.send_rich(text, html)
                    sent_rich = True
                except DoubaoAuthError:
                    raise
                except DoubaoError as e:
                    self.log(f"富文本发送被拒，回退纯文本：{e}")
            if not sent_rich:
                client.send_text(text)
            self._record_activity(
                "sent", "text", _short_preview(text), f"文字（{len(text)} 字）",
                copy.get("source_app") or "本机", len(text.encode("utf-8")),
            )
            self._set_status("running", f"已发送文字 · {_local_hhmmss()[-8:]}")
            self.log(f"已发送文字 {len(text)} 字（来源 {copy.get('source_app', '')}，{'富文本' if sent_rich else '纯文本'}）")
        else:
            png = copy["png"]
            client.send_image(png, copy.get("width") or 0, copy.get("height") or 0)
            img_meta = f"图片 {copy.get('width',0)}×{copy.get('height',0)}"
            self._record_activity("sent", "image", img_meta, img_meta, copy.get("source_app") or "本机", len(png))
            self._set_status("running", f"已发送图片 · {_local_hhmmss()}")
            self.log(f"已发送图片 {copy.get('width')}x{copy.get('height')} {len(png)}B（来源 {copy.get('source_app', '')}）")

    def _resolve_sender_name(self, item: dict) -> str:
        name = str(item.get("sender_name") or "").strip()
        if name and name != "其他设备":
            return name
        sender_id = str(item.get("sender_id") or "").strip()
        if sender_id:
            with self.lock:
                for d in self.devices:
                    if str(d.get("device_id") or "") == sender_id and d.get("device_name"):
                        return str(d["device_name"]).strip()
            if self._refresh_devices_if_due(force=True):
                with self.lock:
                    for d in self.devices:
                        if str(d.get("device_id") or "") == sender_id and d.get("device_name"):
                            return str(d["device_name"]).strip()
        with self.lock:
            others = [d for d in self.devices if not d.get("is_current_device") and d.get("device_name")]
            enabled_others = [d for d in others if int(d.get("sync_enabled") or 0) == 1]
            if len(enabled_others) == 1:
                return str(enabled_others[0]["device_name"]).strip()
            if len(others) == 1:
                return str(others[0]["device_name"]).strip()
        return "其他设备"

    def _resolve_daozai_plugin_file(self) -> Path | None:
        if self._daozai_plugin_file and self._daozai_plugin_file.is_file():
            return self._daozai_plugin_file
        if self._daozai_plugins_dir.is_dir():
            candidates = sorted(
                self._daozai_plugins_dir.glob("*doubao-clip-sync*.json"),
                key=lambda p: p.stat().st_mtime_ns if p.is_file() else 0,
                reverse=True,
            )
            if candidates:
                return candidates[0]
        return None

    def _should_notify_on_receive(self) -> bool:
        explicit = self.settings.get("notice_on_receive")
        if isinstance(explicit, bool):
            return explicit
        try:
            cfg = self._resolve_daozai_plugin_file()
            if cfg is None:
                return False
            st = cfg.stat()
            stamp = (str(cfg), st.st_mtime_ns)
            if stamp != self._daozai_cfg_mtime:
                doc = json.loads(cfg.read_text(encoding="utf-8"))
                enabled = bool(doc.get("enabled", True))
                val = str((doc.get("values") or {}).get("notice_on_receive", "false")).strip().lower()
                self._daozai_notice_on_receive = enabled and val in ("true", "1", "on", "yes")
                self._daozai_cfg_mtime = stamp
            return self._daozai_notice_on_receive
        except OSError:
            return False
        except Exception:
            return False

    def _notify_remote_received(self, kind: str, meta: str, preview: str, sender_name: str):
        if not self._should_notify_on_receive():
            return
        title = f"收到来自 {sender_name} 的剪贴板"
        if self.settings.get("show_preview", False) and preview and kind == "text":
            body = preview
        else:
            body = f"{meta} · 已写入本机剪贴板"
        try:
            self._watcher.show_toast(title, body, sound=False)
        except Exception:
            pass

    def _accept_remote(self, item: dict):
        now = time.monotonic()
        sender_name = self._resolve_sender_name(item)
        if item["kind"] == "text":
            h = _hash_text(item["text"])
            with self.lock:
                # 本机近 2 分钟内复制过的内容，被输入法/服务端回传时不再写回剪贴板（防覆盖与循环）
                if any(x == h and now - t < LOCAL_COPY_WINDOW for x, t in self._local_hashes):
                    self.log("跳过远端回传：本机近 2 分钟内已复制过相同文字")
                    return
                # 写前检查是否有本地正在排队发送的新内容（避免远端旧内容覆盖刚复制的新内容）
                with self._pending_lock:
                    if self._pending is not None:
                        self.log("跳过远端写入：本机刚有新的复制正在发送")
                        return
                # 先登记内容哈希再写剪贴板，确保监听线程被立即唤醒时也能识别这是我们自己写入的
                self._received_hashes.append((h, now))
                self._received_hashes = deque([(x, t) for x, t in self._received_hashes if now - t < 20.0], maxlen=64)
                try:
                    write_clipboard_text(item["text"], item.get("html") or "")
                except Exception as e:
                    self._received_hashes.remove((h, now)) if (h, now) in self._received_hashes else None
                    self.log(f"写入剪贴板失败：{type(e).__name__}: {e}")
                    self._set_status("error", "无法写入剪贴板", alert="剪贴板被占用，本条远端内容未写入")
                    return
            preview = _short_preview(item["text"])
            meta = f"文字（{len(item['text'])} 字）"
            self._record_activity("recv", "text", preview, meta, sender_name, len(item["text"].encode("utf-8")))
            self._set_status("running", f"已接收文字 · {_local_hhmmss()}")
            self.log(f"已接收远端文字 {len(item['text'])} 字（来自 {sender_name}）")
            self._notify_remote_received("text", meta, preview, sender_name)
        else:
            img = item["image"]
            if not self.settings.get("sync_images", True):
                return
            h = "PNG:" + _hash_bytes(img)
            with self.lock:
                self._received_hashes.append((h, now))
                try:
                    write_clipboard_image(img)
                except Exception as e:
                    self.log(f"写入图片剪贴板失败：{type(e).__name__}: {e}")
                    return
            img_meta = f"图片 {item.get('width',0)}×{item.get('height',0)}"
            self._record_activity("recv", "image", img_meta, img_meta, sender_name, len(img))
            self._set_status("running", f"已接收图片 · {_local_hhmmss()}")
            self.log(f"已接收远端图片 {len(img)}B（来自 {sender_name}）")
            self._notify_remote_received("image", img_meta, img_meta, sender_name)

    def _record_activity(self, direction: str, kind: str, preview: str, meta: str, source: str, nbytes: int):
        with self.lock:
            self._tick_day()
            ts = _local_hhmmss()
            self.stats["sent_total" if direction == "sent" else "recv_total"] += 1
            self.stats["sent_today" if direction == "sent" else "recv_today"] += 1
            self.recent.append({
                "time": ts, "dir": direction, "kind": kind,
                "preview": preview, "meta": meta, "source": source,
            })
            if direction == "recv":
                self._recv_seq += 1
                self._last_recv = {
                    "id": f"{self._boot_id}-{self._recv_seq}",
                    "seq": self._recv_seq,
                    "time": ts,
                    "kind": kind,
                    "preview": preview,
                    "meta": meta,
                    "source": source,
                }

    # ---------------- 动作队列（HTTP POST /action 只入队，立刻返回） ----------------

    # 可同步等待结果的快速动作（宿主 POST 预算 3 秒）
    FAST_ACTIONS = {
        "start_sync", "pause_sync", "device_on", "device_off",
        "set_device_sync", "toggle_device", "remove_device", "send_text",
    }

    def _prune_send_reqs_locked(self, now: float):
        expired = [k for k, v in self._recent_send_reqs.items() if now - v["ts"] > 60.0]
        for k in expired:
            self._recent_send_reqs.pop(k, None)

    def submit_action(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            return {"ok": False, "status": "failed", "message": "请求格式无效"}
        action = str(payload.get("action") or "")
        allowed = {
            "login", "cancel_login", "logout", "start_sync", "pause_sync",
            "device_on", "device_off", "set_device_sync", "toggle_device",
            "refresh", "send_text", "remove_device",
        }
        if action not in allowed:
            return {"ok": False, "status": "failed", "message": f"不支持的动作：{action[:30]}"}

        req_id = str(payload.get("request_id") or "")[:64]
        cmd = {
            "action": action,
            "text": str(payload.get("text") or "")[:1000],
            "device_id": str(payload.get("device_id") or "")[:64],
            "device_name": str(payload.get("device_name") or "")[:80],
            "enabled": payload.get("enabled"),
            "request_id": req_id,
        }

        if action == "cancel_login":
            # 立即设置取消标志（不进阻塞中的 _action_loop 队列，确保登录过程毫秒级响应取消）
            self._login_cancel.set()
            with self.lock:
                if self.login_in_progress:
                    self.login_status = "正在取消登录…"
            self._wake_event.set()
            return {"ok": True, "status": "succeeded", "message": "已取消登录", "snapshot": self.snapshot()}

        if action == "login":
            with self.lock:
                if self.login_in_progress:
                    return {"ok": False, "status": "pending", "message": "登录窗口已经打开，请勿重复点击", "snapshot": self.snapshot()}
                self._login_cancel.clear()
                self.login_in_progress = True
                self.login_status = "正在打开浏览器登录窗口…"
            self._commands.put(cmd)
            self._wake_event.set()
            return {"ok": True, "status": "accepted", "message": "已打开豆包登录窗口，请在弹出的浏览器中扫码或登录", "snapshot": self.snapshot()}

        if action == "send_text" and req_id:
            now = time.monotonic()
            with self.lock:
                self._prune_send_reqs_locked(now)
                prev = self._recent_send_reqs.get(req_id)
                if prev is not None:
                    if prev["status"] == "pending":
                        return {"ok": False, "status": "pending", "message": "该条文字仍在发送中，请勿重复提交", "snapshot": self.snapshot()}
                    if prev["status"] == "succeeded":
                        return {"ok": True, "status": "succeeded", "message": prev.get("message") or "该条文字已发送", "snapshot": self.snapshot()}
                self._recent_send_reqs[req_id] = {"ts": now, "status": "pending", "message": "正在发送…"}

        if action in self.FAST_ACTIONS:
            done = threading.Event()
            result_box = {}
            cmd["_done"] = done
            cmd["_result"] = result_box
            self._commands.put(cmd)
            self._wake_event.set()
            done.wait(timeout=2.1)
            if result_box:
                return result_box
            # 超时未完成时绝不回报 ok=True，明确标记为 pending 防止误清空草稿
            return {
                "ok": False,
                "status": "pending",
                "message": "操作仍在后台处理，请稍后查看状态（勿重复提交）",
                "snapshot": self.snapshot(),
            }

        if action == "logout":
            with self.lock:
                self._logging_out = True
        self._commands.put(cmd)
        if action != "logout":
            self._wake_event.set()
        tips = {
            "logout": "正在退出豆包登录…",
            "refresh": "已触发刷新连接状态和设备列表…",
        }
        return {"ok": True, "status": "accepted", "message": tips.get(action, "已提交"), "snapshot": self.snapshot()}

    def _finish_fast(self, cmd, ok: bool, message: str, extra: dict | None = None):
        box = cmd.get("_result")
        done = cmd.get("_done")
        req_id = cmd.get("request_id") or ""
        if req_id and cmd.get("action") == "send_text":
            with self.lock:
                self._recent_send_reqs[req_id] = {
                    "ts": time.monotonic(),
                    "status": "succeeded" if ok else "failed",
                    "message": message[:120],
                }
        if box is None or done is None:
            return
        out = {
            "ok": bool(ok),
            "status": "succeeded" if ok else "failed",
            "message": message[:120],
        }
        with self.lock:
            out["device_sync_state"] = self.device_state.get("sync_state", 0)
            out["local_sync"] = bool(self.settings.get("local_sync", False))
            out["devices"] = [
                {"id": str(d["device_id"]), "name": str(d.get("device_name") or "设备")[:40],
                 "current": bool(d.get("is_current_device")), "sync_enabled": int(d.get("sync_enabled") or 0),
                 "support_copy": bool(d.get("is_support_copy"))}
                for d in self.devices[:24]
            ]
        if extra:
            out.update(extra)
        out["snapshot"] = self.snapshot()
        box.update(out)
        done.set()

    def _enqueue_command(self, cmd: dict):
        self._commands.put(cmd)

    def _action_loop(self):
        while not self.stop_event.is_set():
            try:
                cmd = self._commands.get(timeout=1.0)
            except queue.Empty:
                continue
            act = cmd.get("action")
            if act == "_stop":
                return
            try:
                if act == "login":
                    self._do_login()
                elif act == "cancel_login":
                    self._login_cancel.set()
                elif act == "logout":
                    self._do_logout()
                elif act == "start_sync":
                    with self.lock:
                        self.settings["local_sync"] = True
                        self._save_settings()
                        logged = self.identity is not None and not self.auth_expired
                        sync_state = self.device_state.get("sync_state", 0)
                    if logged:
                        if sync_state == 1:
                            self._set_status("running", "已连接 · 同步中")
                        else:
                            self._set_status("attention", "此设备的互传开关未开启")
                    self._wake_event.set()
                    self._finish_fast(cmd, True, "本地同步已开启")
                elif act == "pause_sync":
                    with self.lock:
                        self.settings["local_sync"] = False
                        self._save_settings()
                    self._set_status("paused", "本地自动同步已暂停")
                    self._finish_fast(cmd, True, "本地自动同步已暂停")
                elif act == "device_on":
                    self._do_device_switch(True, cmd)
                elif act == "device_off":
                    self._do_device_switch(False, cmd)
                elif act == "set_device_sync":
                    if not isinstance(cmd.get("enabled"), bool):
                        self._finish_fast(cmd, False, "缺少明确的目标开关状态")
                    else:
                        self._do_set_device_sync(cmd.get("device_id", ""), cmd["enabled"], cmd.get("device_name", ""), cmd)
                elif act == "toggle_device":
                    self._do_toggle_target_device(cmd.get("device_id", ""), cmd.get("device_name", ""), cmd)
                elif act == "refresh":
                    if self.is_logged_in():
                        self._refresh_devices_if_due(force=True)
                        if not self.auth_expired:
                            st = self._client().read_current_device_state()
                            with self.lock:
                                self.device_state = st
                    self._wake_event.set()
                elif act == "send_text":
                    self._do_manual_send(cmd.get("text", ""), cmd)
                elif act == "remove_device":
                    self._do_remove_device(cmd.get("device_id", ""), cmd.get("device_name", ""), cmd)
            except Exception as e:
                self.log(f"执行动作 {act} 异常：{type(e).__name__}: {e}")
                self._set_status("error", f"操作失败：{str(e)[:28]}", alert=str(e)[:110])
                self._finish_fast(cmd, False, f"操作失败：{str(e)[:60]}")

    # ---------------- 登录 / 退出 / 设备管理 ----------------

    def _clear_account_state_locked(self):
        """清空上一账号的会话记忆、历史记录、待发送内容与未消失通知。"""
        self.devices = []
        self._devices_fetched_at = 0.0
        self.recent.clear()
        self._last_recv = None
        self.last_activity = None
        self._last_sent_hash = ""
        self._last_sent_time = 0.0
        self._local_hashes.clear()
        self._received_hashes.clear()
        self._sending_hashes.clear()
        self._recent_send_reqs.clear()
        self.stats = {
            "sent_total": 0, "recv_total": 0, "sent_today": 0, "recv_today": 0,
            "day": datetime.now().date().isoformat(),
        }
        with self._pending_lock:
            self._pending = None
        try:
            self._watcher.clear_toast()
        except Exception:
            pass

    def _do_login(self):
        if self._login_cancel.is_set() or self.stop_event.is_set():
            with self.lock:
                self.login_in_progress = False
                self.login_status = ""
            self._set_status("idle" if not self.is_logged_in() else "running",
                             "已取消登录" if not self.is_logged_in() else "已连接 · 同步中")
            return
        device_name = self.settings["device_name"]
        # 沿用旧的 device_id（重装/重登时在服务端复用同一台设备身份，避免已关联设备越攒越多）
        device_id = (self.identity or {}).get("device_id") or make_device_id()

        def on_status(msg):
            with self.lock:
                self.login_status = msg[:40]

        def validate(cookies: dict):
            if self._login_cancel.is_set() or self.stop_event.is_set():
                return (False, "已取消登录")
            candidate = {"device_id": device_id, "device_name": device_name, "cookies": cookies}
            client = DoubaoClient(candidate, timeout=10)
            try:
                client.report_sign_in(True)
            except DoubaoError as e:
                self.log(f"上报登录状态未成功（继续尝试）：{e}")
            if self._login_cancel.is_set() or self.stop_event.is_set():
                return (False, "已取消登录")
            try:
                state = client.read_current_device_state()
            except DoubaoError as e:
                self.log(f"验证登录态被拒：{e}")
                return (False, str(e))
            if self._login_cancel.is_set() or self.stop_event.is_set():
                return (False, "已取消登录")
            if not self._complete_login(candidate, state):
                return (False, "已取消登录")
            try:
                devices = client.read_devices()
                with self.lock:
                    if self.is_logged_in() and not self._logging_out:
                        self.devices = devices
                        self._devices_fetched_at = time.monotonic()
            except DoubaoError:
                pass
            return (True, "")

        try:
            self.log("开始浏览器扫码/账号登录流程")
            browser_sign_in(
                str(self.data_dir),
                validate=validate,
                should_stop=lambda: self._login_cancel.is_set() or self.stop_event.is_set(),
                on_status=on_status,
                diag_log=lambda m: self.log("登录诊断：" + m),
            )
            self.log("登录成功")
            self._wake_event.set()
        except SignInCancelled:
            self.log("用户取消了登录")
            self._set_status("idle" if not self.is_logged_in() else "running", "已取消登录" if not self.is_logged_in() else "已连接 · 同步中")
        except SignInClosedError:
            self.log("登录窗口被用户关闭")
            self._set_status("idle" if not self.is_logged_in() else "running", "登录窗口已关闭" if not self.is_logged_in() else "已连接 · 同步中")
        except Exception as e:
            self.log(f"登录失败：{type(e).__name__}: {e}")
            self._set_status("error", "登录失败" if not self.is_logged_in() else "已连接 · 登录未完成", alert=str(e)[:110])
        finally:
            with self.lock:
                self.login_in_progress = False
                self.login_status = ""

    def _complete_login(self, candidate: dict, state: dict) -> bool:
        with self.lock:
            if self._login_cancel.is_set() or self.stop_event.is_set():
                return False
            prev_session = (self.identity or {}).get("cookies", {}).get("sessionid")
            next_session = (candidate.get("cookies") or {}).get("sessionid")
            if prev_session and next_session and prev_session != next_session:
                self._clear_account_state_locked()
            self.identity = candidate
            self.auth_expired = False
            self.device_state = state
            self._last_sent_hash = ""
            self._last_sent_time = 0.0
            with self._pending_lock:
                self._pending = None
            self._save_identity()
            # 登录后不静默自动开启云端同步，由用户确认同步范围后主动开启
            if self.settings.get("local_sync", False):
                if state.get("sync_state") == 1:
                    self._set_status("running", "已连接 · 同步中")
                else:
                    self._set_status("attention", "此设备的互传开关未开启")
            else:
                self._set_status("paused", "已登录 · 请开启自动同步")
            return True

    def _do_logout(self):
        self._login_cancel.set()
        with self.lock:
            self._logging_out = True
            ident = self.identity
        try:
            if ident:
                try:
                    DoubaoClient(ident, timeout=6).report_sign_in(False)
                    self.log("已向豆包服务端上报退出登录（status=2），设备列表将不再显示本机")
                except Exception as e:
                    self.log(f"上报退出登录失败（仍清除本地凭据）：{type(e).__name__}")
            with self.lock:
                self.identity = None
                self.auth_expired = False
                self.device_state = {"sync_state": 0, "supports_copy": False, "can_sync": False}
                self._clear_account_state_locked()
                self._save_identity()
                self._set_status("idle", "未登录豆包账号")
        finally:
            with self.lock:
                self._logging_out = False

    def _do_device_switch(self, on: bool, cmd: dict | None = None):
        if not self.is_logged_in():
            self._set_status("idle", "请先登录豆包账号")
            if cmd is not None:
                self._finish_fast(cmd, False, "请先登录豆包账号")
            return
        try:
            state = self._client().switch_sync(on)
            with self.lock:
                self.device_state = state
            self.log(f"互传开关切换为 {'开' if on else '关'}：sync_state={state['sync_state']}")
            self._wake_event.set()
            if cmd is not None:
                self._finish_fast(cmd, True, f"本机互传开关已{'开启' if on else '关闭'}")
        except DoubaoError as e:
            self._set_status("error", "切换互传开关失败", alert=str(e)[:110])
            self.log(f"切换互传开关失败：{e}")
            if cmd is not None:
                self._finish_fast(cmd, False, f"切换失败：{e}")

    def _do_set_device_sync(self, device_id: str, enabled: bool, device_name: str, cmd: dict | None = None):
        if not device_id or not (self.is_logged_in() and not self.auth_expired):
            if cmd is not None:
                self._finish_fast(cmd, False, "请先登录豆包账号")
            return
        self._refresh_devices_if_due(force=True)
        with self.lock:
            target = next((d for d in self.devices if str(d["device_id"]) == str(device_id)), None)
        if not target:
            if cmd is not None:
                self._finish_fast(cmd, False, "该设备已不在列表中")
            self.log(f"设置设备开关失败：列表中已找不到设备 {device_id}")
            return
        already_on = int(target.get("sync_enabled") or 0) == 1
        label_name = (target.get("device_name") or device_name or "设备")[:12]
        if already_on == enabled:
            if cmd is not None:
                self._finish_fast(cmd, True, f"「{label_name}」互传已处于{'开启' if enabled else '关闭'}状态")
            return
        try:
            self._client().switch_target(target, enabled)
            self.log(f"设备「{target.get('device_name')}」({device_id}) 互传开关已设为 {'开' if enabled else '关'}")
            time.sleep(0.2)
            self._refresh_devices_if_due(force=True)
            if target.get("is_current_device"):
                st = self._client().read_current_device_state()
                with self.lock:
                    self.device_state = st
            self._wake_event.set()
            if cmd is not None:
                self._finish_fast(cmd, True, f"「{label_name}」互传已{'开启' if enabled else '关闭'}")
        except DoubaoError as e:
            self._set_status("error", f"切换「{label_name}」失败", alert=str(e)[:110])
            self.log(f"设置设备 {device_id} 开关失败：{e}")
            if cmd is not None:
                self._finish_fast(cmd, False, f"切换失败：{str(e)[:60]}")

    def _do_toggle_target_device(self, device_id: str, device_name: str, cmd: dict | None = None):
        if not device_id or not (self.is_logged_in() and not self.auth_expired):
            if cmd is not None:
                self._finish_fast(cmd, False, "请先登录豆包账号")
            return
        self._refresh_devices_if_due(force=True)
        with self.lock:
            target = next((d for d in self.devices if str(d["device_id"]) == str(device_id)), None)
        if not target:
            if cmd is not None:
                self._finish_fast(cmd, False, "该设备已不在列表中")
            self.log(f"切换设备开关失败：列表中已找不到设备 {device_id}")
            return
        turn_on = int(target.get("sync_enabled") or 0) != 1
        self._do_set_device_sync(device_id, turn_on, device_name, cmd)

    def _do_manual_send(self, text: str, cmd: dict | None = None):
        text = text or ""
        if not text.strip():
            self._set_status("paused" if not self.settings.get("local_sync") else "running", "文字为空，未发送")
            if cmd is not None:
                self._finish_fast(cmd, False, "文字为空，未发送")
            return
        if not (self.is_logged_in() and not self.auth_expired):
            self._set_status("idle", "请先登录豆包账号")
            if cmd is not None:
                self._finish_fast(cmd, False, "请先登录豆包账号")
            return
        try:
            h = _hash_text(text)
            copy = {"kind": "text", "text": text, "html": "", "hash": h, "source_app": "手动发送"}
            with self.lock:
                self._local_hashes.append((h, time.monotonic()))
            self._send_copy(self._client(), copy)
            with self.lock:
                self._last_sent_hash = h
                self._last_sent_time = time.monotonic()
            if cmd is not None:
                self._finish_fast(cmd, True, f"已发送文字（{len(text)} 字）")
        except DoubaoError as e:
            self._set_status("error", "手动发送失败", alert=str(e)[:110])
            self.log(f"手动发送失败：{e}")
            if cmd is not None:
                self._finish_fast(cmd, False, f"发送失败：{str(e)[:60]}")

    def _do_remove_device(self, device_id: str, device_name: str, cmd: dict | None = None):
        if not device_id or not (self.is_logged_in() and not self.auth_expired):
            if cmd is not None:
                self._finish_fast(cmd, False, "请先登录豆包账号")
            return
        # 不允许移除本机自己
        if self.identity and device_id == str(self.identity.get("device_id")):
            if cmd is not None:
                self._finish_fast(cmd, False, "本机请通过「退出登录」解除关联")
            return
        ok = self._client().remove_other_device(device_id, device_name or "旧设备")
        self.log(f"移除其他设备 {device_name}({device_id})：{'成功' if ok else '未确认成功'}")
        self._refresh_devices_if_due(force=True)
        self._wake_event.set()
        if cmd is not None:
            self._finish_fast(cmd, ok, f"已移除设备「{device_name[:12]}」" if ok else "移除未确认成功，请稍后刷新查看")
