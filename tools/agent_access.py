#!/usr/bin/env python3
"""Enroll a manually issued key on the agent's machine; no server administration.

Examples (options work before or after the subcommand):
  python tools/agent_access.py configure --url https://desktop.example --config agent.json
  python tools/agent_access.py check --config agent.json
  python tools/agent_access.py call snapshot --args '{"session":"cloud"}'
  python tools/agent_access.py chain --file chain.json

A chain file contains {"steps": [...], "cleanup": [...], "stop_on_error": true}.
Use --file - for stdin. A key is accepted only through a hidden terminal prompt.
Config defaults to the user's desktop-verbs/agent.json configuration directory.

On the SERVER, an administrator may separately run these existing commands:
  python bin/dv-keys.py create --caller cloud-agent --scopes gui,shell
  python bin/dv-keys.py list
  python bin/dv-keys.py revoke --caller cloud-agent
Create prints a credential: run privately and transfer it through a secure channel.
This client never issues/revokes keys or deploys a gateway.
"""
from __future__ import annotations

import argparse
import getpass
import json
from pathlib import Path
import sys
import warnings

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dv.client import Client, ClientError, default_config_path, save_config, validate_url


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally reflects unrecognized arguments, which could include
        # an accidentally pasted credential. Never echo command-line input.
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid command arguments; use --help (keys are prompt-only).\n")


def _json_input(text: str):
    try:
        return json.loads(text)
    except (ValueError, UnicodeError):
        raise ClientError("Invalid JSON input") from None


def _hidden_key() -> str:
    # getpass otherwise falls back to echoed stdin if there is no terminal.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass("API key (hidden): ")
        except (getpass.GetPassWarning, EOFError):
            raise ClientError("A terminal with hidden input is required to enroll a key") from None


def main(argv: list[str] | None = None) -> int:
    common = _Parser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help="Private client config path")
    common.add_argument("--url", default=argparse.SUPPRESS, help="Gateway URL override")
    common.add_argument("--allow-http", action="store_true", default=argparse.SUPPRESS,
                        help="Permit cleartext HTTP to an explicitly trusted remote tunnel")
    common.add_argument("--timeout", type=float, default=argparse.SUPPRESS, help="Request timeout in seconds")
    parser = _Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, parents=[common])
    subs = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    subs.add_parser("configure", parents=[common], help="Save URL and a key entered at a hidden prompt")
    subs.add_parser("check", parents=[common], help="Read authenticated identity (GET /identity)")
    call = subs.add_parser("call", parents=[common], help="Execute a verb once")
    call.add_argument("verb")
    call.add_argument("--args", default="{}", help="Verb arguments as a JSON object")
    chain = subs.add_parser("chain", parents=[common], help="Execute a server-side chain once")
    chain.add_argument("--file", required=True, help="JSON chain file; - reads stdin")
    subs.add_parser("verbs", parents=[common], help="Read authenticated registry (GET /verbs)")
    submit = subs.add_parser('submit', parents=[common], help='Submit queryable/cancellable work')
    submit.add_argument('verb');submit.add_argument('--args', default='{}')
    subs.add_parser('requests',parents=[common],help='List own retained requests')
    for action in ('status','cancel'):
        sub = subs.add_parser(action,parents=[common]);sub.add_argument('request_id')
    args = parser.parse_args(argv)
    client = None
    try:
        config = getattr(args, "config", None)
        url = getattr(args, "url", None)
        allow_http = getattr(args, "allow_http", None)
        if args.command == "configure":
            if url is None:
                raise ClientError("configure requires --url")
            validate_url(url, allow_http=bool(allow_http))
            save_config(config if config is not None else default_config_path(), url, _hidden_key(),
                        allow_http=bool(allow_http))
            print(json.dumps({"ok": True, "configured": True}))
            return 0
        client = Client.from_config(config, url=url, allow_http=allow_http,
                                    timeout=getattr(args, "timeout", 180))
        if args.command == "check":
            result = client.identity()
        elif args.command == 'requests':
            result = client.requests()
        elif args.command in ('status','cancel'):
            result = getattr(client,args.command)(args.request_id)
        elif args.command == 'submit':
            payload = _json_input(args.args)
            if not isinstance(payload,dict):
                raise ClientError('Arguments must be an object')
            result = client.submit(args.verb,**payload)
        elif args.command == "verbs":
            result = client.verbs()
        elif args.command == "call":
            payload = _json_input(args.args)
            if not isinstance(payload, dict):
                raise ClientError("--args must be a JSON object")
            result = client.call(args.verb, **payload)
        else:
            try:
                text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                raise ClientError("Cannot read chain file") from None
            payload = _json_input(text)
            if not isinstance(payload, dict) or "steps" not in payload or set(payload) - {"steps", "cleanup", "stop_on_error"}:
                raise ClientError("Chain input requires steps; optional cleanup and stop_on_error")
            result = client.chain(payload["steps"], cleanup=payload.get("cleanup"),
                                  stop_on_error=payload.get("stop_on_error", True))
        print(json.dumps(client.redact(result), ensure_ascii=True, indent=2))
        return 1 if result.get("ok") is False else 0
    except ClientError as exc:
        error = {"ok": False, "error": str(exc)}
        if exc.status is not None:
            error["http_status"] = exc.status
        if exc.detail is not None:
            error["detail"] = exc.detail
        print(json.dumps(client.redact(error) if client is not None else error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('{"ok": false, "error": "Interrupted"}', file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
