"""zstd 压缩/解压兼容层。

服务端 plain_text 是 zstd 压缩后做 Base64 的字节。
- 用 Python 3.14+ 自带 compression.zstd 的 ZstdFile 做流式读写（兼容未声明原始长度的帧，与 .NET Compressor.Wrap 一致）。
- Python 3.10–3.13 若安装了 zstandard 则自动使用；否则在系统里查找 libzstd.dll（含豆包输入法安装目录）通过 ctypes 解压。
"""

import ctypes
import ctypes.util
import glob
import io
import os


class ZstdUnavailableError(RuntimeError):
    pass


def compress(data: bytes, level: int = 3) -> bytes:
    try:
        from compression import zstd  # Python 3.14+
        buf = io.BytesIO()
        with zstd.ZstdFile(buf, mode="wb", level=level) as f:
            f.write(data)
        return buf.getvalue()
    except ImportError:
        pass
    try:
        import zstandard as zstd3
        return zstd3.ZstdCompressor(level=level).compress(data)
    except ImportError:
        pass
    lib = _load_libzstd()
    if lib is None:
        raise ZstdUnavailableError("缺少 zstd 压缩库，请使用 Python 3.14+ 或安装 zstandard")
    bound = lib.ZSTD_compressBound(len(data))
    out = ctypes.create_string_buffer(bound)
    written = lib.ZSTD_compress(out, bound, data, len(data), level)
    _check_zstd(lib, written)
    return out.raw[:written]


def decompress(data: bytes, max_bytes: int = 256 * 1024) -> bytes:
    try:
        from compression import zstd  # Python 3.14+
        out = io.BytesIO()
        with zstd.ZstdFile(io.BytesIO(data), mode="rb") as f:
            while True:
                chunk = f.read(16384)
                if not chunk:
                    break
                out.write(chunk)
                if out.tell() > max_bytes:
                    raise ValueError("解压后的文字超过大小限制")
        return out.getvalue()
    except ImportError:
        pass
    except Exception as exc:
        raise ValueError(f"zstd 解压失败：{exc}") from exc

    try:
        import zstandard as zstd3
        dctx = zstd3.ZstdDecompressor()
        with dctx.stream_reader(io.BytesIO(data)) as reader:
            out = reader.read(max_bytes + 1)
            if len(out) > max_bytes:
                raise ValueError("解压后的文字超过大小限制")
            return out
    except ImportError:
        pass

    lib = _load_libzstd()
    if lib is None:
        raise ZstdUnavailableError("缺少 zstd 解压库，请使用 Python 3.14+ 或安装 zstandard")
    # 带解压上下文逐块解压，兼容无内容大小帧
    dctx = lib.ZSTD_createDCtx()
    if not dctx:
        raise ValueError("无法创建 zstd 解压上下文")
    try:
        inbuf = ctypes.create_string_buffer(data, len(data))
        out = bytearray()
        # ZSTD_decompressStream
        class ZstdInBuffer(ctypes.Structure):
            _fields_ = [("src", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t)]

        class ZstdOutBuffer(ctypes.Structure):
            _fields_ = [("dst", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t)]

        inb = ZstdInBuffer(ctypes.cast(inbuf, ctypes.c_void_p), len(data), 0)
        chunk = ctypes.create_string_buffer(min(65536, max_bytes + 1))
        while inb.pos < inb.size:
            outb = ZstdOutBuffer(ctypes.cast(chunk, ctypes.c_void_p), min(len(chunk), max_bytes + 1 - len(out)), 0)
            ret = lib.ZSTD_decompressStream(dctx, ctypes.byref(outb), ctypes.byref(inb))
            _check_zstd(lib, ret)
            out.extend(chunk.raw[:outb.pos])
            if len(out) > max_bytes:
                raise ValueError("解压后的文字超过大小限制")
            if ret == 0 and inb.pos == inb.size:
                break
        return bytes(out)
    finally:
        lib.ZSTD_freeDCtx(dctx)


_LIBZSTD = None
_LIBZSTD_TRIED = False


def _find_libzstd_path():
    candidates = []
    sys_path = ctypes.util.find_library("zstd")
    if sys_path:
        candidates.append(sys_path)
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates += glob.glob(os.path.join(local_app, "DoubaoIME", "**", "*zstd*.dll"), recursive=True)
    candidates += glob.glob(r"C:\Program Files\DoubaoIME\**\*.dll", recursive=True)
    for c in candidates:
        if c and os.path.exists(c):
            try:
                if b"ZSTD_decompressStream" in open(c, "rb").read():
                    return c
            except OSError:
                continue
    return None


def _load_libzstd():
    global _LIBZSTD, _LIBZSTD_TRIED
    if _LIBZSTD_TRIED:
        return _LIBZSTD
    _LIBZSTD_TRIED = True
    path = _find_libzstd_path()
    if not path:
        return None
    lib = ctypes.CDLL(path)
    lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
    lib.ZSTD_isError.restype = ctypes.c_uint
    lib.ZSTD_getErrorName.argtypes = [ctypes.c_size_t]
    lib.ZSTD_getErrorName.restype = ctypes.c_char_p
    lib.ZSTD_compressBound.argtypes = [ctypes.c_size_t]
    lib.ZSTD_compressBound.restype = ctypes.c_size_t
    lib.ZSTD_compress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    lib.ZSTD_compress.restype = ctypes.c_size_t
    lib.ZSTD_createDCtx.argtypes = []
    lib.ZSTD_createDCtx.restype = ctypes.c_void_p
    lib.ZSTD_freeDCtx.argtypes = [ctypes.c_void_p]
    lib.ZSTD_freeDCtx.restype = ctypes.c_size_t
    lib.ZSTD_decompressStream.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    lib.ZSTD_decompressStream.restype = ctypes.c_size_t
    _LIBZSTD = lib
    return lib


def _check_zstd(lib, code):
    if lib.ZSTD_isError(code):
        raise ValueError(lib.ZSTD_getErrorName(code).decode("utf-8", errors="replace"))
