"""Windows DPAPI 加密存储（仅当前 Windows 用户可解密），与 BrimDeck ProtectedData 行为一致。"""

import base64
import ctypes
import ctypes.wintypes as wt


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

crypt32.CryptProtectData.argtypes = [
    ctypes.POINTER(_DATA_BLOB), wt.LPCWSTR, ctypes.POINTER(_DATA_BLOB),
    wt.LPVOID, wt.LPVOID, wt.DWORD, ctypes.POINTER(_DATA_BLOB),
]
crypt32.CryptProtectData.restype = wt.BOOL
crypt32.CryptUnprotectData.argtypes = [
    ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(wt.LPWSTR), ctypes.POINTER(_DATA_BLOB),
    wt.LPVOID, wt.LPVOID, wt.DWORD, ctypes.POINTER(_DATA_BLOB),
]
crypt32.CryptUnprotectData.restype = wt.BOOL

CRYPTPROTECT_UI_FORBIDDEN = 0x1


def _blob_from_bytes(data: bytes):
    buf = (ctypes.c_ubyte * len(data))(*data)
    return _DATA_BLOB(len(data), buf), buf


def protect_bytes(data: bytes) -> bytes:
    in_blob, _keep = _blob_from_bytes(data)
    out_blob = _DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob)):
        raise OSError(ctypes.get_last_error(), "CryptProtectData 失败")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def unprotect_bytes(data: bytes) -> bytes:
    in_blob, _keep = _blob_from_bytes(data)
    out_blob = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob)):
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData 失败")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def save_encrypted_json(path: str, obj) -> None:
    import json
    import os
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    enc = protect_bytes(raw)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(enc)
    os.replace(tmp, path)


def load_encrypted_json(path: str, default=None):
    import json
    import os
    if not os.path.exists(path):
        return default
    with open(path, "rb") as f:
        enc = f.read()
    return json.loads(unprotect_bytes(enc).decode("utf-8"))
