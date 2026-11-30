"""Cloud-agent client tests: ephemeral HTTP, no real keys or deployment."""
import contextlib
import getpass
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from dv.client import Client, ClientError, load_config, save_config, validate_url
from tools import agent_access


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.requests = []
        cls.key = "test-only-agent-credential"
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"]))) if self.command == "POST" else None
                cls.requests.append((self.command, self.path, dict(self.headers), body))
                if self.headers.get("X-API-Key") != cls.key:
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"ok":false,"error":"unauthorized"}')
                    return
                if self.path.endswith("/identity"):
                    response = {"ok": True, "caller": "cloud-agent", "scopes": ["gui", "shell"]}
                elif self.path.endswith("/verbs"):
                    response = {"ok": True, "verbs": [{"verb": "snapshot", "params": ["session"]}]}
                elif body and body.get("verb") == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "/identity")
                    self.end_headers()
                    return
                elif body and body.get("verb") == "invalid":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'not JSON')
                    return
                elif body and body.get("verb") == "list_response":
                    response = []
                elif body and body.get("verb") == "denied":
                    self.send_response(403)
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": cls.key}).encode())
                    return
                elif body and body.get("verb") == "failed":
                    response = {"ok": False, "error": "stale_ref"}
                else:
                    response = {"ok": True, "echo": body}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())
            do_GET = respond
            do_POST = respond
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "client.json"
        self.client = Client(self.url, self.key, timeout=3)

    def cli(self, *argv, key=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), patch.object(agent_access.getpass, "getpass", return_value=key or self.key):
            code = agent_access.main(list(argv))
        self.assertNotIn(self.key, out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def configure(self):
        save_config(self.path, self.url, self.key)

    def test_identity_and_registry(self):
        self.assertEqual(self.client.identity()["caller"], "cloud-agent")
        self.assertEqual(self.client.registry()["verbs"][0]["verb"], "snapshot")
        method, path, headers, body = self.requests[-1]
        self.assertEqual((method, path, body), ("GET", "/verbs", None))
        self.assertEqual(headers["X-Api-Key"], self.key)
        self.assertNotIn("X-Caller", headers)
        self.assertNotIn(self.key, repr(self.client))

    def test_call_and_chain_wire_contract(self):
        args = {"session": "cloud", "text": "你好", "pid": 2, "flags": [True, None]}
        self.assertEqual(self.client.call("snapshot", **args)["echo"], {"verb": "snapshot", "args": args})
        steps = [{"verb": "click", "args": {"ref": "r1"}}]
        cleanup = [{"verb": "close", "args": {}}]
        self.assertEqual(self.client.chain(steps, cleanup=cleanup, stop_on_error=False)["echo"],
                         {"steps": steps, "cleanup": cleanup, "stop_on_error": False})
        self.assertEqual(self.requests[-1][1], "/chain")

    def test_errors_are_structured_and_redacted(self):
        with self.assertRaises(ClientError) as cm:
            self.client.call("denied")
        self.assertEqual(cm.exception.status, 403)
        self.assertEqual(cm.exception.detail, {"error": "[REDACTED]"})
        self.assertNotIn(self.key, str(cm.exception))
        self.assertEqual(self.client.call("reflect", value=self.key)["echo"]["args"]["value"], "[REDACTED]")
        self.assertFalse(self.client.call("failed")["ok"])

    def test_no_redirect_or_implicit_retry(self):
        before = len(self.requests)
        with self.assertRaises(ClientError) as cm:
            self.client.call("redirect")
        self.assertEqual(cm.exception.status, 302)
        self.assertEqual(len(self.requests), before + 1)

    def test_bad_responses(self):
        for verb in ["invalid", "list_response"]:
            with self.subTest(verb=verb), self.assertRaises(ClientError):
                self.client.call(verb)

    def test_connection_failure_is_safe(self):
        with patch.object(self.client._opener, "open", side_effect=OSError(self.key)):
            with self.assertRaises(ClientError) as cm:
                self.client.identity()
        self.assertNotIn(self.key, str(cm.exception))

    def test_base_path_preserved(self):
        self.assertEqual(Client(self.url + "/gateway/", self.key).identity()["caller"], "cloud-agent")
        self.assertEqual(self.requests[-1][1], "/gateway/identity")

    def test_url_transport_policy(self):
        for url in ["https://desktop.example", "http://localhost:56202", "http://127.0.0.2", "http://[::1]:56202"]:
            with self.subTest(url=url):
                self.assertEqual(validate_url(url), url)
        for url in ["http://desktop.example", "http://10.0.0.1", "http://localhost.attacker.example", "http://2130706433"]:
            with self.subTest(url=url), self.assertRaises(ClientError):
                validate_url(url)
            self.assertEqual(validate_url(url, allow_http=True), url)
        for url in ["ftp://host", "https://user:secret@host", "https://host/?secret", "https://host/#secret", "https://host:99999", "https://host\n", "https://host\\@evil", "https://", "https://host?", None]:
            with self.subTest(url=url), self.assertRaises(ClientError):
                validate_url(url, allow_http=True)

    def test_atomic_config_replacement_and_roundtrip(self):
        self.configure()
        self.assertEqual(load_config(self.path)["api_key"], self.key)
        self.assertEqual(Client.from_config(self.path).identity()["caller"], "cloud-agent")
        with patch("dv.client.os.replace", side_effect=OSError("failure")):
            with self.assertRaises(ClientError):
                save_config(self.path, self.url, "replacement-test-value")
        self.assertEqual(load_config(self.path)["api_key"], self.key)
        self.assertEqual(list(self.path.parent.glob(".agent-*")), [])
        save_config(self.path, "http://tunnel.example:56202", self.key, allow_http=True)
        self.assertTrue(load_config(self.path)["allow_http"])
        self.assertEqual(Client.from_config(self.path).url, "http://tunnel.example:56202")

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_posix_private_config(self):
        self.configure()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.path.chmod(0o644)
        with self.assertRaises(ClientError):
            load_config(self.path)

    @unittest.skipUnless(os.name == "nt", "Windows protected DACL")
    def test_windows_acl_is_protected_current_user_only(self):
        import subprocess
        self.configure()
        # Inspect the saved ACL without reading or displaying its credential.
        script = "$a=Get-Acl -LiteralPath '" + str(self.path).replace("'", "''") + "'; $me=[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value; [pscustomobject]@{Protected=$a.AreAccessRulesProtected; Rules=@($a.Access | ForEach-Object { [pscustomobject]@{Sid=$_.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value; Allow=($_.AccessControlType -eq 'Allow'); Rights=[int]$_.FileSystemRights} }); Me=$me} | ConvertTo-Json -Depth 4 -Compress"
        proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, check=True)
        acl = json.loads(proc.stdout)
        self.assertTrue(acl["Protected"])
        self.assertEqual(len(acl["Rules"]), 1)
        self.assertEqual(acl["Rules"][0]["Sid"], acl["Me"])
        self.assertTrue(acl["Rules"][0]["Allow"])
        self.assertEqual(acl["Rules"][0]["Rights"] & 0x1F01FF, 0x1F01FF)

    def test_config_validation_and_no_secret_errors(self):
        for value in ["", "line\nbreak", "with space", "你好", None]:
            with self.subTest(value=value), self.assertRaises(ClientError):
                save_config(self.path, self.url, value)
        self.path.write_text('{"api_key":"' + self.key + '",broken}', encoding="utf-8")
        self.path.chmod(0o600)
        with self.assertRaises(ClientError) as cm:
            load_config(self.path)
        self.assertNotIn(self.key, str(cm.exception))

    def test_symlink_config_rejected(self):
        original = self.path.parent / "original.json"
        save_config(original, self.url, self.key)
        try:
            self.path.symlink_to(original)
        except OSError:
            self.skipTest("symlinks not permitted")
        with self.assertRaises(ClientError):
            load_config(self.path)
        with self.assertRaises(ClientError):
            save_config(self.path, self.url, self.key)

    def test_cli_enrollment_check_call_chain(self):
        self.assertEqual(self.cli("configure", "--url", self.url, "--config", str(self.path))[0], 0)
        self.assertEqual(json.loads(self.cli("--config", str(self.path), "check")[1])["caller"], "cloud-agent")
        code, out, _ = self.cli("call", "snapshot", "--config", str(self.path), "--args", '{"session":"cloud-agent"}')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["echo"]["args"], {"session": "cloud-agent"})
        with patch("sys.stdin", io.StringIO('{"steps":[{"verb":"snapshot","args":{}}]}')):
            code, out, _ = self.cli("chain", "--config", str(self.path), "--file", "-")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["echo"]["stop_on_error"])
        self.assertEqual(self.cli("call", "failed", "--config", str(self.path))[0], 1)
        self.assertEqual(self.cli("call", "denied", "--config", str(self.path))[0], 1)

    def test_cli_never_accepts_or_echoes_key_argument(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            agent_access.main(["configure", "--url", self.url, "--key", self.key])
        self.assertEqual(cm.exception.code, 2)
        self.assertNotIn(self.key, out.getvalue() + err.getvalue())

    def test_hidden_prompt_fails_without_secure_terminal(self):
        def insecure(*a, **k):
            import warnings
            warnings.warn("cannot hide input", getpass.GetPassWarning)
        with patch.object(agent_access.getpass, "getpass", side_effect=insecure):
            with self.assertRaises(ClientError):
                agent_access._hidden_key()

    def test_cli_invalid_input_and_transport_before_prompt(self):
        with patch.object(agent_access.getpass, "getpass") as prompt:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(agent_access.main(["configure", "--url", "http://remote.example", "--config", str(self.path)]), 1)
            prompt.assert_not_called()
        self.configure()
        self.assertEqual(self.cli("call", "snapshot", "--config", str(self.path), "--args", "[]")[0], 1)
        with patch("sys.stdin", io.StringIO('{"steps":[]}')):
            self.assertEqual(self.cli("chain", "--config", str(self.path), "--file", "-")[0], 1)

    def test_reject_invalid_requests(self):
        for timeout in [0, -1, float("inf"), float("nan")]:
            with self.assertRaises(ClientError):
                Client(self.url, self.key, timeout=timeout)
        with self.assertRaises(ClientError):
            self.client.call("snapshot", invalid=object())
        with self.assertRaises(ClientError):
            self.client.chain([], cleanup=[])
        with self.assertRaises(ClientError):
            self.client.chain([{}], stop_on_error="false")


if __name__ == "__main__":
    unittest.main()
