"""Stdlib remote client and private, atomic cloud-agent configuration.

No retries are implicit: a lost response can follow a successful desktop action.
The API key is sent only in X-API-Key, never in URLs or caller arguments.
"""
from __future__ import annotations

import ctypes
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import stat
import tempfile
from typing import Any
import urllib.error
import urllib.parse
import urllib.request


class ClientError(Exception):
    """Safe-to-display failure; HTTP errors retain status and sanitized detail."""

    def __init__(self, message: str, *, status: int | None = None, detail=None):
        super().__init__(message)
        self.status = status
        self.detail = detail


def default_config_path() -> Path:
    root = os.environ.get("LOCALAPPDATA") if os.name == "nt" else os.environ.get("XDG_CONFIG_HOME")
    return (Path(root) if root else Path.home() / ".config") / "desktop-verbs" / "agent.json"


def validate_url(url: str, allow_http: bool = False) -> str:
    """Allow TLS remotely, or HTTP only for literal loopback/explicit consent."""
    try:
        if not isinstance(url, str) or any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url:
            raise ValueError
        p = urllib.parse.urlsplit(url)
        if p.scheme not in {"http", "https"} or not p.hostname or p.username is not None or p.password is not None:
            raise ValueError
        if p.query or p.fragment or "?" in url or "#" in url:
            raise ValueError
        if p.port is not None and not 1 <= p.port <= 65535:
            raise ValueError
        host = p.hostname
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host.lower() == "localhost"
        if p.scheme == "http" and not loopback and not allow_http:
            raise ClientError("Remote endpoints require HTTPS; use --allow-http only for a trusted tunnel")
        return url.rstrip("/")
    except (ValueError, TypeError):
        raise ClientError("Invalid endpoint URL (use http(s) without credentials, query or fragment)") from None


def _validate_key(key: str) -> None:
    if not isinstance(key, str) or not key or any(not 33 <= ord(c) <= 126 for c in key):
        raise ClientError("API key must be nonempty printable ASCII without whitespace")


def _windows_private_file(path: Path) -> None:
    """Protected DACL: full access to the current token user, no inherited ACEs."""
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    advapi.SetFileSecurityW.restype = wintypes.BOOL
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    token = wintypes.HANDLE()
    sid_text = wintypes.LPWSTR()
    descriptor = ctypes.c_void_p()
    try:
        if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
            raise OSError
        size = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)):
            raise OSError
        sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(sid_text)):
            raise OSError
        sddl = f"D:P(A;;FA;;;{sid_text.value})"
        if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
            raise OSError
        if not advapi.SetFileSecurityW(str(path), 0x80000004, descriptor):
            raise OSError
    finally:
        if descriptor.value:
            kernel.LocalFree(descriptor)
        if sid_text:
            kernel.LocalFree(ctypes.cast(sid_text, ctypes.c_void_p))
        if token:
            kernel.CloseHandle(token)


