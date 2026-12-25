#!/usr/bin/env python3
"""Windows 剪贴板监听与读写（参考 BrimDeck Native/ClipboardWatch.cs 的行为）。

- 消息窗口 + AddClipboardFormatListener 接收 WM_CLIPBOARDUPDATE，不轮询剪贴板内容。
- 跳过文件拖放（CF_HDROP）与密码管理器的隐私标记。
- 支持纯文本、CF_HTML 片段、PNG / DIB 图片（PNG 编解码在无 Pillow 时用标准库 zlib 完成）。
"""

import collections
import ctypes
import ctypes.wintypes as wt
import io
import os
import struct
import subprocess
import time
import zlib

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wt.HGLOBAL
kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
kernel32.GlobalLock.restype = wt.LPVOID
kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
kernel32.GlobalUnlock.restype = wt.BOOL
kernel32.GlobalSize.argtypes = [wt.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t
kernel32.GlobalFree.argtypes = [wt.HGLOBAL]
kernel32.GlobalFree.restype = wt.HGLOBAL

user32.RegisterClipboardFormatW.argtypes = [wt.LPCWSTR]
user32.RegisterClipboardFormatW.restype = wt.UINT
user32.IsClipboardFormatAvailable.argtypes = [wt.UINT]
user32.IsClipboardFormatAvailable.restype = wt.BOOL
user32.OpenClipboard.argtypes = [wt.HWND]
user32.OpenClipboard.restype = wt.BOOL
user32.CloseClipboard.restype = wt.BOOL
user32.EmptyClipboard.restype = wt.BOOL
user32.GetClipboardData.argtypes = [wt.UINT]
user32.GetClipboardData.restype = wt.HANDLE
user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
user32.SetClipboardData.restype = wt.HANDLE
user32.GetClipboardSequenceNumber.restype = wt.DWORD
user32.GetClipboardOwner.restype = wt.HWND
user32.AddClipboardFormatListener.argtypes = [wt.HWND]
user32.AddClipboardFormatListener.restype = wt.BOOL
user32.RemoveClipboardFormatListener.argtypes = [wt.HWND]
user32.RemoveClipboardFormatListener.restype = wt.BOOL
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                  ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                  wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
user32.CreateWindowExW.restype = wt.HWND
user32.DestroyWindow.argtypes = [wt.HWND]
user32.DestroyWindow.restype = wt.BOOL
user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
user32.PeekMessageW.restype = wt.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
user32.MsgWaitForMultipleObjects.argtypes = [wt.DWORD, wt.LPVOID, wt.BOOL, wt.DWORD, wt.DWORD]
user32.MsgWaitForMultipleObjects.restype = wt.DWORD

gdi32.GetObjectW.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID]
gdi32.GetObjectW.restype = ctypes.c_int

WNDPROCTYPE = ctypes.WINFUNCTYPE(ctypes.c_longlong, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_longlong


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wt.UINT), ("lpfnWndProc", WNDPROCTYPE), ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HANDLE),
        ("hCursor", wt.HANDLE), ("hbrBackground", wt.HANDLE), ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
    ]


user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wt.ATOM
user32.LoadIconW.argtypes = [wt.HINSTANCE, wt.LPCWSTR]
user32.LoadIconW.restype = wt.HICON
user32.DestroyIcon.argtypes = [wt.HICON]
user32.DestroyIcon.restype = wt.BOOL
user32.GetDC.argtypes = [wt.HWND]
user32.GetDC.restype = wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.DrawIconEx.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, wt.HICON, ctypes.c_int, ctypes.c_int, wt.UINT, wt.HBRUSH, wt.UINT]
user32.DrawIconEx.restype = wt.BOOL
gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.DeleteDC.argtypes = [wt.HDC]
gdi32.DeleteDC.restype = wt.BOOL
gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
gdi32.DeleteObject.restype = wt.BOOL
shell32.ExtractIconW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT]
shell32.ExtractIconW.restype = wt.HICON


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("hWnd", wt.HWND),
        ("uID", wt.UINT),
        ("uFlags", wt.UINT),
        ("uCallbackMessage", wt.UINT),
        ("hIcon", wt.HICON),
        ("szTip", wt.WCHAR * 128),
        ("dwState", wt.DWORD),
        ("dwStateMask", wt.DWORD),
        ("szInfo", wt.WCHAR * 256),
        ("uTimeoutOrVersion", wt.UINT),
        ("szInfoTitle", wt.WCHAR * 64),
        ("dwInfoFlags", wt.DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", wt.HICON),
    ]


shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wt.BOOL
shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wt.LPCWSTR]
shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long

TOAST_AUMID = "Daozai.DoubaoClipSync"
TOAST_DISPLAY_NAME = "豆包剪切板同步"
NIIF_NONE = 0x00000000


def _export_icon_png(hicon, out_path: str) -> bool:
    """把 Win32 HICON 绘制到 64x64 32bpp DIB 并保存为 PNG，供 Windows 通知中心显示图标。"""
    if not hicon:
        return False
    size = 64
    bmi = struct.pack("<IiiHHIIiiII", 40, size, -size, 1, 32, 0, size * size * 4, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    hdc = user32.GetDC(None)
    mem_dc = gdi32.CreateCompatibleDC(hdc)
    hbmp = gdi32.CreateDIBSection(mem_dc, bmi, 0, ctypes.byref(bits), None, 0)
    if not hbmp or not bits.value:
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        if hdc:
            user32.ReleaseDC(None, hdc)
        return False
    old = gdi32.SelectObject(mem_dc, hbmp)
    try:
        ctypes.memset(bits, 0, size * size * 4)
        user32.DrawIconEx(mem_dc, 0, 0, hicon, size, size, 0, None, 0x0003)  # DI_NORMAL
        bgra = ctypes.string_at(bits, size * size * 4)
        rgba = bytearray(len(bgra))
        has_alpha = any(bgra[i + 3] != 0 for i in range(0, len(bgra), 4))
        for i in range(0, len(bgra), 4):
            b, g, r, a = bgra[i], bgra[i + 1], bgra[i + 2], bgra[i + 3]
            if not has_alpha and (r or g or b):
                a = 255
            rgba[i:i + 4] = bytes((r, g, b, a))
        png = encode_rgba_png(bytes(rgba), size, size)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "wb") as f:
            f.write(png)
        return True
    except Exception:
        return False
    finally:
        gdi32.SelectObject(mem_dc, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(mem_dc)
        if hdc:
            user32.ReleaseDC(None, hdc)


def register_toast_identity(data_dir: str = "") -> None:
    """为当前进程注册自定义 AppUserModelID，避免 Windows 系统通知标题显示成 Python。"""
    try:
        shell32.SetCurrentProcessExplicitAppUserModelID(TOAST_AUMID)
    except Exception:
        pass
    try:
        import winreg
        icon_uri = ""
        if data_dir:
            icon_png = os.path.join(data_dir, "toast_icon.png")
            if not os.path.isfile(icon_png):
                for cand in (r"D:\Daozai\daozai.exe", os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Daozai\daozai.exe")):
                    if cand and os.path.isfile(cand):
                        h = shell32.ExtractIconW(None, cand, 0)
                        if h and h > 1:
                            try:
                                if _export_icon_png(h, icon_png):
                                    icon_uri = icon_png
                            finally:
                                user32.DestroyIcon(h)
                            break
            if os.path.isfile(icon_png):
                icon_uri = icon_png
        key_path = rf"Software\Classes\AppUserModelId\{TOAST_AUMID}"
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, TOAST_DISPLAY_NAME)
            winreg.SetValueEx(key, "IconBackgroundColor", 0, winreg.REG_SZ, "0")
            if icon_uri:
                winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, icon_uri)
    except Exception:
        pass

CF_BITMAP = 2
CF_DIB = 8
CF_HDROP = 15
CF_DIBV5 = 17
CF_UNICODETEXT = 13
WM_CLIPBOARDUPDATE = 0x031D
GMEM_MOVEABLE = 0x0042
HWND_MESSAGE = wt.HWND(-3)
WS_POPUP = 0x80000000
WS_EX_TOOLWINDOW = 0x00000080
NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010
NIIF_INFO = 0x00000001
NIIF_NOSOUND = 0x00000010

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_TEXT_BYTES = 256 * 1024
MAX_REMOTE_TEXT_BYTES = 1024 * 1024
MAX_PNG_BYTES = 32 * 1024 * 1024
MAX_SIDE = 8192
MAX_PIXELS = 16_777_216


class ClipboardError(Exception):
    pass


def _open_clipboard(retries=6):
    for attempt in range(retries):
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.02 * (attempt + 1))
    raise ClipboardError("剪贴板正被其他程序占用")


