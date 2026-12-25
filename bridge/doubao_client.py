"""豆包输入法「超级互传」协议客户端。

接口与参数参照 BrimDeck DoubaoSyncClient.cs（对齐官方 Windows 客户端 1.0.0.23 的请求形态）。
注意：非官方公开接口，官方更新后可能调整。
"""

import base64
import http.client
import json
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from zstd_codec import compress as zstd_compress, decompress as zstd_decompress

HOST = "ime.doubao.com"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_TEXT_BYTES = 256 * 1024
MAX_REMOTE_TEXT_BYTES = 1024 * 1024
MAX_HTML_CHARS = 512 * 1024
STATIC_QUERY_SUFFIX = (
    "x_device_type=3&aid=685343&device_platform=windows&device_type=windows"
    "&os=windows&channel=release&version_name=1.0.0&version_code=1000023&update_version_code=1000023"
)
COOKIE_HOSTS = {"ime.doubao.com", "p0-ime-clip-private.byteimg.com", "p0-ime-clip2-private.byteimg.com"}
ALLOWED_IMAGE_CDN_SUFFIX = (".byteimg.com", ".bytecdn.cn", ".doubao.com", ".volces.com", ".ibyteimg.com")


class DoubaoError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class DoubaoRequestError(DoubaoError):
    pass


class DoubaoAuthError(DoubaoError):
    """登录态失效（cookie 过期或被踢下线）。"""


class DoubaoDeviceUnavailableError(DoubaoError):
    def __init__(self, sync_state, supports_copy, message):
        super().__init__(message)
        self.sync_state = sync_state
        self.supports_copy = supports_copy


class DoubaoImageTooLargeError(DoubaoError):
    def __init__(self, limit=0):
        msg = "图片过大，未发送" + (f"（直传上限 {limit // 1024} KB）" if limit else "（超过大小上限）")
        super().__init__(msg)
        self.limit = limit


def make_device_id() -> str:
    """生成与 BrimDeck 同格式的 18 位数字设备 ID。"""
    num = 1_000_000_000_000_000 + uuid.uuid4().int % 900_000_000_000_000_000
    return str(num)


def clean_cookies(cookies: dict) -> dict:
    keep = {}
    for k in ("sessionid", "sessionid_ss", "passport_csrf_token", "passport_csrf_token_default"):
        v = cookies.get(k)
        if isinstance(v, str) and 0 < len(v) < 8192 and not any(c in v for c in ("\r", "\n", ";")):
            keep[k] = v
    return keep


