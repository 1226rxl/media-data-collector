"""Per-Windows-user storage for the Skill's own isolated browser context."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes as ct
import json
import os
from pathlib import Path
import re
import tempfile


def browser_mode():
    return os.environ.get("MDC_AUTH_MODE") == "browser"


def _path():
    base = os.environ.get("LOCALAPPDATA")
    if os.name != "nt":
        return None
    if not base or not Path(base).is_absolute():
        raise RuntimeError("无法定位本机 LocalAppData，已停止保存会话。")
    return Path(base) / "MediaDataCollector" / "auth" / "session.enc"


class _Blob(ct.Structure):
    _fields_ = [("length", ct.c_uint32), ("data", ct.c_void_p)]


def _protect(data: bytes, *, decode=False) -> bytes:
    # DPAPI default user scope. Never request machine scope or show a system prompt.
    crypt = ct.WinDLL("crypt32", use_last_error=True)
    fn = crypt.CryptUnprotectData if decode else crypt.CryptProtectData
    fn.argtypes = [ct.POINTER(_Blob), ct.c_void_p, ct.POINTER(_Blob), ct.c_void_p,
                   ct.c_void_p, ct.c_uint32, ct.POINTER(_Blob)]
    fn.restype = ct.c_int
    free = ct.WinDLL("kernel32").LocalFree
    free.argtypes = [ct.c_void_p]
    free.restype = ct.c_void_p
    buf = ct.create_string_buffer(data)
    src = _Blob(len(data), ct.addressof(buf))
    result = _Blob()
    if not fn(ct.byref(src), None, None, None, None, 1, ct.byref(result)):
        raise ct.WinError(ct.get_last_error())
    try:
        return ct.string_at(result.data, result.length)
    finally:
        ct.memset(result.data, 0, result.length)
        free(result.data)


@contextmanager
def exclusive():
    """Do not let logout/switch or two collectors race a session write."""
    path = _path()
    if path is None:
        yield
        return
    import msvcrt
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError("本机会话正在使用，请等待当前任务结束再操作。") from None
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def read():
    path = _path()
    if path is None or not path.exists():
        return None
    try:
        obj = json.loads(_protect(path.read_bytes(), decode=True))
        if (obj["version"] != 1 or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", obj["account"])
                or not re.fullmatch(r"[0-9]{1,32}", obj["search"])
                or not re.fullmatch(r"[0-9a-f]{32}", obj["profile"])
                or not isinstance(obj["state"]["cookies"], list)
                or not isinstance(obj["state"]["origins"], list)):
            raise ValueError
        return obj
    except (OSError, ValueError, KeyError, TypeError):
        raise RuntimeError("本机会话不可读，请执行 auth switch 重新登录。") from None


def save(account, search, profile, state):
    path = _path()
    if path is None:
        return
    # Keep only the application's own state, not third-party identity providers.
    hosts = {"app.meltwater.com", "auth.meltwater.com", "meltwater.com",
             "meltwater.io", "live.gaf-identity-provider.meltwater.io"}
    scoped = {
        "cookies": [c for c in state["cookies"] if c["domain"].lstrip(".").lower() in hosts],
        "origins": [o for o in state["origins"] if o["origin"] == "https://app.meltwater.com"],
    }
    record = dict(version=1, account=account, search=search, profile=profile, state=scoped)
    encrypted = _protect(json.dumps(record).encode())
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".enc")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encrypted)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def clear():
    path = _path()
    if path is not None:
        path.unlink(missing_ok=True)
