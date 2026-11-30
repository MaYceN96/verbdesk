"""Experimental ADR-003 launcher primitives; no task registration.

This module is intentionally an offline launcher library. It can inspect the
interactive explorer token and prepare inherited pipe handles, but callers
must explicitly opt into CreateProcessAsUser in a later reviewed step.
"""
from __future__ import annotations

import ctypes
import json
import os
import shlex
import subprocess
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from .broker_transport import BrokerError, close_handle, create_duplex_pipes

IS_WIN = os.name == "nt"

if IS_WIN:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
    _HANDLE = wintypes.HANDLE
    TOKEN_QUERY = 0x0008
    TOKEN_DUPLICATE = 0x0002
    TOKEN_ASSIGN_PRIMARY = 0x0001
    TOKEN_ADJUST_DEFAULT = 0x0080
    TOKEN_ADJUST_SESSIONID = 0x0100
    TOKEN_ALL_REQUIRED = TOKEN_QUERY | TOKEN_DUPLICATE | TOKEN_ASSIGN_PRIMARY | TOKEN_ADJUST_DEFAULT | TOKEN_ADJUST_SESSIONID
    SecurityImpersonation = 2
    TokenPrimary = 1
    TokenElevation = 20
    TokenIntegrityLevel = 25
    _k32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
    _k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _k32.OpenProcess.restype = _HANDLE
    _k32.ProcessIdToSessionId.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    _k32.ProcessIdToSessionId.restype = wintypes.BOOL
    _adv.OpenProcessToken.argtypes = (_HANDLE, wintypes.DWORD, ctypes.POINTER(_HANDLE))
    _adv.OpenProcessToken.restype = wintypes.BOOL
    _adv.DuplicateTokenEx.argtypes = (_HANDLE, wintypes.DWORD, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(_HANDLE))
    _adv.DuplicateTokenEx.restype = wintypes.BOOL
    _adv.GetTokenInformation.argtypes = (_HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    _adv.GetTokenInformation.restype = wintypes.BOOL
    _adv.CreateProcessAsUserW.argtypes = (
        _HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
        ctypes.c_void_p, ctypes.c_void_p,
    )
    _adv.CreateProcessAsUserW.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = (_HANDLE,)
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.TerminateProcess.argtypes = (_HANDLE, wintypes.UINT)
    _k32.TerminateProcess.restype = wintypes.BOOL


@dataclass
class MediumToken:
    handle: int
    session_id: int
    elevated: bool


@dataclass
class ChildProcess:
    process_id: int
    thread_id: int
    process_handle: int
    thread_handle: int


def explorer_medium_token() -> MediumToken:
    """Get the active console user's token and duplicate it as primary.

    The caller must close the returned handle. This only discovers/verifies the
    token; it does not start a process.
    """
    if not IS_WIN:
        raise BrokerError("unsupported", "Windows only")
    session = int(_k32.WTSGetActiveConsoleSessionId())
    # WTSQueryUserToken requires SeTcbPrivilege. Find the interactive
    # explorer.exe instead and duplicate its process token.
    import subprocess
    query = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command",
         "Get-Process explorer -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Id"],
        capture_output=True, text=True, timeout=5,
    )
    try:
        explorer_pid = int(query.stdout.strip())
    except ValueError as exc:
        raise BrokerError("token_unavailable", "找不到交互式 explorer.exe") from exc
    explorer_session = wintypes.DWORD()
    if not _k32.ProcessIdToSessionId(explorer_pid, ctypes.byref(explorer_session)) or int(explorer_session.value) != session:
        raise BrokerError("token_unavailable", "explorer.exe 不在活动桌面 Session")
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    process = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, explorer_pid)
    if not process:
        raise BrokerError("token_unavailable", f"OpenProcess explorer err={ctypes.get_last_error()}")
    raw = _HANDLE()
    try:
        if not _adv.OpenProcessToken(process, TOKEN_ALL_REQUIRED, ctypes.byref(raw)):
            raise BrokerError("token_unavailable", f"OpenProcessToken err={ctypes.get_last_error()}")
    finally:
        _k32.CloseHandle(process)
    primary = _HANDLE()
    try:
        if not _adv.DuplicateTokenEx(raw, TOKEN_ALL_REQUIRED, None, SecurityImpersonation, TokenPrimary, ctypes.byref(primary)):
            raise BrokerError("token_duplicate_failed", f"DuplicateTokenEx err={ctypes.get_last_error()}")
    finally:
        _k32.CloseHandle(raw)
    value = wintypes.DWORD()
    size = wintypes.DWORD()
    if not _adv.GetTokenInformation(primary, TokenElevation, ctypes.byref(value), ctypes.sizeof(value), ctypes.byref(size)):
        _k32.CloseHandle(primary)
        raise BrokerError("token_query_failed", f"GetTokenInformation err={ctypes.get_last_error()}")
    if value.value:
        _k32.CloseHandle(primary)
        raise BrokerError("token_not_medium", "Explorer token is elevated")
    value = primary.value
    if value is None:
        _k32.CloseHandle(primary)
        raise BrokerError("token_query_failed", "DuplicateTokenEx returned null handle")
    return MediumToken(int(value), session, False)