def _read_global(fmt):
    handle = user32.GetClipboardData(fmt)
    if not handle:
        return None
    size = kernel32.GlobalSize(handle)
    if size == 0 or size > MAX_PNG_BYTES:
        return None
    ptr = kernel32.GlobalLock(handle)
    if not ptr:
        return None
    try:
        return ctypes.string_at(ptr, size)
    finally:
        kernel32.GlobalUnlock(handle)


def _set_global(fmt, data):
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, max(len(data), 1))
    if not handle:
        raise ClipboardError("无法分配剪贴板内存")
    ptr = kernel32.GlobalLock(handle)
    if not ptr:
        kernel32.GlobalFree(handle)
        raise ClipboardError("无法锁定剪贴板内存")
    ctypes.memmove(ptr, data, len(data))
    kernel32.GlobalUnlock(handle)
    if not user32.SetClipboardData(fmt, handle):
        kernel32.GlobalFree(handle)
        raise ClipboardError("写入剪贴板失败")
    # SetClipboardData 成功后内存归系统所有，不能再 GlobalFree。


def private_content():
    """ExcludeClipboardContentFromMonitorProcessing 或 CanIncludeInClipboardHistory=0。"""
    exclude_fmt = user32.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")
    if exclude_fmt and user32.IsClipboardFormatAvailable(exclude_fmt):
        return True
    hist_fmt = user32.RegisterClipboardFormatW("CanIncludeInClipboardHistory")
    if hist_fmt and user32.IsClipboardFormatAvailable(hist_fmt):
        raw = _read_global(hist_fmt)
        if raw is None or len(raw) < 4:
            return True
        if struct.unpack("<I", raw[:4])[0] == 0:
            return True
    return False


def clipboard_owner_process():
    """返回 (进程名小写不含.exe, exe完整路径)。取不到返回 ('', '')。"""
    hwnd = user32.GetClipboardOwner()
    if not hwnd:
        return ("", "")
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value == 0:
        return ("", "")
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenProcess.restype = wt.HANDLE
    proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not proc:
        return ("", "")
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(len(buf))
        kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
        kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
        if not kernel32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
            return ("", "")
        path = buf.value
        name = path.rsplit("\\", 1)[-1].rsplit(".", 1)[0].lower()
        return (name, path)
    finally:
        kernel32.CloseHandle(proc)


def fragment_html(html):
    """从 CF_HTML 提取正文片段（与 BrimDeck ClipboardHtml.Fragment 一致）。"""
    if not html:
        return ""
    low = html.lower()
    start_tag, end_tag = "<!--startfragment-->", "<!--endfragment-->"
    i = low.find(start_tag)
    j = low.rfind(end_tag)
    if i >= 0 and j > i:
        return html[i + len(start_tag):j]

    def offset(name):
        at = low.find(name, 0, 512)
        if at < 0:
            return -1
        digits = at + len(name)
        end = digits
        while end < len(html) and html[end].isdigit():
            end += 1
        return int(html[digits:end]) if end > digits else -1

    s, e = offset("startfragment:"), offset("endfragment:")
    raw = html.encode("utf-8")
    if 0 < s < e <= len(raw):
        return raw[s:e].decode("utf-8", errors="replace")
    return ""


def wrap_html(fragment):
    """片段包装成 CF_HTML（与 BrimDeck ClipboardHtml.Wrap 一致）。"""
    header = "Version:0.9\r\nStartHTML:{0:010d}\r\nEndHTML:{1:010d}\r\nStartFragment:{2:010d}\r\nEndFragment:{3:010d}\r\n"
    before = "<html><body><!--StartFragment-->"
    after = "<!--EndFragment--></body></html>"
    start_html = len(header.format(0, 0, 0, 0).encode("ascii"))
    start_fragment = start_html + len(before.encode("ascii"))
    end_fragment = start_fragment + len(fragment.encode("utf-8"))
    full = header.format(start_html, end_fragment + len(after.encode("ascii")), start_fragment, end_fragment) + before + fragment + after
    return full.encode("utf-8")


# ---------------- PNG / DIB 纯标准库处理 ----------------

