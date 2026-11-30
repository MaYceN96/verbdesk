"""Protected broker transport primitives (Python phase of ADR-003).

The broker owns the privileged side. The gateway receives only two anonymous
pipe handles at process creation; no named endpoint is exposed.
"""
from __future__ import annotations

import ctypes
import json
import os
import struct
import threading
from ctypes import wintypes
from typing import Any

IS_WIN = os.name == "nt"
PROTOCOL_VERSION = 2
MAX_FRAME = 8 * 1024 * 1024

if IS_WIN:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _HANDLE = wintypes.HANDLE
    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _k32.CreatePipe.argtypes = (ctypes.POINTER(_HANDLE), ctypes.POINTER(_HANDLE), ctypes.c_void_p, wintypes.DWORD)
    _k32.CreatePipe.restype = wintypes.BOOL
    _k32.ReadFile.argtypes = (_HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
    _k32.ReadFile.restype = wintypes.BOOL
    _k32.WriteFile.argtypes = (_HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
    _k32.WriteFile.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = (_HANDLE,)
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.SetHandleInformation.argtypes = (_HANDLE, wintypes.DWORD, wintypes.DWORD)
    _k32.SetHandleInformation.restype = wintypes.BOOL
    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", wintypes.BOOL)]
    HANDLE_FLAG_INHERIT = 1


class BrokerError(RuntimeError):
    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        self.message = message or reason
        super().__init__(f"{reason}: {self.message}")


def encode_frame(payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    if len(body) > MAX_FRAME:
        raise BrokerError("payload_too_large", str(len(body)))
    return struct.pack("<I", len(body)) + body


def _read_exact(handle: int, size: int) -> bytes:
    if not IS_WIN:
        raise BrokerError("unsupported", "Windows only")
    buf = ctypes.create_string_buffer(size)
    got = wintypes.DWORD()
    offset = 0
    while offset < size:
        if not _k32.ReadFile(handle, ctypes.byref(buf, offset), size - offset, ctypes.byref(got), None):
            raise BrokerError("pipe_read_failed", str(ctypes.get_last_error()))
        if not got.value:
            raise BrokerError("pipe_closed")
        offset += got.value
    return buf.raw[:size]


def read_frame(handle: int) -> dict[str, Any]:
    head = _read_exact(handle, 4)
    (size,) = struct.unpack("<I", head)
    if size > MAX_FRAME:
        raise BrokerError("frame_too_large", str(size))
    try:
        data = _read_exact(handle, size).decode("utf-8")
        value = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BrokerError("bad_json", str(exc)) from exc
    if not isinstance(value, dict):
        raise BrokerError("bad_frame", "frame must be object")
    return value


def write_frame(handle: int, payload: dict[str, Any]) -> None:
    if not IS_WIN:
        raise BrokerError("unsupported", "Windows only")
    data = encode_frame(payload)
    sent = 0
    while sent < len(data):
        buf = ctypes.create_string_buffer(data[sent:])
        written = wintypes.DWORD()
        if not _k32.WriteFile(handle, buf, len(data) - sent, ctypes.byref(written), None):
            raise BrokerError("pipe_write_failed", str(ctypes.get_last_error()))
        if not written.value:
            raise BrokerError("pipe_closed")
        sent += written.value


def create_duplex_pipes() -> tuple[int, int, int, int]:
    """Return broker_read, gateway_write, gateway_read, broker_write handles.

    Anonymous CreatePipe handles are intentionally made inheritable only for the
    two gateway-side handles passed to CreateProcess. The broker retains the
    opposite endpoints and must close the child copies after process creation.
    """
    if not IS_WIN:
        raise BrokerError("unsupported", "Windows only")
    sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    broker_read, gateway_write = _HANDLE(), _HANDLE()
    gateway_read, broker_write = _HANDLE(), _HANDLE()
    if not _k32.CreatePipe(ctypes.byref(broker_read), ctypes.byref(gateway_write), ctypes.byref(sa), 0):
        raise BrokerError("pipe_create_failed", str(ctypes.get_last_error()))
    if not _k32.CreatePipe(ctypes.byref(gateway_read), ctypes.byref(broker_write), ctypes.byref(sa), 0):
        _k32.CloseHandle(broker_read); _k32.CloseHandle(gateway_write)
        raise BrokerError("pipe_create_failed", str(ctypes.get_last_error()))
    # CreatePipe defaults to inheritable handles. Clear inheritance on broker ends.
    for handle in (broker_read, broker_write):
        if not _k32.SetHandleInformation(handle, HANDLE_FLAG_INHERIT, 0):
            for h in (broker_read, gateway_write, gateway_read, broker_write): _k32.CloseHandle(h)
            raise BrokerError("pipe_acl_failed", str(ctypes.get_last_error()))
    return int(broker_read.value), int(gateway_write.value), int(gateway_read.value), int(broker_write.value)


def close_handle(handle: int | None) -> None:
    if IS_WIN and handle:
        _k32.CloseHandle(handle)