def prepare_inherited_channel() -> tuple[int, int, int, int]:
    """Create the four endpoints for the broker parent/medium gateway child."""
    return create_duplex_pipes()


def close_token(token: MediumToken | None) -> None:
    if token and IS_WIN:
        _k32.CloseHandle(token.handle)


def launch_gateway_as_user(token: MediumToken, *, python_exe: str, cwd: str,
                           module_args: list[str], read_handle: int, write_handle: int) -> ChildProcess:
    """Launch a gateway with the Explorer token and only broker pipe handles inheritable."""
    if not IS_WIN:
        raise BrokerError("unsupported", "Windows only")
    _k32.GetCurrentProcess.restype = _HANDLE
    current = _HANDLE()
    class LUID(ctypes.Structure):
        _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]
    class TOKEN_PRIVILEGES(ctypes.Structure):
        _fields_ = [("PrivilegeCount", wintypes.DWORD), ("Luid", LUID), ("Attributes", wintypes.DWORD)]
    _adv.LookupPrivilegeValueW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.POINTER(LUID))
    _adv.AdjustTokenPrivileges.argtypes = (_HANDLE, wintypes.BOOL, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p)
    if _adv.OpenProcessToken(_k32.GetCurrentProcess(), 0x28, ctypes.byref(current)):
        try:
            privilege = TOKEN_PRIVILEGES()
            privilege.PrivilegeCount = 1
            privilege.Attributes = 2
            if _adv.LookupPrivilegeValueW(None, "SeIncreaseQuotaPrivilege", ctypes.byref(privilege.Luid)):
                _adv.AdjustTokenPrivileges(current, False, ctypes.byref(privilege), 0, None, None)
        finally:
            _k32.CloseHandle(current)
    env = dict(os.environ)
    env["DV_BROKER_READ_HANDLE"] = str(read_handle)
    env["DV_BROKER_WRITE_HANDLE"] = str(write_handle)
    env["PYTHONPATH"] = str(Path(cwd))
    block = "".join(f"{key}={value}\0" for key, value in sorted(env.items())) + "\0"
    env_buf = ctypes.create_unicode_buffer(block)
    command = subprocess.list2cmdline([python_exe, "-m", *module_args])
    cmd_buf = ctypes.create_unicode_buffer(command)

    class STARTUPINFO(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_ubyte)),
            ("hStdInput", _HANDLE), ("hStdOutput", _HANDLE), ("hStdError", _HANDLE),
        ]
    class STARTUPINFOEX(ctypes.Structure):
        _fields_ = [("StartupInfo", STARTUPINFO), ("lpAttributeList", ctypes.c_void_p)]
    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", _HANDLE), ("hThread", _HANDLE),
                    ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]
    si = STARTUPINFOEX()
    si.StartupInfo.cb = ctypes.sizeof(si)
    si.StartupInfo.lpDesktop = "winsta0\\default"
    _k32.InitializeProcThreadAttributeList.argtypes = (ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t))
    _k32.UpdateProcThreadAttribute.argtypes = (ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p)
    _k32.DeleteProcThreadAttributeList.argtypes = (ctypes.c_void_p,)
    attr_size = ctypes.c_size_t()
    _k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
    attr_buffer = ctypes.create_string_buffer(attr_size.value)
    si.lpAttributeList = ctypes.cast(attr_buffer, ctypes.c_void_p)
    if not _k32.InitializeProcThreadAttributeList(si.lpAttributeList, 1, 0, ctypes.byref(attr_size)):
        raise ctypes.WinError(ctypes.get_last_error())
    handles = (_HANDLE * 2)(read_handle, write_handle)
    if not _k32.UpdateProcThreadAttribute(si.lpAttributeList, 0, 0x20002, ctypes.cast(handles, ctypes.c_void_p), ctypes.sizeof(handles), None, None):
        _k32.DeleteProcThreadAttributeList(si.lpAttributeList)
        raise ctypes.WinError(ctypes.get_last_error())
    pi = PROCESS_INFORMATION()
    CREATE_UNICODE_ENVIRONMENT = 0x00000400
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    try:
        ok = _adv.CreateProcessAsUserW(
            token.handle, python_exe, cmd_buf, None, None, True,
            CREATE_UNICODE_ENVIRONMENT | CREATE_NEW_PROCESS_GROUP | 0x00080000 | 0x08000000,
            ctypes.cast(env_buf, ctypes.c_void_p), cwd,
            ctypes.byref(si), ctypes.byref(pi),
        )
        error = ctypes.get_last_error()
    finally:
        _k32.DeleteProcThreadAttributeList(si.lpAttributeList)
    if not ok:
        raise BrokerError("gateway_start_failed", f"CreateProcessAsUserW err={error}")
    return ChildProcess(int(pi.dwProcessId), int(pi.dwThreadId), int(pi.hProcess), int(pi.hThread))


