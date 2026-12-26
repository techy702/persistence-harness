"""Keeps a few bytes so that only this Windows account on this PC can read them again."""

import ctypes
import sys
from ctypes import wintypes

_NO_QUESTIONS = 0x1


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _call(name: str, data: bytes) -> bytes:
    if sys.platform != "win32":
        raise OSError("Windows' protected storage is only there on Windows")
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    held = ctypes.create_string_buffer(data, len(data))
    given = _Blob(len(data), ctypes.cast(held, ctypes.c_void_p))
    made = _Blob()
    work = getattr(crypt, name)
    work.argtypes = [
        *(ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p),
        *(ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)),
    ]
    work.restype = wintypes.BOOL
    if not work(ctypes.byref(given), None, None, None, None, _NO_QUESTIONS, ctypes.byref(made)):
        raise OSError(f"Windows' protected storage refused (error {ctypes.get_last_error()})")
    try:
        return ctypes.string_at(made.data, made.size)
    finally:
        kernel.LocalFree(made.data)


def protect(data: bytes) -> bytes:
    if sys.platform != "win32":
        from harness.unix_runtime import protect as unix_protect

        return unix_protect(data)
    return _call("CryptProtectData", data)


def unprotect(data: bytes) -> bytes:
    """OSError for what another account, another PC or nobody protected."""
    if sys.platform != "win32":
        from harness.unix_runtime import unprotect as unix_unprotect

        return unix_unprotect(data)
    return _call("CryptUnprotectData", data)
