#!/usr/bin/env python3
"""端到端自测（不需要真实豆包账号）：

链路：
    模拟豆包服务端 (127.0.0.1 随机端口)
        ▲  ▼  DoubaoClient 协议收发
    SyncEngine（真实 Windows 剪贴板监听与写入、回声去重、DPAPI 存储）
        ▲  ▼  127.0.0.1 随机端口 Bearer HTTP
    模拟岛仔宿主 GET /status + POST /action ──▶ 岛仔 main.js（QuickJS / Node 验证）

用法：
    python -I tests/selftest.py
"""

import base64
import json
import os
import subprocess
import sys
import tempfile

if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BRIDGE_DIR = ROOT / "bridge"
sys.path.insert(0, str(BRIDGE_DIR))

import clipboard_win as cw  # noqa: E402
import doubao_client as dc  # noqa: E402
from doubao_bridge import BridgeHandler, BridgeServer  # noqa: E402
from sync_engine import SyncEngine  # noqa: E402
from zstd_codec import compress as zstd_compress, decompress as zstd_decompress  # noqa: E402

ME_ID = "100000000000001001"
PHONE_ID = "100000000000002002"
PC2_ID = "100000000000003003"

checks = 0


def check(cond, message):
    global checks
    checks += 1
    if not cond:
        raise AssertionError(f"[失败] {message}")
    print(f"  ✓ {message}")