def png_header_size(png):
    if not png or len(png) < 33 or not png.startswith(PNG_SIGNATURE):
        return None
    if struct.unpack(">I", png[8:12])[0] != 13 or png[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", png[16:24])
    if not (1 <= w <= MAX_SIDE and 1 <= h <= MAX_SIDE and w * h <= MAX_PIXELS):
        return None
    return (w, h)


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _unfilter(raw, height, stride, bpp):
    out = bytearray(height * stride)
    prev = bytearray(stride)
    pos = 0
    for y in range(height):
        ftype = raw[pos]
        pos += 1
        row = bytearray(raw[pos:pos + stride])
        pos += stride
        if ftype == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev[i]
                ul = prev[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth(left, up, ul)) & 0xFF
        elif ftype != 0:
            raise ClipboardError(f"不支持的 PNG 行滤镜 {ftype}")
        out[y * stride:(y + 1) * stride] = row
        prev = row
    return out


def decode_png_to_dib(png):
    """把常见的非隔行 8-bit PNG (RGB/RGBA/灰度) 解码成 Windows CF_DIB 字节，用于无 Pillow 时写剪贴板。"""
    pos = 8
    idat = bytearray()
    w = h = color_type = None
    palette = None
    while pos + 8 <= len(png):
        length = struct.unpack(">I", png[pos:pos + 4])[0]
        ctype = png[pos + 4:pos + 8]
        data = png[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            w, h, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", data)
            if bit_depth != 8 or interlace != 0 or color_type not in (0, 2, 3, 4, 6):
                return None
        elif ctype == b"PLTE":
            palette = [tuple(data[i:i + 3]) for i in range(0, len(data), 3)]
        elif ctype == b"IDAT":
            idat.extend(data)
        elif ctype == b"IEND":
            break
    if w is None or w * h > MAX_PIXELS:
        return None
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    stride = w * channels
    pixels = _unfilter(zlib.decompress(bytes(idat)), h, stride, channels)
    bgra = bytearray(w * h * 4)
    for i in range(w * h):
        if color_type == 2:
            r, g, b, a = pixels[i * 3], pixels[i * 3 + 1], pixels[i * 3 + 2], 255
        elif color_type == 6:
            r, g, b, a = pixels[i * 4], pixels[i * 4 + 1], pixels[i * 4 + 2], pixels[i * 4 + 3]
        elif color_type == 0:
            r = g = b = pixels[i]
            a = 255
        elif color_type == 4:
            r = g = b = pixels[i * 2]
            a = pixels[i * 2 + 1]
        else:
            idx = pixels[i]
            r, g, b = palette[idx] if palette and idx < len(palette) else (0, 0, 0)
            a = 255
        bgra[i * 4:i * 4 + 4] = bytes((b, g, r, a))
    return _pack_bgra_dib(bgra, w, h)


def _pack_bgra_dib(bgra, w, h):
    # BITMAPINFOHEADER (40 bytes), 32-bit BI_BITFIELDS (masks R,G,B) so alpha survives
    header = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 3, w * h * 4, 2835, 2835, 0, 0)
    masks = struct.pack("<III", 0x00FF0000, 0x0000FF00, 0x000000FF)
    return header + masks + bytes(bgra)


def dib_to_png(dib):
    """把 CF_DIB / CF_DIBV5 字节转成 PNG；优先 Pillow，缺失时用内置解码器处理 24/32bpp 无压缩位图。"""
    if len(dib) < 40:
        return None
    bi_size, w, h_raw, planes, bpp, compression = struct.unpack("<IiiHHI", dib[:20])
    top_down = h_raw < 0
    h = abs(h_raw)
    if not (1 <= w <= MAX_SIDE and 1 <= h <= MAX_SIDE and w * h <= MAX_PIXELS):
        return None
    try:
        from PIL import Image  # 可选加速/兼容路径
        buf = io.BytesIO()
        bmp_header = struct.pack("<2sIHHI", b"BM", 14 + len(dib), 0, 0, 14 + bi_size + (64 if bi_size == 12 else 0))
        # 直接用 Pillow 的 Dib 插件解析（从文件头偏移读取）
        stream = io.BytesIO(bmp_header + dib)
        stream.seek(0)
        img = Image.open(stream, formats=["DIB"])
        img.load()
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()
    except Exception:
        pass

    if compression not in (0, 3):
        return None
    palette_entries = 0
    if bpp <= 8:
        used = struct.unpack("<I", dib[32:36])[0]
        palette_entries = used or (1 << bpp)
    pixel_offset = bi_size + (12 if compression == 3 and bi_size == 40 else 0) + palette_entries * 4
    # BITMAPINFOHEADER(40) + bitfields masks 在 compression==3 时紧跟在 40 字节头之后
    if compression == 3 and bi_size == 40:
        pixel_offset = 40 + 12 + palette_entries * 4
    row_stride = ((w * bpp + 31) // 32) * 4
    if pixel_offset + row_stride * h > len(dib):
        return None
    rgba = bytearray(w * h * 4)
    palette = []
    for i in range(palette_entries):
        b, g, r = dib[bi_size + i * 4: bi_size + i * 4 + 3]
        palette.append((r, g, b, 255))
    for y in range(h):
        src_y = y if top_down else (h - 1 - y)
        row = dib[pixel_offset + src_y * row_stride: pixel_offset + (src_y + 1) * row_stride]
        for x in range(w):
            if bpp == 32:
                b, g, r = row[x * 4], row[x * 4 + 1], row[x * 4 + 2]
                a = row[x * 4 + 3] if compression == 3 else 255
            elif bpp == 24:
                b, g, r = row[x * 3], row[x * 3 + 1], row[x * 3 + 2]
                a = 255
            else:
                return None
            i = (y * w + x) * 4
            rgba[i:i + 4] = bytes((r, g, b, a))
    return encode_rgba_png(bytes(rgba), w, h)


def encode_rgba_png(rgba, w, h):
    def chunk(ctype, data):
        body = ctype + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    raw = bytearray()
    stride = w * 4
    for y in range(h):
        raw.append(0)
        raw.extend(rgba[y * stride:(y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return PNG_SIGNATURE + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b"")


def png_to_dib(png):
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(png))
        has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
        img = img.convert("RGBA" if has_alpha else "RGB")
        w, h = img.size
        if has_alpha:
            bgra = bytearray(w * h * 4)
            r, g, b, a = img.split()
            # Pillow 转 BGRA：交错各通道
            for y in range(0):  # pragma: no cover
                pass
            raw = img.tobytes("raw", "BGRA")
            return _pack_bgra_dib(raw, w, h)
        rgb = img.tobytes("raw", "BGR")
        header = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 24, 0, ((w * 24 + 31) // 32) * 4 * h, 2835, 2835, 0, 0)
        stride = ((w * 3 + 3) // 4) * 4
        padded = bytearray(stride * h)
        for y in range(h):
            padded[y * stride:y * stride + w * 3] = rgb[y * w * 3:(y + 1) * w * 3]
        return header + bytes(padded)
    except ImportError:
        return decode_png_to_dib(png)


# ---------------- 读写接口 ----------------

class ClipboardWatcher:
    """在后台 STA 线程运行消息循环；通过回调通知剪贴板变化（已过滤隐私标记）。"""

    def __init__(self, on_change):
        self._on_change = on_change
        self._thread = None
        self._hwnd = None
        self._ready = __import__("threading").Event()
        self._stop = __import__("threading").Event()
        self._ignore_seqs = set()
        self._class_name = f"DaozaiDoubaoClipWatch_{id(self):x}"
        self._wndproc_ref = WNDPROCTYPE(self._wnd_proc)
        self._latest_seq = 0
        self._toast_queue = collections.deque(maxlen=8)
        self._tray_active = False
        self._tray_hide_at = 0.0
        self._tray_clear_requested = False
        self._toast_icon = None
        self._toast_icon_owned = False

    def clear_toast(self):
        """清空待发通知队列并立即移除当前托盘通知。"""
        self._toast_queue.clear()
        self._tray_clear_requested = True
        hwnd = self._hwnd
        if hwnd:
            user32.PostMessageW(hwnd, 0x0000, 0, 0)

    def show_toast(self, title: str, body: str, sound: bool = False):
        """投递一条 Windows 系统气泡通知（在窗口消息线程内通过 Shell_NotifyIconW 静默发送）。"""
        self._toast_queue.append((str(title or "豆包剪切板同步")[:60], str(body or "")[:200], bool(sound)))
        hwnd = self._hwnd
        if hwnd:
            user32.PostMessageW(hwnd, 0x0000, 0, 0)  # WM_NULL 唤醒消息循环

    def _load_toast_icon(self):
        if self._toast_icon:
            return self._toast_icon
        for cand in (r"D:\Daozai\daozai.exe", os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Daozai\daozai.exe")):
            if cand and os.path.isfile(cand):
                h = shell32.ExtractIconW(None, cand, 0)
                if h and h > 1:
                    self._toast_icon = h
                    self._toast_icon_owned = True
                    return h
        self._toast_icon = user32.LoadIconW(None, ctypes.cast(32516, wt.LPCWSTR))  # IDI_INFORMATION
        self._toast_icon_owned = False
        return self._toast_icon

    def _emit_toast_on_thread(self, hwnd, title: str, body: str, sound: bool):
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 18732
        nid.uFlags = NIF_ICON | NIF_TIP | NIF_INFO
        nid.hIcon = self._load_toast_icon()
        nid.szTip = "豆包剪切板同步"
        nid.szInfoTitle = title[:60]
        nid.szInfo = body[:200]
        nid.dwInfoFlags = NIIF_NONE | (0 if sound else NIIF_NOSOUND)
        if not self._tray_active:
            ok = shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
            if not ok:
                ok = shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
            self._tray_active = bool(ok)
        else:
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
        self._tray_hide_at = time.monotonic() + 8.0

    def _clear_tray_on_thread(self, hwnd):
        if self._tray_active and hwnd:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 18732
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        self._tray_active = False

    def start(self):
        self._thread = __import__("threading").Thread(target=self._loop, name="clipboard-watch", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5)

    def ignore_next_sequence(self, seq):
        self._latest_seq = max(self._latest_seq, seq)

    def mark_written(self):
        seq = user32.GetClipboardSequenceNumber()
        self._ignore_seqs.add(seq)
        if len(self._ignore_seqs) > 32:
            for old in sorted(self._ignore_seqs)[:16]:
                self._ignore_seqs.discard(old)

    def stop(self):
        self._stop.set()
        hwnd = self._hwnd
        if hwnd:
            user32.PostMessageW(hwnd, 0x0012, 0, 0)  # WM_QUIT
        if self._thread:
            self._thread.join(timeout=3)

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_CLIPBOARDUPDATE:
            try:
                self._handle_clipboard_update()
            except Exception:
                pass
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _loop(self):
        try:
            ctypes.windll.ole32.OleInitialize(None)
        except Exception:
            pass
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = kernel32.GetModuleHandleW(None)
        wc.lpszClassName = self._class_name
        user32.RegisterClassW(ctypes.byref(wc))
        hwnd = user32.CreateWindowExW(WS_EX_TOOLWINDOW, self._class_name, self._class_name,
                                      WS_POPUP, -10000, -10000, 0, 0,
                                      None, None, wc.hInstance, None)
        self._hwnd = hwnd
        if hwnd:
            user32.AddClipboardFormatListener(hwnd)
        self._latest_seq = user32.GetClipboardSequenceNumber()
        self._ready.set()
        msg = wt.MSG()
        try:
            while not self._stop.is_set():
                # 等待消息或最多 50ms 超时，处理消息队列，兼顾低 CPU 与及时退出
                user32.MsgWaitForMultipleObjects(0, None, False, 50, 0x04FF)
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    if msg.message == 0x0012:  # WM_QUIT
                        self._stop.set()
                        break
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                if hwnd:
                    if self._tray_clear_requested:
                        self._tray_clear_requested = False
                        self._clear_tray_on_thread(hwnd)
                    while self._toast_queue:
                        title, body, sound = self._toast_queue.popleft()
                        try:
                            self._emit_toast_on_thread(hwnd, title, body, sound)
                        except Exception:
                            pass
                    if self._tray_active and time.monotonic() >= self._tray_hide_at:
                        self._clear_tray_on_thread(hwnd)
        finally:
            if hwnd:
                self._clear_tray_on_thread(hwnd)
                user32.RemoveClipboardFormatListener(hwnd)
                user32.DestroyWindow(hwnd)
            if self._toast_icon and self._toast_icon_owned:
                user32.DestroyIcon(self._toast_icon)
                self._toast_icon = None
            self._hwnd = None

    def _handle_clipboard_update(self):
        seq = user32.GetClipboardSequenceNumber()
        if seq == self._latest_seq:
            return
        self._latest_seq = seq
        # 注意：不按 seq 忽略消息（WM_CLIPBOARDUPDATE 会合并，写入后立刻的新复制可能共用一个 seq）。
        # 我们写进剪贴板的内容由引擎通过内容哈希（_received_hashes）精确去重。
        copy = read_clipboard_current()
        if copy is not None:
            self._on_change(copy, seq)


def read_clipboard_current():
    """读取当前剪贴板；返回 dict {kind:'text'|'image', text, html, png, width, height} 或 None（文件/隐私/空）。"""
    if not _open_clipboard():
        return None
    try:
        if private_content():
            return None
        if user32.IsClipboardFormatAvailable(CF_HDROP):
            return None
        text = ""
        if user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            raw = _read_global(CF_UNICODETEXT)
            if raw:
                text = raw.decode("utf-16-le", errors="replace").split("\x00", 1)[0]
                if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
                    return None
        if text.strip():
            html = ""
            html_fmt = user32.RegisterClipboardFormatW("HTML Format")
            if html_fmt and user32.IsClipboardFormatAvailable(html_fmt):
                hraw = _read_global(html_fmt)
                if hraw:
                    frag = fragment_html(hraw.decode("utf-8", errors="replace"))
                    if 0 < len(frag.encode("utf-8")) <= 512 * 1024:
                        html = frag
            return {"kind": "text", "text": text, "html": html}

        # 图片：优先剪贴板原生 PNG 格式，其次 DIB
        png_fmt = user32.RegisterClipboardFormatW("PNG")
        if png_fmt and user32.IsClipboardFormatAvailable(png_fmt):
            png = _read_global(png_fmt)
            if png:
                png = png.rstrip(b"\x00")
                size = png_header_size(png)
                if size and len(png) <= MAX_PNG_BYTES:
                    return {"kind": "image", "png": png, "width": size[0], "height": size[1]}
        for dib_fmt in (CF_DIB, CF_DIBV5):
            if user32.IsClipboardFormatAvailable(dib_fmt):
                dib = _read_global(dib_fmt)
                if dib:
                    png = dib_to_png(dib)
                    size = png_header_size(png) if png else None
                    if size:
                        return {"kind": "image", "png": png, "width": size[0], "height": size[1]}
        return None
    finally:
        user32.CloseClipboard()


def write_clipboard_text(text, html=""):
    """把远端收到的文字（可选富文本 HTML 片段）写入系统剪贴板。"""
    encoded = text.encode("utf-16-le") + b"\x00\x00"
    html_fmt = user32.RegisterClipboardFormatW("HTML Format") if html else 0
    html_bytes = wrap_html(html) + b"\x00" if html and html_fmt else None
    if not _open_clipboard():
        raise ClipboardError("无法打开剪贴板")
    try:
        if not user32.EmptyClipboard():
            raise ClipboardError("无法清空剪贴板")
        _set_global(CF_UNICODETEXT, encoded)
        if html_bytes:
            try:
                _set_global(html_fmt, html_bytes)
            except ClipboardError:
                pass  # 富文本写失败不影响纯文本
    finally:
        user32.CloseClipboard()


def write_clipboard_image(image_bytes):
    """把收到的 PNG/JPEG 图片写入剪贴板（PNG 格式 + CF_DIB；JPEG 需 Pillow 转 PNG）。"""
    data = image_bytes
    is_png = data.startswith(PNG_SIGNATURE)
    if not is_png and data[:3] == b"\xff\xd8\xff":
        from PIL import Image
        out = io.BytesIO()
        Image.open(io.BytesIO(data)).save(out, format="PNG")
        data = out.getvalue()
        is_png = True
    if not is_png:
        raise ClipboardError("不支持的图片格式")
    dib = png_to_dib(data)
    png_fmt = user32.RegisterClipboardFormatW("PNG")
    if not _open_clipboard():
        raise ClipboardError("无法打开剪贴板")
    try:
        if not user32.EmptyClipboard():
            raise ClipboardError("无法清空剪贴板")
        _set_global(png_fmt, data)
        if dib:
            _set_global(CF_DIB, dib)
    finally:
        user32.CloseClipboard()


def download_to_clipboard_bytes_ok(data):
    return bool(data and (data.startswith(PNG_SIGNATURE) or data[:3] == b"\xff\xd8\xff"))


def image_dimensions(data):
    size = png_header_size(data)
    if size:
        return size
    if data[:3] == b"\xff\xd8\xff":
        try:
            from PIL import Image
            with Image.open(io.BytesIO(data)) as im:
                return im.size
        except Exception:
            pass
    return (0, 0)


__all__ = [
    "ClipboardWatcher", "read_clipboard_current", "write_clipboard_text", "write_clipboard_image",
    "fragment_html", "wrap_html", "download_to_clipboard_bytes_ok", "image_dimensions", "ClipboardError",
    "PNG_SIGNATURE", "MAX_TEXT_BYTES", "register_toast_identity",
]
