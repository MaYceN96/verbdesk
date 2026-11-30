"""Gateway-side client for the inherited anonymous broker channel."""
from __future__ import annotations

import os
import threading
import uuid
from typing import Any

from .broker_transport import BrokerError, close_handle, read_frame, write_frame


class InheritedBrokerClient:
    def __init__(self, read_handle: int | None = None, write_handle: int | None = None):
        self.read_handle = read_handle
        self.write_handle = write_handle
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return bool(self.read_handle and self.write_handle)

    def call(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.available:
            raise BrokerError("unavailable", "protected broker channel 未注入")
        request = dict(payload)
        request.setdefault("protocol", 2)
        request.setdefault("request_id", "req_" + uuid.uuid4().hex)
        write_handle = self.write_handle
        read_handle = self.read_handle
        if not write_handle or not read_handle:
            raise BrokerError("unavailable", "protected broker channel 未注入")
        # A timed-out channel is never reused: a late response must not be
        # mistaken for the next request. The daemon owns its handles until I/O ends.
        if not self._lock.acquire(timeout=3):
            raise BrokerError("busy", "broker channel busy")
        done = threading.Event()
        result: dict[str, Any] = {}
        def exchange() -> None:
            try:
                write_frame(write_handle, request)
                response = read_frame(read_handle)
                if response.get("request_id") != request["request_id"]:
                    raise BrokerError("bad_response", "request_id mismatch")
                result["response"] = response
            except Exception as exc:
                result["error"] = exc
            finally:
                done.set()
        threading.Thread(target=exchange, daemon=True, name="broker-exchange").start()
        timeout = min(620.0, max(3.0, float(request.get("wait_s") or request.get("timeout_s") or 20) + 10))
        if request.get("op") in {"keys_create", "keys_revoke", "keys_rotate", "keys_set_scopes"}:
            caller_to = float(request.get("caller_timeout_s") or 180.0)
            # K4：gateway 等 broker 留出余量（比 caller_timeout_s 少 3 秒），确保先于调用方超时回话
            timeout = min(620.0, max(10.0, caller_to - 3.0))
        if request.get("op") == "ping":
            timeout = 3.0
        try:
            if not done.wait(timeout):
                self.read_handle = self.write_handle = None
                def cleanup() -> None:
                    done.wait()
                    close_handle(read_handle)
                    close_handle(write_handle)
                threading.Thread(target=cleanup, daemon=True).start()
                raise BrokerError("timeout", "broker response timed out; channel retired")
            if "error" in result:
                self.read_handle = self.write_handle = None
                close_handle(read_handle)
                close_handle(write_handle)
                exc = result["error"]
                if isinstance(exc, BrokerError):
                    raise exc
                raise BrokerError("unavailable", str(exc))
            return result["response"]
        finally:
            self._lock.release()

    def health(self) -> dict[str, Any]:
        try:
            response = self.call({"op": "ping", "caller": "gateway"})
        except BrokerError as exc:
            return {"ok": False, "status": "unavailable", "reason": exc.reason, "detail": exc.message}
        ready = bool(response.get("ok") and response.get("elevated"))
        return {**response, "ok": ready, "status": "ok" if ready else "not_elevated"}

    def close(self) -> None:
        close_handle(self.read_handle)
        close_handle(self.write_handle)
        self.read_handle = None
        self.write_handle = None

    def run(self, *, caller: str, command: str, cwd: str | None = None, timeout_s: float | None = None,
            wait_s: float | None = None, stdin: str | None = None, env: dict[str, str] | None = None,
            max_chars: int | None = None, label: str = "", expected_exit_code: int | None = None) -> dict[str, Any]:
        return self.call({"op": "run", "caller": caller, "command": command, "cwd": cwd,
                          "timeout_s": timeout_s, "wait_s": wait_s, "stdin": stdin,
                          "env": env or {}, "max_chars": max_chars, "label": label,
                          "expected_exit_code": expected_exit_code})

    def start(self, **kwargs: Any) -> dict[str, Any]:
        return self.call({"op": "start", **kwargs})

    def status(self, *, caller: str, job_id: str, max_chars: int | None = None) -> dict[str, Any]:
        return self.call({"op": "status", "caller": caller, "job_id": job_id, "max_chars": max_chars})

    def kill(self, *, caller: str, job_id: str) -> dict[str, Any]:
        return self.call({"op": "kill", "caller": caller, "job_id": job_id})

    def jobs(self, *, caller: str) -> dict[str, Any]:
        return self.call({"op": "jobs", "caller": caller})

    def keys_create(
        self,
        *,
        caller: str,
        target_caller: str,
        scopes: list[str],
        note: str = "",
        dialog_deadline_s: int | None = None,
        caller_timeout_s: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": "keys_create",
            "caller": caller,
            "target_caller": target_caller,
            "scopes": list(scopes),
            "note": note,
        }
        if dialog_deadline_s is not None:
            payload["dialog_deadline_s"] = int(dialog_deadline_s)
        if caller_timeout_s is not None:
            payload["caller_timeout_s"] = int(caller_timeout_s)
        if request_id:
            payload["request_id"] = request_id
        return self.call(payload)

    def keys_revoke(
        self,
        *,
        caller: str,
        key_id: str | None = None,
        target_caller: str | None = None,
        dialog_deadline_s: int | None = None,
        caller_timeout_s: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"op": "keys_revoke", "caller": caller}
        if key_id:
            payload["key_id"] = key_id
        if target_caller:
            payload["target_caller"] = target_caller
        if dialog_deadline_s is not None:
            payload["dialog_deadline_s"] = int(dialog_deadline_s)
        if caller_timeout_s is not None:
            payload["caller_timeout_s"] = int(caller_timeout_s)
        if request_id:
            payload["request_id"] = request_id
        return self.call(payload)

    def keys_rotate(
        self,
        *,
        caller: str,
        target_caller: str,
        scopes: list[str],
        note: str = "rotated",
        dialog_deadline_s: int | None = None,
        caller_timeout_s: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": "keys_rotate",
            "caller": caller,
            "target_caller": target_caller,
            "scopes": list(scopes),
            "note": note,
        }
        if dialog_deadline_s is not None:
            payload["dialog_deadline_s"] = int(dialog_deadline_s)
        if caller_timeout_s is not None:
            payload["caller_timeout_s"] = int(caller_timeout_s)
        if request_id:
            payload["request_id"] = request_id
        return self.call(payload)

    def keys_set_scopes(
        self,
        *,
        caller: str,
        key_id: str,
        scopes: list[str],
        expected_scopes: list[str],
        dialog_deadline_s: int | None = None,
        caller_timeout_s: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "op": "keys_set_scopes",
            "caller": caller,
            "key_id": key_id,
            "scopes": list(scopes),
            "expected_scopes": list(expected_scopes),
        }
        if dialog_deadline_s is not None:
            payload["dialog_deadline_s"] = int(dialog_deadline_s)
        if caller_timeout_s is not None:
            payload["caller_timeout_s"] = int(caller_timeout_s)
        if request_id:
            payload["request_id"] = request_id
        return self.call(payload)