class MockDoubaoState:
    """模拟豆包 ime.doubao.com 超级互传服务端。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.devices = [
            {"device_id": int(ME_ID), "device_name": "测试电脑", "device_type": 3, "is_current_device": True,
             "sync_enabled": 1, "is_support_copy": True},
            {"device_id": int(PHONE_ID), "device_name": "测试手机", "device_type": 1, "is_current_device": False,
             "sync_enabled": 1, "is_support_copy": True},
            {"device_id": int(PC2_ID), "device_name": "公司电脑", "device_type": 3, "is_current_device": False,
             "sync_enabled": 2, "is_support_copy": True},
        ]
        self.seq = 1000
        self.latest = None          # 当前云端最新剪贴板内容（单槽模型，同真实 pull 接口）
        self.sent_requests = []     # 所有发送请求记录
        self.auth_events = []       # /auth/sync 上报记录
        self.switch_calls = []      # /clipboard/switch 调用记录
        self.upload_threshold = 2 * 1024 * 1024
        self.fail_config_code = 0   # 非 0 时 /clipboard/config 返回该 code 模拟异常

    def push_remote(self, sender_id, sender_name, text=None, html=None, png=None, headerless_zstd=False, url_image=None):
        self.seq += 1
        item = {
            "version_seq": self.seq,
            "from_device_id": sender_id,
            "has_content": True,
        }
        if sender_name:
            item["from_device_name"] = sender_name
        if png is not None:
            if url_image:
                item["image_payload"] = [{"original_url": url_image}]
            else:
                item["image_payload"] = [{
                    "original_image_payload": base64.b64encode(png).decode(),
                    "mime_type": "image/png",
                }]
        elif html:
            item["rich_text_payload"] = {"plain_content": text, "formatted_content": html, "images": []}
        else:
            raw = text.encode("utf-8")
            if headerless_zstd:
                from compression import zstd
                comp = zstd.ZstdCompressor(level=3)
                frame = comp.compress(raw) + comp.flush(zstd.ZstdCompressor.FLUSH_FRAME)
            else:
                frame = zstd_compress(raw)
            item["plain_text_payload"] = {
                "plain_text": base64.b64encode(frame).decode(),
                "is_tos_load": False,
            }
        with self.lock:
            self.latest = item
        return self.seq


class MockDoubaoHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code_http, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code_http)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        st = self.server.state
        parsed = urllib.parse.urlsplit(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        path = parsed.path

        if path == "/cdn/test.png":
            check("Cookie" in self.headers, "下载图片地址时携带了 Cookie")
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(st.latest_png or b"")))
            self.end_headers()
            self.wfile.write(st.latest_png or b"")
            return

        check_auth = self.headers.get("Cookie", "")
        if "sessionid=test_session_abc" not in check_auth and not path.startswith("/cdn/"):
            self._send(401, {"code": 1100, "message": "not login"})
            return

        with st.lock:
            if path == "/api/v2/clipboard/config":
                if st.fail_config_code:
                    self._send(200, {"code": st.fail_config_code, "message": "mock error"})
                    return
                self._send(200, {"code": 0, "data": json.loads(json.dumps(st.devices))})
            elif path == "/api/v2/clipboard/pull":
                latest = json.loads(json.dumps(st.latest)) if st.latest else None
                if latest:
                    latest["has_content"] = True
                self._send(200, {"code": 0, "data": latest or {"has_content": False}})
            else:
                self._send(404, {"code": 404})

    def do_POST(self):
        st = self.server.state
        parsed = urllib.parse.urlsplit(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        path = parsed.path
        body = self._read_body()

        with st.lock:
            if path == "/api/v2/auth/sync":
                rec = {"status": qs.get("status", [""])[0], "device_id": qs.get("device_id", [""])[0],
                       "device_name": qs.get("device_name", [""])[0]}
                st.auth_events.append(rec)
                if rec["status"] == "2":
                    target_id = rec["device_id"] or ME_ID
                    st.devices = [d for d in st.devices if str(d["device_id"]) != str(target_id)]
                self._send(200, {"code": 0, "data": {}})
            elif path == "/api/v2/clipboard/switch":
                doc = json.loads(body.decode("utf-8"))
                st.switch_calls.append(doc)
                for sw in doc.get("switches", []):
                    for d in st.devices:
                        if str(d["device_id"]) == str(sw.get("target_device_id")):
                            assert isinstance(sw.get("target_device_id"), int), "服务端要求 target_device_id 为整数"
                            d["sync_enabled"] = int(sw.get("sync_enabled") or 2)
                self._send(200, {"code": 0, "data": {}})
            elif path == "/api/v2/clipboard/image/token":
                self._send(200, {"code": 0, "data": {"upload_threshold": st.upload_threshold}})
            elif path == "/api/v2/stream/clipboard/text/copy":
                decoded = zstd_decompress(body).decode("utf-8")
                tlen = int(qs.get("text_length", ["0"])[0])
                assert tlen == len(decoded), f"text_length {tlen} != {len(decoded)}"
                st.sent_requests.append({"kind": "text", "text": decoded})
                st.seq += 1
                st.latest = {
                    "version_seq": st.seq, "from_device_id": ME_ID, "from_device_name": "测试电脑",
                    "has_content": True,
                    "plain_text_payload": {"plain_text": base64.b64encode(zstd_compress(decoded.encode())).decode()},
                }
                self._send(200, {"code": 0, "data": {"version_seq": st.seq}})
            elif path == "/api/v2/stream/clipboard/rich/copy":
                doc = json.loads(body.decode("utf-8"))
                pt = doc.get("payload_type")
                content = doc.get("content", {})
                if pt == 2:
                    st.sent_requests.append({"kind": "rich", "text": content.get("plain_content", ""),
                                             "html": content.get("formatted_content", "")})
                    st.latest = {
                        "version_seq": 0, "from_device_id": ME_ID, "from_device_name": "测试电脑", "has_content": True,
                        "rich_text_payload": {"plain_content": content.get("plain_content", ""), "formatted_content": content.get("formatted_content", "")},
                    }
                elif pt == 3:
                    imgs = content.get("images") or []
                    raw = base64.b64decode(imgs[0]["payload"]) if imgs else b""
                    st.sent_requests.append({"kind": "image", "bytes": len(raw), "mime": imgs[0].get("mime_type")})
                    st.latest = {
                        "version_seq": 0, "from_device_id": ME_ID, "from_device_name": "测试电脑", "has_content": True,
                        "image_payload": [{"original_image_payload": imgs[0]["payload"]}],
                    }
                st.seq += 1
                self._send(200, {"code": 0, "data": {"version_seq": st.seq}})
            else:
                self._send(404, {"code": 404})


def wait_until(predicate, timeout=8.0, interval=0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def make_test_png(w=8, h=6):
    rgba = bytearray()
    for y in range(h):
        for x in range(w):
            rgba.extend(((x * 30) % 256, (y * 40) % 256, 180, 255))
    return cw.encode_rgba_png(bytes(rgba), w, h)


def run_plugin_js(input_obj):
    """用岛仔官方 --plugin-test 在真实 QuickJS 沙箱里跑插件（不依赖外部 Node）。"""
    manifest = str(ROOT / "plugin" / "plugin.json")
    mock_path = Path(tempfile.gettempdir()) / f"dz_plugin_mock_{os.getpid()}_{time.time_ns()}.json"
    # 把 input_obj 拆成 MockInput（只支持 refresh；action 用 node 测）
    mock_path.write_text(json.dumps(input_obj, ensure_ascii=False), encoding="utf-8")
    try:
        ps = f"[Console]::OutputEncoding=[Text.Encoding]::UTF8; & 'D:\\Daozai\\daozai.exe' --plugin-test '{manifest}' --input '{mock_path}' 2>&1 | Out-String"
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        out = r.stdout
        if "校验通过" not in out or '{"status"' not in out:
            raise RuntimeError(f"daozai --plugin-test 未通过：{out}")
        idx = out.index('{"status"')
        return json.loads(out[idx:out.rindex('}') + 1])
    finally:
        mock_path.unlink(missing_ok=True)


def run_js_unit_tests():
    """用 Node 对插件的 refresh/action 逻辑做完整单元测试（包括点击设备开关、二次确认移除、手动发送、回执刷新）。"""
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');
const ctx = {};
vm.createContext(ctx);
vm.runInContext(code, ctx);

function assert(c, m) { if (!c) { console.error('FAIL: ' + m); process.exit(1); } console.log('  ✓ ' + m); }

const snap = {
  level: 'running', label: '已连接 · 同步中', logged_in: true, local_sync: true,
  device_sync_state: 1, login_in_progress: false, device_name: '我的电脑',
  stats: { sent_today: 2, recv_today: 1 },
  devices: [
    { id: '111', name: '我的电脑', current: true, sync_enabled: 1, support_copy: true },
    { id: '222', name: '手机A', current: false, sync_enabled: 1, support_copy: true },
    { id: '333', name: '电脑B', current: false, sync_enabled: 2, support_copy: true },
  ],
  recent: [],
};
const baseInput = {
  settings: { show_devices: 'true', show_recent: 'true', notice_on_receive: 'false' },
  storage: null,
  source: { status: 'ready', text: JSON.stringify(snap) },
};

function collectHits(nodes, out = []) {
  for (const n of nodes || []) {
    if (n && n.hit && n.hit.action) out.push(n.hit.action);
    if (n && Array.isArray(n.group)) collectHits(n.group, out);
  }
  return out;
}
function hasText(nodes, target) {
  for (const n of nodes || []) {
    if (n && n.text === target) return true;
    if (n && Array.isArray(n.group) && hasText(n.group, target)) return true;
  }
  return false;
}

let out = ctx.refresh(baseInput);
assert(out && out.status && out.canvas, 'refresh 返回 status 与 canvas');
const allHits = collectHits(out.canvas.nodes);
assert(allHits.includes('dev_off_222') && allHits.includes('dev_on_333') && allHits.includes('dev_rm_222'), '已关联设备绑定稳定设备 ID 与明确开关目标（dev_off_222 / dev_on_333 / dev_rm_222）');

// 默认设置：show_recent 默认关闭
const defaultOut = ctx.refresh({ settings: {}, storage: null, source: baseInput.source });
assert(!collectHits(defaultOut.canvas.nodes).includes('tab_recent'), '默认设置下 show_recent 关闭，不显示最近收发标签');

// 超过 2 台设备（如 8 台）启用画布原生垂直滚动，且所有设备按钮都可点击
const manySnap = JSON.parse(JSON.stringify(snap));
for (let i = 4; i <= 8; i++) {
  manySnap.devices.push({ id: String(i * 111), name: '设备' + i, current: false, sync_enabled: 1, support_copy: true });
}
const manyInput = Object.assign({}, baseInput, { source: { status: 'ready', text: JSON.stringify(manySnap) } });
const manyOut = ctx.refresh(manyInput);
const scrollGrp = manyOut.canvas.nodes.find(n => n && n.id === 'devices_scroll');
assert(scrollGrp && scrollGrp.scroll && scrollGrp.scroll.axis === 'y' && scrollGrp.scroll.content > 156, '多台设备时生成带 scroll.axis=y 的独立滚动分组');
assert(manyOut.canvas.height <= 356, '纯画布高度控制在 356 以内');
const manyHits = collectHits(manyOut.canvas.nodes);
assert(manyHits.includes('dev_off_888') && manyHits.includes('dev_rm_888'), '第 8 台设备的稳定开关和移除按钮全部保留在滚动区内');
const sw8 = ctx.action(Object.assign({}, manyInput, { action: { id: 'dev_off_888', form: {} } }));
assert(sw8.request && sw8.request.body.action === 'set_device_sync' && sw8.request.body.device_id === '888' && sw8.request.body.enabled === false, '点击滚动区底部的第 8 台设备开关下发 set_device_sync(888, false)');
assert(sw8.canvas.nodes.some(n => n && n.id === 'floating_tip'), '操作反馈以悬浮 tips 气泡展示');
const dismissed = ctx.action(Object.assign({}, manyInput, { action: { id: 'dismiss_tip', form: {} }, storage: sw8.storage }));
assert(!dismissed.canvas.nodes.some(n => n && n.id === 'floating_tip'), '点击悬浮 tips 可立即关闭提示');

// 设备重排/移除后点击旧按钮 ID，仍精确指向稳定设备 ID 且不误操作其他设备
const reorderedSnap = JSON.parse(JSON.stringify(snap));
reorderedSnap.devices = [reorderedSnap.devices[0], reorderedSnap.devices[2], reorderedSnap.devices[1]];
const reorderedInput = Object.assign({}, baseInput, { source: { status: 'ready', text: JSON.stringify(reorderedSnap) } });
let a = ctx.action(Object.assign({}, reorderedInput, { action: { id: 'dev_off_222', form: {} } }));
assert(a.request && a.request.method === 'POST' && a.request.body.action === 'set_device_sync' && a.request.body.device_id === '222' && a.request.body.enabled === false, '列表重排后点击 dev_off_222 仍精确关闭手机A（222），不误触电脑B（333）');

// 移除不存在的设备不会误删列表里的其他设备
let rmMissing = ctx.action(Object.assign({}, baseInput, { action: { id: 'dev_rm_999', form: {} } }));
assert(!rmMissing.request && !rmMissing.storage.confirmRemoveId, '移除已不存在的设备 ID 时安全拦截不误删');

// 点击电脑B移除 (dev_rm_333) 第一次：只弹确认，不发请求
let rm1 = ctx.action(Object.assign({}, baseInput, { action: { id: 'dev_rm_333', form: {} } }));
assert(!rm1.request && rm1.storage.confirmRemoveId === '333', '第一次点移除只进入二次确认状态，不发送移除请求');

// 10 秒内第二次点移除：发请求
let rm2 = ctx.action(Object.assign({}, baseInput, { action: { id: 'dev_rm_333', form: {} }, storage: rm1.storage }));
assert(rm2.request && rm2.request.body.action === 'remove_device' && rm2.request.body.device_id === '333', '二次确认后发送 remove_device(333)');

// 手动发送：带 request_id 防重；pending / failed 均保留草稿，仅 confirmed succeeded 才清空文本框
let ms = ctx.action(Object.assign({}, baseInput, { action: { id: 'send_manual', form: { send_text: ' 手动发的内容 ' } } }));
assert(ms.request && ms.request.body.action === 'send_text' && ms.request.body.text === '手动发的内容' && typeof ms.request.body.request_id === 'string' && ms.request.body.request_id.startsWith('send-'), '手动发送把输入框文本与幂等 request_id 放进 POST body');
const sendLabelBefore = ms.status.fields[0].label;
let msPending = ctx.action(Object.assign({}, baseInput, {
  storage: ms.storage,
  action: { id: 'send_manual', form: {}, lastWrite: { status: 200, body: { ok: false, status: 'pending', message: '操作仍在后台处理' } } }
}));
assert(msPending.status.fields[0].label === sendLabelBefore && msPending.storage.bannerState === 'running', '手动发送 pending（超时处理中）时保留文本框草稿不误清空');
let msErr = ctx.action(Object.assign({}, baseInput, {
  storage: ms.storage,
  action: { id: 'send_manual', form: {}, lastWrite: { status: 200, body: { ok: false, status: 'failed', message: '发送失败' } } }
}));
assert(msErr.status.fields[0].label === sendLabelBefore && msErr.storage.bannerState === 'error', '手动发送失败时保留文本框草稿不清空');
let msOk = ctx.action(Object.assign({}, baseInput, {
  storage: ms.storage,
  action: { id: 'send_manual', form: {}, lastWrite: { status: 200, body: { ok: true, status: 'succeeded', message: '已发送文字（6 字）', snapshot: snap } } }
}));
assert(msOk.status.fields[0].label !== sendLabelBefore, '手动发送确认 succeeded 后切换 field.label 触发岛仔清空输入框');

// lastWrite 回执用返回的新 snapshot 立即更新状态与横幅
const newSnap = JSON.parse(JSON.stringify(snap));
newSnap.devices[1].sync_enabled = 2;
let ack = ctx.action(Object.assign({}, baseInput, {
  action: { id: 'dev_off_222', form: {}, lastWrite: { status: 200, body: { ok: true, status: 'succeeded', message: '「手机A」互传已关闭', snapshot: newSnap } } }
}));
assert(ack.status.label.indexOf('已关闭') !== -1, 'lastWrite 回执更新顶部状态横幅为最新结果');
function findNodeByAction(nodes, actId) {
  for (const n of nodes || []) {
    if (n && n.hit && n.hit.action === actId) return n;
    if (n && Array.isArray(n.group)) {
      const found = findNodeByAction(n.group, actId);
      if (found) return found;
    }
  }
  return null;
}
const swNodeOff = findNodeByAction(ack.canvas.nodes, 'dev_on_222');
const foundOff = !!(swNodeOff && swNodeOff.hover && swNodeOff.hover.hint.indexOf('已关闭') !== -1
  && swNodeOff.group.some(g => g && g.rect && g.fill === '$track'));
assert(foundOff, 'lastWrite 回执立即更新画布中手机A的 Switch 开关状态为关闭（动作切换为 dev_on_222）');

// 退出登录回执清空 storage 里的提醒游标和确认状态
const loggedOutSnap = Object.assign({}, snap, { logged_in: false, devices: [], recent: [], last_recv: null });
const loAck = ctx.action(Object.assign({}, baseInput, {
  storage: { lastNoticeReady: true, lastNoticeId: 'boot-2', confirmRemoveId: '333', confirmRemoveAt: Date.now() },
  action: { id: 'top_0', form: {}, lastWrite: { status: 200, body: { ok: true, status: 'accepted', message: '正在退出', snapshot: loggedOutSnap } } }
}));
assert(!loAck.storage.lastNoticeId && !loAck.storage.lastNoticeReady && !loAck.storage.confirmRemoveId, '退出登录回执清空上一账号的 storage 提醒游标与确认状态');

// 未授权（source.status = unconfigured）不崩溃
let un = ctx.refresh({ settings: {}, source: { status: 'unconfigured' } });
assert(un.status.state === 'offline' && typeof un.status.alert === 'string', '未授权数据源时显示离线提示而不报错');

// 登录按钮：未登录发 login，已登录发 logout
let lg = ctx.action(Object.assign({}, baseInput, { source: { status: 'ready', text: JSON.stringify(Object.assign({}, snap, { logged_in: false })) }, action: { id: 'top_0', form: {} } }));
assert(lg.request && lg.request.body.action === 'login', '未登录时点主按钮触发 login');
let lo = ctx.action(Object.assign({}, baseInput, { action: { id: 'top_0', form: {} } }));
assert(lo.request && lo.request.body.action === 'logout', '已登录时点主按钮触发 logout');

// 设置项 show_devices / show_recent 与标签页切换
const tabSw = ctx.action(Object.assign({}, baseInput, { action: { id: 'tab_recent', form: {} } }));
assert(tabSw.storage.activeTab === 'recent' && hasText(tabSw.canvas.nodes, '暂无最近收发记录'), '切到最近收发标签页且无记录时显示占位提示');
const onlyRecent = ctx.refresh(Object.assign({}, baseInput, { settings: { show_devices: 'false', show_recent: 'true' } }));
assert(!collectHits(onlyRecent.canvas.nodes).includes('dev_off_222') && hasText(onlyRecent.canvas.nodes, '暂无最近收发记录'), '关闭 show_devices 后隐藏设备列表并只显示最近收发');
const noneShown = ctx.refresh(Object.assign({}, baseInput, { settings: { show_devices: 'false', show_recent: 'false' } }));
assert(noneShown.canvas.height === 166 && !collectHits(noneShown.canvas.nodes).includes('tab_recent'), '同时关闭 show_devices 和 show_recent 后收起下方列表区域');
// 登出/未登录状态下不显示冗余的「未登录」底部红色 tips，真正的登录错误仍展示
const loggedOutWithRedundantAlert = ctx.refresh(Object.assign({}, baseInput, {
  source: { status: 'ready', text: JSON.stringify(Object.assign({}, snap, { logged_in: false, level: 'idle', label: '未登录豆包账号', alert: '未登录' })) }
}));
assert(!loggedOutWithRedundantAlert.canvas.nodes.some(n => n && n.id === 'floating_tip') && !loggedOutWithRedundantAlert.status.alert, '未登录时不显示冗余的底部「未登录」红色 tips');
const loggedOutRealErr = ctx.refresh(Object.assign({}, baseInput, {
  source: { status: 'ready', text: JSON.stringify(Object.assign({}, snap, { logged_in: false, level: 'error', label: '登录失败', alert: '浏览器启动失败' })) }
}));
assert(loggedOutRealErr.canvas.nodes.some(n => n && n.id === 'floating_tip'), '未登录时的真实登录失败告警仍保留底部 tips');
// 最近收发中较长的应用名（如 t3 code (nightly)）完整展示不被硬截断，且所有 hover.hint 严格在 1..40 字内
function assertHoverHintsValid(nodes) {
  for (const n of nodes || []) {
    if (n && n.hover && typeof n.hover.hint === 'string') {
      const len = Array.from(n.hover.hint).length;
      assert(len >= 1 && len <= 40, 'hover.hint 长度合规(' + len + '): ' + n.hover.hint);
    }
    if (n && Array.isArray(n.group)) assertHoverHintsValid(n.group);
  }
}
const recentSnap = JSON.parse(JSON.stringify(snap));
recentSnap.alert = '这是一条超过四十个字的测试告警提示信息用来验证顶部概览卡悬停提示不会超长报错导致岛仔拒绝渲染页面';
recentSnap.recent = [
  { time: '00:32:32', label: '00:32:32 ↑字 · 豆包剪切板同步这是一段很长的剪贴板预览文字', detail: 't3 code (nightly)' },
  { time: '00:33:13', label: '00:33:13 ↑字 · 测试', detail: 'A Very Long Application Name That Exceeds Forty Characters' },
];
const recentTab = ctx.refresh(Object.assign({}, baseInput, {
  storage: { activeTab: 'recent' },
  source: { status: 'ready', text: JSON.stringify(recentSnap) },
}));
assert(hasText(recentTab.canvas.nodes, 't3 code (nightly)'), '最近收发完整显示较长应用名 t3 code (nightly)');
assertHoverHintsValid(recentTab.canvas.nodes);

// 收到远端剪贴板时提醒：即使 recent[0] 已被后续本机复制覆盖，last_recv 仍能精准触发 out.notice；首次加载不误弹旧记录
const initRecvSnap = JSON.parse(JSON.stringify(snap));
initRecvSnap.last_recv = { id: 'boot1-1', seq: 1, time: '00:49:21', kind: 'text', preview: '历史消息', source: 'Xiaomi 15' };
const nInit = ctx.refresh({
  settings: { show_devices: 'true', show_recent: 'true', notice_on_receive: 'true' },
  storage: null,
  source: { status: 'ready', text: JSON.stringify(initRecvSnap) },
});
assert(!nInit.notice && nInit.storage.lastNoticeReady === true && nInit.storage.lastNoticeId === 'boot1-1', '首次刷新记录历史基线，不误弹旧远端剪贴板提醒');

const nextRecvSnap = JSON.parse(JSON.stringify(snap));
nextRecvSnap.recent = [{ time: '00:55:02', label: '00:55:02 ↑字 · 本机刚复制', detail: 'weixin' }];
nextRecvSnap.last_recv = { id: 'boot1-2', seq: 2, time: '00:55:01', kind: 'text', preview: '手机发来的新文字', source: 'Xiaomi 15' };
const nFire = ctx.refresh({
  settings: { show_devices: 'true', show_recent: 'true', notice_on_receive: 'true' },
  storage: nInit.storage,
  source: { status: 'ready', text: JSON.stringify(nextRecvSnap) },
});
assert(nFire.notice && nFire.notice.id === 'recv-boot1-2' && nFire.notice.title.includes('Xiaomi 15') && nFire.notice.openPage === true, '远端新剪贴板即便被本机复制顶掉 recent[0] 仍准确触发提醒');
const nDup = ctx.refresh({
  settings: { show_devices: 'true', show_recent: 'true', notice_on_receive: 'true' },
  storage: nFire.storage,
  source: { status: 'ready', text: JSON.stringify(nextRecvSnap) },
});
assert(!nDup.notice, '同一条远端剪贴板不重复触发提醒');
const nOff = ctx.refresh({
  settings: { show_devices: 'true', show_recent: 'true', notice_on_receive: 'false' },
  storage: nInit.storage,
  source: { status: 'ready', text: JSON.stringify(nextRecvSnap) },
});
assert(!nOff.notice, '关闭 notice_on_receive 时不触发提醒');
console.log('JS unit tests passed');
"""
    r = subprocess.run(["node", "-e", node_script, str(ROOT / "plugin" / "main.js")], capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0:
        raise RuntimeError(f"Node JS 单元测试失败：\n{r.stdout}\n{r.stderr}")
    for line in r.stdout.splitlines():
        if line.startswith("  ✓"):
            global checks
            checks += 1
            print(line)


def run_review_regression_tests():
    """不碰真实剪贴板与真实账号的离线回归测试，覆盖安全/隐私/取消登录/操作状态/稳定设备ID。"""
    import sync_engine as se

    print("\n=== 离线回归测试（审查意见专项）===")
    mstate = MockDoubaoState()
    mock_http = ThreadingHTTPServer(("127.0.0.1", 0), MockDoubaoHandler)
    mock_http.state = mstate
    threading.Thread(target=mock_http.serve_forever, daemon=True).start()
    old_base = dc.DoubaoClient.BASE_URL
    dc.DoubaoClient.BASE_URL = f"http://127.0.0.1:{mock_http.server_port}"

    try:
        with tempfile.TemporaryDirectory(prefix="dz_review_test_") as tmp:
            eng = SyncEngine(tmp)
            # 1. 默认 local_sync=False、show_preview=False
            check(eng.settings["local_sync"] is False, "默认 local_sync 为关闭（需用户主动开启）")
            check(eng.settings["show_preview"] is False, "默认 show_preview 为关闭（/status 与通知不回传正文）")

            # 2. 登录成功不自动开启同步，且取消登录后不会稍后建连
            cancelled_called = threading.Event()
            orig_bsi = se.browser_sign_in

            def fake_blocking_sign_in(work_dir, validate=None, should_stop=None, on_status=None, **kw):
                for _ in range(100):
                    if should_stop and should_stop():
                        cancelled_called.set()
                        raise se.SignInCancelled("cancelled")
                    time.sleep(0.02)
                raise AssertionError("cancel_login 未能及时中断登录")

            se.browser_sign_in = fake_blocking_sign_in
            eng.start()
            try:
                t0 = time.monotonic()
                res_login = eng.submit_action({"action": "login"})
                check(res_login.get("status") == "accepted", "触发 login 返回 status=accepted")
                time.sleep(0.08)
                res_cancel = eng.submit_action({"action": "cancel_login"})
                ok_cancel = cancelled_called.wait(timeout=1.5)
                dt = time.monotonic() - t0
                check(res_cancel.get("ok") and ok_cancel and dt < 1.2, f"cancel_login 立即中断阻塞中的登录流程（耗时 {dt:.2f}s）")
                time.sleep(0.1)
                check(not eng.is_logged_in() and not Path(tmp, "identity.dat").exists(), "未扫码取消登录后不会建立连接或写入凭据")
            finally:
                se.browser_sign_in = orig_bsi

            # 3. 正常登录完成：不自动开启 local_sync
            ident = {"device_id": int(ME_ID), "device_name": "虚构电脑", "cookies": {"sessionid": "test_session_abc"}}
            eng._login_cancel.clear()
            ok_done = eng._complete_login(ident, {"sync_state": 1, "supports_copy": True, "can_sync": True})
            check(ok_done and eng.is_logged_in() and eng.settings["local_sync"] is False, "登录完成后保持 local_sync=False，等待用户主动开启")

            # 4. 默认隐私：recent 和 last_recv 不回传剪贴板正文
            secret_text = "绝密测试文字_DO_NOT_LEAK_98765"
            eng._record_activity("recv", "text", secret_text, f"文字（{len(secret_text)} 字）", "虚构手机", len(secret_text.encode()))
            snap_priv = eng.snapshot()
            snap_json = json.dumps(snap_priv, ensure_ascii=False)
            check(secret_text not in snap_json and "文字（" in snap_priv["recent"][0]["label"], "默认隐私模式下 /status 不回传剪贴板正文，仅显示时间与类型字数")
            check(snap_priv["last_recv"]["summary"] == f"文字（{len(secret_text)} 字）", "last_recv 默认仅返回元信息摘要而非正文")

            # 5. 稳定设备 ID + 明确目标状态 set_device_sync（重排/缺失/连点幂等）
            res_off = eng.submit_action({"action": "set_device_sync", "device_id": PHONE_ID, "device_name": "测试手机", "enabled": False})
            check(res_off.get("ok") and res_off.get("status") == "succeeded" and next(d for d in mstate.devices if str(d["device_id"]) == PHONE_ID)["sync_enabled"] == 2,
                  "set_device_sync(PHONE_ID, False) 精确关闭目标设备并返回 status=succeeded")
            # 连点第二次关闭仍保持关闭（幂等，不误反转）
            sw_count_before = len(mstate.switch_calls)
            res_off2 = eng.submit_action({"action": "set_device_sync", "device_id": PHONE_ID, "device_name": "测试手机", "enabled": False})
            check(res_off2.get("ok") and res_off2.get("status") == "succeeded" and len(mstate.switch_calls) == sw_count_before,
                  "重复点击关闭同一设备幂等返回成功，不误反转或重复请求")
            # 不存在的设备明确失败，不误动其他设备
            res_missing = eng.submit_action({"action": "set_device_sync", "device_id": "999999999999999999", "enabled": True})
            check(not res_missing.get("ok") and res_missing.get("status") == "failed", "操作不存在设备 ID 返回 status=failed，不误伤其他设备")

            # 6. send_text 幂等防重 + 超时返回 pending（ok=False）
            mstate.sent_requests.clear()
            r1 = eng.submit_action({"action": "send_text", "text": "虚构发送内容A", "request_id": "req-abc-1"})
            r2 = eng.submit_action({"action": "send_text", "text": "虚构发送内容A", "request_id": "req-abc-1"})
            check(r1.get("status") == "succeeded" and r2.get("status") == "succeeded" and len(mstate.sent_requests) == 1,
                  "相同 request_id 重试手动发送被幂等去重，云端只发 1 次")

            # 模拟慢发送触发 2.1s 超时：必须返回 ok=False, status='pending'
            orig_send = eng._do_manual_send

            def slow_send(text, cmd=None):
                time.sleep(2.4)
                orig_send(text, cmd)

            eng._do_manual_send = slow_send
            try:
                r_slow = eng.submit_action({"action": "send_text", "text": "慢发送内容B", "request_id": "req-slow-1"})
                check(r_slow.get("ok") is False and r_slow.get("status") == "pending", "快速动作超 2.1s 未完成返回 ok=False, status=pending（不伪装成功）")
                r_dup_pending = eng.submit_action({"action": "send_text", "text": "慢发送内容B", "request_id": "req-slow-1"})
                check(r_dup_pending.get("ok") is False and r_dup_pending.get("status") == "pending", "处理中重试同一 request_id 返回 pending 不重复发送")
                time.sleep(2.6)
            finally:
                eng._do_manual_send = orig_send

            # 7. 退出登录彻底清空 recent / last_recv / devices / stats / pending
            eng.submit_action({"action": "logout"})
            ok_out = wait_until(lambda: not eng.is_logged_in() and not Path(tmp, "identity.dat").exists(), timeout=5)
            snap_out = eng.snapshot()
            check(ok_out and snap_out["recent"] == [] and snap_out["last_recv"] is None
                  and snap_out["devices"] == [] and snap_out["stats"]["recv_total"] == 0,
                  "退出登录彻底清空 recent、last_recv、devices 与统计计数")

            # 8. 默认 Bearer 凭据保护（BridgeServer 带 token 时 401/200）
            bridge = BridgeServer(("127.0.0.1", 0), BridgeHandler, eng, "fixed_secret_token_xyz")
            bport = bridge.server_port
            threading.Thread(target=bridge.serve_forever, daemon=True).start()
            try:
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{bport}/status", timeout=2)
                    check(False, "无 Bearer 凭据应被拒")
                except urllib.error.HTTPError as e:
                    check(e.code == 401, "桥接默认 Bearer 鉴权拒绝无凭据请求（401）")
                req_ok = urllib.request.Request(f"http://127.0.0.1:{bport}/status", headers={"Authorization": "Bearer fixed_secret_token_xyz"})
                with urllib.request.urlopen(req_ok, timeout=2) as resp:
                    check(resp.status == 200, "携带有效 Bearer 凭据读取 /status 返回 200")
            finally:
                bridge.shutdown()
                bridge.server_close()
            eng.stop()
    finally:
        dc.DoubaoClient.BASE_URL = old_base
        mock_http.shutdown()
        mock_http.server_close()


def main():
    print("=== 1. 插件清单、JS 逻辑与画布校验 ===")
    # 官方 daozai --plugin-test
    manifest = str(ROOT / "plugin" / "plugin.json")
    ps = f"[Console]::OutputEncoding=[Text.Encoding]::UTF8; & 'D:\\Daozai\\daozai.exe' --plugin-test '{manifest}' 2>&1 | Out-String"
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    check("校验通过" in r.stdout and r.returncode == 0, f"岛仔 daozai --plugin-test 通过（耗时输出见脚本）")
    run_plugin_js({"settings": {"show_devices": "true"}, "sources": {"default": {"status": "ready", "text": json.dumps({"logged_in": True, "devices": []})}}})
    check("已登录空设备列表场景在 QuickJS 下通过官方试跑", True)
    run_js_unit_tests()

    print("\n=== 2. 启动模拟豆包服务端 ===")
    mstate = MockDoubaoState()
    mstate.latest_png = make_test_png(16, 12)
    mock_http = ThreadingHTTPServer(("127.0.0.1", 0), MockDoubaoHandler)
    mock_http.state = mstate
    threading.Thread(target=mock_http.serve_forever, daemon=True).start()
    dc.DoubaoClient.BASE_URL = f"http://127.0.0.1:{mock_http.server_port}"
    check(f"模拟服务端运行在 {dc.DoubaoClient.BASE_URL}", True)

    print("\n=== 3. DoubaoClient 协议单元测试 ===")
    ident = {"device_id": int(ME_ID), "device_name": "测试电脑", "cookies": {"sessionid": "test_session_abc"}}
    client = dc.DoubaoClient(ident, timeout=5)
    st = client.read_current_device_state()
    check(st["can_sync"] and st["sync_state"] == 1, "读取本机互传状态：已开启")

    devices = client.read_devices()
    check(len(devices) == 3 and sum(1 for d in devices if d["is_current_device"]) == 1, "读取账号下 3 台已关联设备")

    # 纯文本压缩解压（中文 + emoji）
    seq = client.send_text("你好豆包 🎉 hello")
    check(seq > 0 and mstate.sent_requests[-1]["text"] == "你好豆包 🎉 hello", "纯文本 zstd+Base64 发送并被服务端还原")

    # 无原始大小头的流式 zstd 帧解码（豆包 IME 实际可能发来的格式）
    mstate.push_remote(PHONE_ID, "测试手机", text="无长度头的zstd测试", headerless_zstd=True)
    item = client.decode_item(client.latest())
    check(item and item["kind"] == "text" and item["text"] == "无长度头的zstd测试", "解析远端无长度头流式 zstd 纯文本成功")

    # 富文本发送与接收
    client.send_rich("加粗文字", "<b>加粗</b>文字")
    check(mstate.sent_requests[-1]["kind"] == "rich" and mstate.sent_requests[-1]["html"] == "<b>加粗</b>文字", "富文本 HTML 发送成功")

    mstate.push_remote(PHONE_ID, "测试手机", text="标题正文", html="<h1>标题</h1>正文")
    item = client.decode_item(client.latest())
    check(item and item["text"] == "标题正文" and item["html"] == "<h1>标题</h1>正文", "远端富文本 plain + formatted 解析成功")

    # 图片内嵌与 URL 下载
    png = make_test_png(10, 10)
    mstate.push_remote(PHONE_ID, "测试手机", png=png)
    item = client.decode_item(client.latest())
    check(item and item["kind"] == "image" and item["image"] == png, "远端内嵌 Base64 图片解析成功")

    mstate.push_remote(PHONE_ID, "测试手机", png=png, url_image=f"{dc.DoubaoClient.BASE_URL}/cdn/test.png")
    # url 下载强制 https 白名单检查，测试 _safe_download_url 拒绝非 https / 未知域名
    from doubao_client import _safe_download_url
    check(not _safe_download_url("http://evil.example.com/a.png") and not _safe_download_url("https://ime.doubao.com:8443/a.png"), "图片下载地址白名单拒绝非 443/非信任域名")

    # 大小阈值
    mstate.upload_threshold = 100
    try:
        client.send_image(make_test_png(30, 30), 30, 30)
        raise AssertionError("超过 upload_threshold 应当抛 DoubaoImageTooLargeError")
    except dc.DoubaoImageTooLargeError:
        check(True, "图片超过服务端 upload_threshold 时拒绝并提示")

    print("\n=== 4. DPAPI 加密与同步引擎端到端（真实 Windows 剪贴板）===")
    with tempfile.TemporaryDirectory(prefix="dz_sync_test_") as tmp:
        eng = SyncEngine(tmp)
        # 使用 save/load DPAPI 存储登录态
        eng.identity = ident
        eng._save_identity()
        eng2 = SyncEngine(tmp)
        check(eng2.identity and eng2.identity["cookies"]["sessionid"] == "test_session_abc", "DPAPI 加密保存与读取登录凭据成功")
        raw_file = Path(tmp, "identity.dat").read_bytes()
        check(b"test_session_abc" not in raw_file, "磁盘上的 identity.dat 不包含明文 sessionid")

        # 跳过 network watch，使用被测的 eng2 启动完整引擎与 HTTP 桥接
        eng2.settings["poll_seconds"] = 1.0
        eng2.settings["_save_off"] = True  # 不影响
        eng2.start()

        token = "test_bearer_token_123456"
        bridge = BridgeServer(("127.0.0.1", 0), BridgeHandler, eng2, token)
        bport = bridge.server_port
        threading.Thread(target=bridge.serve_forever, daemon=True).start()

        try:
            # 未带凭据 401（当显式配置了 token 时）
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{bport}/status", timeout=2)
                check(False, "启用 token 时无凭据访问应被拒绝")
            except urllib.error.HTTPError as e:
                check(e.code == 401, "桥接启用 token 时无 Bearer 凭据返回 401")

            # 带浏览器 Origin 头或非法 Host 头拒绝（防 CSRF / DNS Rebinding）
            try:
                req_csrf = urllib.request.Request(
                    f"http://127.0.0.1:{bport}/status",
                    headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"},
                )
                urllib.request.urlopen(req_csrf, timeout=2)
                check(False, "带 Origin 头的跨站请求应被拒绝")
            except urllib.error.HTTPError as e:
                check(e.code == 403, "桥接拒绝带浏览器 Origin 头的跨站请求（403）")

            # 默认免凭据模式（token=""）可直接访问，但仍拦截 Origin 跨站
            bridge.token = ""
            with urllib.request.urlopen(f"http://127.0.0.1:{bport}/status", timeout=2) as resp:
                check(resp.status == 200, "默认免凭据模式无需 Bearer 即可读取 /status")
            try:
                urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{bport}/status", headers={"Origin": "https://evil.example"}),
                    timeout=2,
                )
                check(False, "免凭据模式下 Origin 跨站请求仍应被拒绝")
            except urllib.error.HTTPError as e:
                check(e.code == 403, "免凭据模式下仍拒绝带 Origin 头的跨站请求（403）")
            bridge.token = token

            def get_status():
                req = urllib.request.Request(f"http://127.0.0.1:{bport}/status", headers={"Authorization": f"Bearer {token}"})
                t0 = time.monotonic()
                with urllib.request.urlopen(req, timeout=2) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                dt = (time.monotonic() - t0) * 1000
                assert dt < 500, f"GET /status 太慢：{dt:.0f}ms"
                return data

            # 等待引擎首次连上模拟服务端
            ok = wait_until(lambda: get_status()["level"] == "running" and len(get_status()["devices"]) == 3, timeout=10)
            snap = get_status()
            check(ok and snap["local_sync"] and snap["device_sync_state"] == 1, "引擎启动并连上豆包服务，状态快照包含 3 台设备")

            # 本机复制 -> 应发送到豆包服务端
            mstate.sent_requests.clear()
            test_text_1 = f"岛仔端到端本机发送测试_{int(time.time())}"
            cw.write_clipboard_text(test_text_1)
            ok = wait_until(lambda: any(r["kind"] == "text" and r["text"] == test_text_1 for r in mstate.sent_requests), timeout=8)
            check(ok, "真实 Windows 剪贴板复制文字 → 引擎捕获并发送到豆包云端")

            # 回声抑制：本机这条被服务端拉回来时不再重复写剪贴板/计数
            before_recv = get_status()["stats"]["recv_total"]
            time.sleep(2.5)
            after = get_status()
            check(after["stats"]["recv_total"] == before_recv, "服务端回传本机刚发过的内容时被回声抑制，不重复写入")

            # 远端手机复制文字（模拟真实 /pull 不返回 from_device_name，只返回 from_device_id）-> 按设备列表映射出设备名
            remote_text = f"来自手机豆包输入法_{int(time.time())}"
            mstate.push_remote(PHONE_ID, "", text=remote_text, headerless_zstd=True)
            ok = wait_until(lambda: (cw.read_clipboard_current() or {}).get("text") == remote_text, timeout=8)
            snap_recv = get_status()
            recent_src = snap_recv["recent"][0]["detail"] if snap_recv.get("recent") else ""
            check(ok and recent_src == "测试手机", f"手机发来文字 → 写入剪贴板并按设备 ID 还原来源设备名（{recent_src}）")

            # 远端写入不回流（不会把刚收到的内容再发给云端）
            sent_before = len(mstate.sent_requests)
            time.sleep(2.5)
            check(len(mstate.sent_requests) == sent_before, "远端写入剪贴板后不会回流重发给云端（防循环）")

            # 远端图片 -> 真实剪贴板
            remote_png = make_test_png(14, 9)
            mstate.push_remote(PHONE_ID, "测试手机", png=remote_png)
            ok = wait_until(lambda: (cw.read_clipboard_current() or {}).get("kind") == "image", timeout=8)
            check(ok, "手机发来图片 → 引擎解码写入真实 Windows 剪贴板（图像格式）")

            # 隐私格式测试：CanIncludeInClipboardHistory=0 时不发送
            mstate.sent_requests.clear()
            if not cw._open_clipboard():
                raise AssertionError("open clipboard failed")
            try:
                cw.user32.EmptyClipboard()
                cw._set_global(cw.CF_UNICODETEXT, "密码绝不发送".encode("utf-16-le") + b"\x00\x00")
                hist_fmt = cw.user32.RegisterClipboardFormatW("CanIncludeInClipboardHistory")
                cw._set_global(hist_fmt, (0).to_bytes(4, "little"))
            finally:
                cw.user32.CloseClipboard()
            time.sleep(2.5)
            check(len(mstate.sent_requests) == 0, "带 CanIncludeInClipboardHistory=0 隐私标记的内容不被读取和发送")
            # 清掉隐私标记
            cw.write_clipboard_text("恢复正常标记")

            # 设备开关切换：关闭手机A的互传（对齐 BrimDeck / 输入法已关联设备）
            def post_action(payload):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{bport}/action",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=4) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            res = post_action({"action": "toggle_device", "device_id": int(PHONE_ID), "device_name": "测试手机"})
            phone_now = next(d for d in mstate.devices if str(d["device_id"]) == PHONE_ID)
            phone_in_snap = next((d for d in res.get("snapshot", {}).get("devices", []) if d["id"] == PHONE_ID), None)
            check(res.get("ok") and phone_now["sync_enabled"] == 2 and phone_in_snap and phone_in_snap["sync_enabled"] == 2,
                  "POST toggle_device 立即关闭手机A互传，并在返回的快照中反映已关闭")

            res2 = post_action({"action": "toggle_device", "device_id": int(PHONE_ID), "device_name": "测试手机"})
            check(res2.get("ok") and next(d for d in mstate.devices if str(d["device_id"]) == PHONE_ID)["sync_enabled"] == 1,
                  "再次 toggle_device 重新开启手机A互传")

            # 暂停本地同步后，本机复制不再发送
            res_pause = post_action({"action": "pause_sync"})
            mstate.sent_requests.clear()
            cw.write_clipboard_text("暂停期间不应发送_" + str(time.time()))
            time.sleep(2.0)
            check(res_pause.get("ok") and len(mstate.sent_requests) == 0, "本地暂停同步后，本机复制不发送")
            post_action({"action": "start_sync"})

            # 移除其他设备（公司电脑），但拒绝移除本机
            res_rm = post_action({"action": "remove_device", "device_id": int(PC2_ID), "device_name": "公司电脑"})
            check(res_rm.get("ok") and all(str(d["device_id"]) != PC2_ID for d in mstate.devices), "移除其他已关联设备成功")
            res_rm_self = post_action({"action": "remove_device", "device_id": int(ME_ID), "device_name": "测试电脑"})
            check(any(str(d["device_id"]) == ME_ID for d in mstate.devices), "保护本机不被 remove_device 误删")

            # 退出登录：向服务端发 status=2 并清掉本机加密凭据（且不产生「未登录」告警或残留设备）
            post_action({"action": "logout"})
            ok = wait_until(lambda: not eng2.is_logged_in() and not Path(tmp, "identity.dat").exists(), timeout=5)
            snap_after_logout = get_status()
            check(ok and any(e["status"] == "2" and e["device_id"] in ("", ME_ID) for e in mstate.auth_events)
                  and snap_after_logout.get("alert") is None
                  and not snap_after_logout.get("auth_expired")
                  and snap_after_logout.get("devices") == [],
                  "退出登录：通知服务端下线本机、删除本地凭据且无「未登录」误报和残留设备")

            # 事件日志不包含剪贴板正文
            log_content = Path(tmp, "events.log").read_text(encoding="utf-8")
            check(test_text_1 not in log_content and remote_text not in log_content, "events.log 只记元信息，不含剪贴板正文")
        finally:
            bridge.shutdown()
            bridge.server_close()
            eng2.stop()

    mock_http.shutdown()
    mock_http.server_close()
    print(f"\n全部通过：共 {checks} 项检查 ✔")


if __name__ == "__main__":
    main()