class DoubaoClient:
    # 类常量便于自测 monkeypatch 指向本地模拟服务器；故意不读环境变量，避免 Cookie 被环境变量劫持外发。
    BASE_URL = f"https://{HOST}"

    def __init__(self, identity: dict, timeout: float = 15.0):
        self.identity = identity
        self.device_name = identity.get("device_name") or "Daozai Island"
        self.device_id = str(identity.get("device_id") or "")
        self.cookies = clean_cookies(identity.get("cookies") or {})
        self.timeout = timeout
        self.cookie_header = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        self.base_query = (
            "device_name=" + urllib.parse.quote(self.device_name, safe="")
            + "&device_id=" + urllib.parse.quote(self.device_id, safe="")
            + "&" + STATIC_QUERY_SUFFIX
        )

    def _url(self, path: str, extra: dict | None) -> str:
        if extra and ("device_id" in extra or "device_name" in extra):
            q = f"device_name={urllib.parse.quote(extra.get('device_name', self.device_name), safe='')}"
            q += f"&device_id={urllib.parse.quote(extra.get('device_id', self.device_id), safe='')}"
            q += "&" + STATIC_QUERY_SUFFIX
            for k, v in extra.items():
                if k not in ("device_name", "device_id"):
                    q += f"&{urllib.parse.quote(k, safe='')}={urllib.parse.quote(str(v), safe='')}"
            return f"{self.BASE_URL}{path}?{q}"
        q = self.base_query
        if extra:
            for k, v in extra.items():
                q += f"&{urllib.parse.quote(k, safe='')}={urllib.parse.quote(str(v), safe='')}"
        return f"{self.BASE_URL}{path}?{q}"

    def _request(self, path: str, extra: dict | None = None, body: bytes | None = None,
                 content_type: str = "application/octet-stream", stamped: bool = True,
                 timeout: float | None = None):
        url = self._url(path, extra)
        headers = {
            "Cookie": self.cookie_header,
            "X-Device-Type": "3",
            "User-Agent": "DoubaoIME/1.0.0 (Windows)",
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        if body is not None:
            if content_type:
                headers["Content-Type"] = content_type
            if stamped:
                now = str(int(time.time() * 1000))
                headers["copy-clipboard-updated-time"] = now
                headers["client-copy-req-time"] = now
        req = urllib.request.Request(url, data=body, headers=headers,
                                     method="POST" if body is not None else "GET")
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(req, timeout=timeout or self.timeout) as resp:
                raw = _read_limited(resp, 24 * 1024 * 1024)
        except urllib.error.HTTPError as e:
            raw = _read_limited(e, 256 * 1024) if hasattr(e, "read") else b""
            # 401/403 大概率是登录态失效
            if e.code in (401, 403):
                raise DoubaoAuthError(f"豆包登录态失效（HTTP {e.code}），请重新登录", code=e.code) from e
            try:
                doc = json.loads(raw.decode("utf-8"))
                code = doc.get("code")
                if isinstance(code, int):
                    raise DoubaoRequestError(f"豆包服务返回错误码 {code}", code=code) from e
            except DoubaoRequestError:
                raise
            except Exception:
                pass
            raise DoubaoError(f"豆包网络请求失败（HTTP {e.code}）", code=e.code) from e
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, http.client.HTTPException) as e:
            raise DoubaoError(f"豆包网络连接异常：{type(e).__name__}") from e

        try:
            doc = json.loads(raw.decode("utf-8"))
        except Exception as e:
            raise DoubaoError("豆包返回内容不是有效 JSON") from e
        if not isinstance(doc, dict) or not isinstance(doc.get("code"), (int, float)):
            raise DoubaoError("豆包响应缺少错误码字段")
        code = int(doc["code"])
        if code != 0:
            # 常见未登录/会话失效码
            if code in (1000, 1100, 1101, 1102, 2001, 2100) or "登录" in str(doc.get("message", "")) or "login" in str(doc.get("message", "")).lower():
                raise DoubaoAuthError(f"豆包登录态已失效（code {code}），请重新登录", code=code)
            raise DoubaoRequestError(f"豆包服务返回错误码 {code}", code=code)
        return doc.get("data")

    # ---------------- 设备与互传开关 ----------------

    def read_devices(self) -> list:
        data = self._request("/api/v2/clipboard/config", timeout=self.timeout)
        if not isinstance(data, list):
            raise DoubaoError("豆包设备列表格式无效")
        devices = []
        for item in data:
            if isinstance(item, dict) and "device_id" in item:
                devices.append({
                    "device_id": str(item.get("device_id", "")),
                    "raw_device_id": item.get("device_id"),
                    "device_name": str(item.get("device_name") or "未命名设备"),
                    "device_type": item.get("device_type"),
                    "is_current_device": item.get("is_current_device") is True,
                    "sync_enabled": item.get("sync_enabled") if isinstance(item.get("sync_enabled"), int) else 0,
                    "is_support_copy": item.get("is_support_copy") is True,
                })
        return devices

    def read_current_device_state(self) -> dict:
        devices = self.read_devices()
        own = [d for d in devices if d["is_current_device"]]
        if len(own) != 1:
            raise DoubaoError("设备列表里找不到唯一的本机设备")
        d = own[0]
        return {
            "sync_state": d["sync_enabled"],
            "supports_copy": d["is_support_copy"],
            "can_sync": d["sync_enabled"] == 1 and d["is_support_copy"],
            "server_device_type": d["device_type"],
        }

    def switch_sync(self, on: bool) -> dict:
        devices = self.read_devices()
        own = [d for d in devices if d["is_current_device"]]
        if len(own) != 1 or own[0]["device_type"] is None:
            raise DoubaoError("设备列表里缺少本机信息")
        self.switch_target(own[0], on)
        return self.read_current_device_state()

    def switch_target(self, target: dict, on: bool):
        """按 /api/v2/clipboard/config 返回的设备信息切换其互传开关（target_device_id 指定目标设备）。"""
        if not target.get("device_id") or target.get("device_type") is None:
            raise DoubaoError("缺少目标设备的 ID 或类型")
        body = json.dumps({
            "switches": [{
                "target_device_id": target.get("raw_device_id", int(target["device_id"]) if str(target["device_id"]).isdigit() else target["device_id"]),
                "sync_enabled": 1 if on else 2,
                "device_type": target["device_type"],
                "device_name": target.get("device_name") or self.device_name,
            }],
            "client_modify_timestamp": int(time.time() * 1000),
        }, separators=(",", ":")).encode("utf-8")
        self._request("/api/v2/clipboard/switch", body=body, content_type="application/json", stamped=False)

    def report_sign_in(self, signed_in: bool, device_id: str | None = None, device_name: str | None = None):
        extra = {"status": "1" if signed_in else "2"}
        if device_id:
            extra["device_id"] = device_id
            extra["device_name"] = device_name or self.device_name
        # BrimDeck 走带签名参数的 POST；空请求体
        self._request("/api/v2/auth/sync", extra=extra, body=b"", content_type="", stamped=False, timeout=10)

    def remove_other_device(self, device_id: str, device_name: str) -> bool:
        try:
            self.report_sign_in(False, device_id=device_id, device_name=device_name)
        except DoubaoError:
            return False
        try:
            devices = self.read_devices()
            return all(d["device_id"] != device_id for d in devices)
        except DoubaoError:
            return False

    # ---------------- 发送 ----------------

    def send_text(self, text: str) -> int:
        encoded = text.encode("utf-8")
        if not (1 <= len(encoded) <= MAX_TEXT_BYTES):
            raise DoubaoError(f"文字长度需为 1–{MAX_TEXT_BYTES} 字节")
        runes = len(text)
        compressed = zstd_compress(encoded, level=3)
        data = self._request(
            "/api/v2/stream/clipboard/text/copy",
            extra={"text_length": str(runes)},
            body=compressed,
            content_type="application/octet-stream",
            stamped=False,
        )
        return _receipt_seq(data)

    def send_rich(self, text: str, html: str) -> int:
        if not (1 <= len(html) <= MAX_HTML_CHARS):
            raise DoubaoError("富文本格式内容为空或过大")
        payload = json.dumps({
            "payload_type": 2,
            "content": {
                "plain_content": text,
                "formatted_content": html,
                "images": [],
            },
        }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        data = self._request("/api/v2/stream/clipboard/rich/copy", body=payload,
                             content_type="application/json", stamped=True)
        return _receipt_seq(data)

    def send_image(self, image: bytes, width: int, height: int) -> int:
        if image.startswith(b"\x89PNG"):
            mime = "image/png"
        elif image[:3] == b"\xff\xd8\xff":
            mime = "image/jpeg"
        else:
            raise DoubaoError("只支持 PNG 或 JPEG 图片")
        if len(image) > MAX_IMAGE_BYTES:
            raise DoubaoImageTooLargeError()
        data = self._request("/api/v2/clipboard/image/token", body=b"{}",
                             content_type="application/json", stamped=False)
        threshold = 0
        if isinstance(data, dict):
            threshold = _to_int(data.get("upload_threshold"))
        if threshold > 0 and len(image) > threshold:
            raise DoubaoImageTooLargeError(threshold)
        payload = json.dumps({
            "payload_type": 3,
            "content": {
                "plain_content": "",
                "formatted_content": "",
                "images": [{
                    "place_holder": "",
                    "uri": "",
                    "payload": base64.b64encode(image).decode("ascii"),
                    "mime_type": mime,
                    "width": width,
                    "height": height,
                    "file_size": len(image),
                }],
            },
        }, separators=(",", ":")).encode("utf-8")
        data = self._request("/api/v2/stream/clipboard/rich/copy", body=payload,
                             content_type="application/json", stamped=True)
        return _receipt_seq(data)

    # ---------------- 接收 ----------------

    def latest(self):
        """拉取最新一条剪贴板内容；无内容或非本账号其他设备发来的返回 None。"""
        data = self._request("/api/v2/clipboard/pull",
                             extra={"start_version_seq": "0"}, body=None, timeout=self.timeout)
        if not isinstance(data, dict):
            return None
        if data.get("has_content") is not True:
            return None
        sender = str(data.get("from_device_id") or "")
        if sender and sender == str(self.device_id):
            return None
        if "version_seq" not in data:
            return None
        return data

    def decode_item(self, data: dict):
        """把 /pull 的一条结果解析成 {id, kind, text?, html?, image?, width?, height?, sender_id?, sender_name?} 或 None。"""
        seq = str(data.get("version_seq", ""))
        sender_id = str(data.get("from_device_id") or data.get("source_device_id") or data.get("device_id") or "").strip()
        sender_name = str(data.get("from_device_name") or data.get("source_device_name") or data.get("device_name") or "").strip()
        img = self.read_image_ref(data)
        if img is not None:
            inline, url = img
            raw = inline if inline is not None else self._download(url)
            if not raw or len(raw) > MAX_IMAGE_BYTES:
                return None
            from clipboard_win import image_dimensions
            w, h = image_dimensions(raw)
            return {
                "id": seq, "kind": "image", "image": raw, "width": w, "height": h,
                "sender_id": sender_id, "sender_name": sender_name,
            }
        txt = self.read_text(data)
        if txt is not None:
            return {
                "id": seq, "kind": "text", "text": txt, "html": self.read_html(data),
                "sender_id": sender_id, "sender_name": sender_name,
            }
        return None

    def peek_id(self):
        data = self.latest()
        return str(data["version_seq"]) if data else None

    def read_image_ref(self, data: dict):
        pics = data.get("image_payload")
        if not isinstance(pics, list) or not pics or not isinstance(pics[0], dict):
            return None
        first = pics[0]
        inline = first.get("original_image_payload") or first.get("payload") or ""
        if isinstance(inline, str) and inline:
            if inline.lower().startswith("data:"):
                comma = inline.find(",")
                inline = inline[comma + 1:] if comma >= 0 else ""
            if len(inline) > MAX_IMAGE_BYTES // 3 * 4 + 4:
                raise DoubaoError("内嵌图片过大")
            try:
                raw = base64.b64decode(inline, validate=True)
            except Exception as e:
                raise DoubaoError("内嵌图片 Base64 无效") from e
            return (raw, None)
        url = first.get("original_url") or first.get("uri") or ""
        if isinstance(url, str) and _safe_download_url(url):
            return (None, url)
        return None

    def _download(self, url: str) -> bytes:
        parsed = urllib.parse.urlsplit(url)
        headers = {"Accept-Encoding": "identity", "User-Agent": "DoubaoIME/1.0.0 (Windows)"}
        host = (parsed.hostname or "").lower()
        if parsed.port in (None, 443) and (host in COOKIE_HOSTS or host.endswith(ALLOWED_IMAGE_CDN_SUFFIX)):
            headers["Cookie"] = self.cookie_header
        req = urllib.request.Request(url, headers=headers, method="GET")
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                if resp.status != 200:
                    raise DoubaoError(f"图片下载失败 HTTP {resp.status}")
                return _read_limited(resp, MAX_IMAGE_BYTES)
        except DoubaoError:
            raise
        except Exception as e:
            raise DoubaoError(f"图片下载异常：{type(e).__name__}") from e

    @staticmethod
    def read_html(data: dict) -> str:
        rich = data.get("rich_text_payload")
        if isinstance(rich, dict):
            html = rich.get("formatted_content")
            if isinstance(html, str) and 0 < len(html) <= 2 * MAX_HTML_CHARS:
                return html
        return ""

    @staticmethod
    def read_text(data: dict):
        rich = data.get("rich_text_payload")
        if isinstance(rich, dict):
            plain = rich.get("plain_content")
            if isinstance(plain, str):
                if not plain or len(plain.encode("utf-8")) > MAX_REMOTE_TEXT_BYTES:
                    return None
                return plain
        payload = data.get("plain_text_payload")
        if not isinstance(payload, dict) or payload.get("is_tos_load") is True:
            return None
        b64 = payload.get("plain_text")
        if not isinstance(b64, str):
            return None
        if len(b64) > 2 * MAX_TEXT_BYTES:
            raise DoubaoError("远端纯文本字段过大")
        try:
            raw = base64.b64decode(b64)
            decoded = zstd_decompress(raw, max_bytes=MAX_TEXT_BYTES)
        except ValueError:
            raise
        except Exception as e:
            raise DoubaoError(f"纯文本解压失败：{type(e).__name__}") from e
        if not decoded:
            return None
        try:
            return decoded.decode("utf-8")
        except UnicodeDecodeError as e:
            raise DoubaoError("纯文本不是有效 UTF-8") from e


def _safe_download_url(url: str) -> bool:
    try:
        p = urllib.parse.urlsplit(url)
        if p.scheme != "https" or p.username or p.password or not p.hostname:
            return False
        host = p.hostname.lower()
        return p.port in (None, 443) and (host in COOKIE_HOSTS or host.endswith(ALLOWED_IMAGE_CDN_SUFFIX))
    except Exception:
        return False


def _read_limited(resp, limit: int) -> bytes:
    out = bytearray()
    while True:
        chunk = resp.read(min(65536, limit + 1 - len(out)))
        if not chunk:
            break
        out.extend(chunk)
        if len(out) > limit:
            raise DoubaoError("服务器响应过大")
    return bytes(out)


def _receipt_seq(data) -> int:
    if not isinstance(data, dict) or "version_seq" not in data:
        raise DoubaoError("缺少发送回执 version_seq")
    seq = _to_int(data.get("version_seq"))
    if seq <= 0:
        raise DoubaoError("发送回执无效")
    return seq


def _to_int(v) -> int:
    if isinstance(v, bool):
        return 0
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        try:
            return int(v)
        except ValueError:
            return 0
    return 0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