def save_config(path: str | os.PathLike, url: str, api_key: str, *, allow_http: bool = False) -> Path:
    """Replace config atomically after securing the empty temporary file.

    POSIX files are 0600; Windows files have a protected current-user-only DACL.
    A failed write leaves an existing config intact. Symlink targets are rejected.
    """
    _validate_key(api_key)
    url = validate_url(url, allow_http=allow_http)
    target = Path(path).expanduser().absolute()
    temp = None
    fd = None
    try:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ClientError("Config target must be a regular file, not a symlink")
        fd, name = tempfile.mkstemp(prefix=".agent-", suffix=".tmp", dir=target.parent)
        temp = Path(name)
        if os.name == "nt":
            _windows_private_file(temp)
        else:
            os.fchmod(fd, 0o600)
        payload = {"version": 1, "url": url, "api_key": api_key, "allow_http": bool(allow_http)}
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = None
            json.dump(payload, stream, ensure_ascii=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
        return target
    except OSError:
        raise ClientError("Cannot securely write client config") from None
    finally:
        if fd is not None:
            os.close(fd)
        if temp is not None:
            temp.unlink(missing_ok=True)


def load_config(path: str | os.PathLike | None = None) -> dict:
    target = Path(path if path is not None else default_config_path()).expanduser()
    try:
        if target.is_symlink():
            raise ClientError("Config must not be a symlink")
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ClientError("Config must be a regular file")
            if os.name != "nt" and (stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.getuid()):
                raise ClientError("Config must be owned by the current user and private (chmod 600)")
            data = json.load(stream)
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("allow_http", False), bool):
            raise ClientError("Unsupported client config")
        if not isinstance(data.get("api_key"), str) or not isinstance(data.get("url"), str):
            raise ClientError("Unsupported client config")
        _validate_key(data["api_key"])
        data["url"] = validate_url(data["url"], allow_http=data.get("allow_http", False))
        return data
    except (OSError, ValueError, UnicodeError):
        raise ClientError("Cannot read client config; run configure first") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    """Authenticated JSON client usable by an MCP adapter.

    call(verb, **args) returns the server receipt. identity() and verbs() issue
    authenticated GETs. chain(steps, cleanup=..., stop_on_error=True) sends one
    server-side chain. HTTP/transport errors raise ClientError; failed action
    receipts remain receipts. No environment proxies, redirects or retries.
    """

    def __init__(self, url: str, api_key: str, *, allow_http: bool = False, timeout: float = 180):
        _validate_key(api_key)
        self.url = validate_url(url, allow_http=allow_http)
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ClientError("Timeout must be a positive finite number")
        self.timeout = timeout
        self._api_key = api_key
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    @classmethod
    def from_config(cls, path: str | os.PathLike | None = None, *, url: str | None = None,
                    allow_http: bool | None = None, timeout: float = 180) -> Client:
        data = load_config(path)
        return cls(url if url is not None else data["url"], data["api_key"],
                   allow_http=data.get("allow_http", False) if allow_http is None else allow_http,
                   timeout=timeout)

    def redact(self, value: Any) -> Any:
        """Also scrub a malicious/error response that reflects the credential."""
        if isinstance(value, str):
            return value.replace(self._api_key, "[REDACTED]")
        if isinstance(value, list):
            return [self.redact(v) for v in value]
        if isinstance(value, dict):
            return {self.redact(k): self.redact(v) for k, v in value.items()}
        return value

    def _request(self, path: str, body: dict | None = None) -> dict:
        try:
            data = None if body is None else json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            raise ClientError("Request must contain JSON-compatible values") from None
        req = urllib.request.Request(self.url + path, data=data, method="GET" if body is None else "POST",
                                     headers={"Accept": "application/json", "Content-Type": "application/json",
                                              "X-API-Key": self._api_key})
        try:
            with self._opener.open(req, timeout=self.timeout) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            with exc:
                try:
                    detail = self.redact(json.load(exc))
                except (ValueError, UnicodeError):
                    detail = None
            raise ClientError("HTTP request failed", status=exc.code, detail=detail) from None
        except (OSError, urllib.error.URLError, http.client.HTTPException):
            raise ClientError("Cannot reach gateway (network, timeout or TLS failure)") from None
        except (ValueError, UnicodeError):
            raise ClientError("Gateway returned invalid JSON") from None
        if not isinstance(payload, dict):
            raise ClientError("Gateway returned a non-object response")
        return self.redact(payload)

    def identity(self) -> dict:
        return self._request("/identity")

    def submit(self, verb: str, **args) -> dict:
        return self._request('/requests', {'verb':verb,'args':args})

    def requests(self) -> dict:
        return self._request('/requests')

    def status(self, request_id: str) -> dict:
        if not request_id.isalnum():
            raise ClientError('Invalid request id')
        return self._request('/requests/'+request_id)

    def cancel(self, request_id: str) -> dict:
        if not request_id.isalnum():
            raise ClientError('Invalid request id')
        return self._request('/requests/'+request_id+'/cancel', {})

    def verbs(self) -> dict:
        return self._request("/verbs")

    def registry(self) -> dict:
        return self.verbs()

    def call(self, verb: str, **args) -> dict:
        if not isinstance(verb, str) or not verb:
            raise ClientError("Verb must be a nonempty string")
        return self._request("/call", {"verb": verb, "args": args})

    def chain(self, steps: list[dict], *, cleanup: list[dict] | None = None, stop_on_error: bool = True) -> dict:
        if not isinstance(steps, list) or not steps or any(not isinstance(s, dict) for s in steps):
            raise ClientError("Chain steps must be a nonempty array of objects")
        if cleanup is not None and (not isinstance(cleanup, list) or any(not isinstance(s, dict) for s in cleanup)):
            raise ClientError("Chain cleanup must be an array of objects")
        if not isinstance(stop_on_error, bool):
            raise ClientError("stop_on_error must be boolean")
        body = {"steps": steps, "stop_on_error": stop_on_error}
        if cleanup is not None:
            body["cleanup"] = cleanup
        return self._request("/chain", body)


HTTPClient = Client