def close_child(child: ChildProcess | None) -> None:
    if child and IS_WIN:
        _k32.CloseHandle(child.thread_handle)
        _k32.CloseHandle(child.process_handle)


def terminate_child(child: ChildProcess | None, exit_code: int = 0) -> None:
    if child and IS_WIN:
        _k32.TerminateProcess(child.process_handle, exit_code)


def linked_medium_token() -> MediumToken:
    """Use the broker's UAC-linked limited token, without SeTcbPrivilege."""
    from .elevation import _process_token
    current = _process_token()
    linked = _HANDLE()
    size = wintypes.DWORD()
    try:
        if not _adv.GetTokenInformation(current, 19, ctypes.byref(linked), ctypes.sizeof(linked), ctypes.byref(size)):
            raise BrokerError("token_unavailable", f"TokenLinkedToken err={ctypes.get_last_error()}")
    finally:
        _k32.CloseHandle(current)
    elevation = wintypes.DWORD()
    session = wintypes.DWORD()
    try:
        if not _adv.GetTokenInformation(linked, 20, ctypes.byref(elevation), ctypes.sizeof(elevation), ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not _adv.GetTokenInformation(linked, 12, ctypes.byref(session), ctypes.sizeof(session), ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        if elevation.value or session.value != _k32.WTSGetActiveConsoleSessionId():
            raise BrokerError("token_not_medium", "linked token must be limited in active session")
        if not linked.value:
            raise BrokerError("token_unavailable", "null linked token")
        primary = _HANDLE()
        if not _adv.DuplicateTokenEx(linked, TOKEN_ALL_REQUIRED, None, SecurityImpersonation, TokenPrimary, ctypes.byref(primary)):
            raise BrokerError("token_duplicate_failed", f"linked DuplicateTokenEx err={ctypes.get_last_error()}")
        _k32.CloseHandle(linked)
        linked = _HANDLE()
        if not primary.value:
            raise BrokerError("token_unavailable", "null primary token")
        return MediumToken(int(primary.value), int(session.value), False)
    except Exception:
        _k32.CloseHandle(linked)
        raise
