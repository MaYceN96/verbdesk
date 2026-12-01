# verbdesk

[中文](README.md) | English

[![MaYceN96/verbdesk MCP server](https://glama.ai/mcp/servers/MaYceN96/verbdesk/badges/score.svg)](https://glama.ai/mcp/servers/MaYceN96/verbdesk)

Lets several cloud agents share one Windows PC's desktop, browser and command line through a fixed verb table, with a checkable receipt for every step.

> Status: 0.10.1, Windows 10/11, Python. Used daily by the author; interfaces may still change.
>
> The author uses it every day to let cloud agents such as Muse and Hark work on their own Windows PC.

## How it differs from single-agent bridges

Most "let my cloud agent use my PC" projects are a bridge for one agent: one tunnel or SSH session, one key, and whoever holds it can do anything. That is fine for one agent. verbdesk is for when several agents share the same PC:

| | Single-agent bridge | verbdesk |
|---|---|---|
| Agents | one | several, each its own caller |
| Keys | one shared key | one key per agent, revocable on its own |
| Permissions | all or nothing | `gui` / `shell` / `shell:elevated` per key |
| Shared desktop | agents fight over mouse and keyboard | requests are queued |
| Admin commands | run in the same process | separate elevation broker, owner confirms on the PC |
| Did it work? | "command sent" | receipt with `verified` and evidence |

## What it is

```
cloud agent A ─┐
cloud agent B ─┼─ HTTP / MCP ──> gateway (one key + scopes per caller)
cloud agent C ─┘                   │
                                   ├─ desktop/browser verbs ──> providers (agent-desktop, cua-driver; swappable)
                                   ├─ plain shell
                                   └─ elevated shell ──> protected elevation broker (separate process, separate privilege)
```

Callers only know verbs (`click`, `find`, `page_navigate`, `shell_run`, ...), not which automation driver sits underneath. When a driver breaks, it can be swapped or degraded while the verb table stays the same.

## Who it's for: personal agents

Built for personal agents: one person, their own Windows PC, and a few agents working for them (in the cloud, on a phone, or on another machine). The agents need things that only exist on that PC, such as a logged-in browser, local apps and files, while the owner stays in charge of the machine:

- each agent is its own caller with its own key and scopes, revocable on its own;
- issuing keys and elevating privileges require the owner's confirmation on the PC itself; agents can't grant these to themselves;
- every step leaves a receipt and a log, so you can tell who did what, and when.

It is not meant for fleets of hosted enterprise desktops, and it does not handle the agents' own reasoning or memory.

## Four hard points

### 1. Graded receipts: done ≠ succeeded

Every call returns a receipt synchronously: `ok / verified / checks / observed / result`.

- `ok=true` only means the action was sent; `verified=true` means the result was checked afterwards. `ok=true, verified=false` is treated as not done.
- `verified` names its evidence where possible (exceptions are listed in `ERRORS.md` / `CONTRACTS.md`). Navigation, for example, is checked against the new URL the upstream returns (`upstream_url`); when the upstream itself can't confirm, the receipt says `unverifiable` instead of padding it with unrelated checks.

### 2. Versioned refs

Element refs are not the upstream driver's temporary handles but anchors managed by this layer: they record content features and relocate the element when a handle goes stale. A ref is scoped to one connection; when the connection or caller is recycled, old refs expire instead of silently pointing at another element.

### 3. Elevation through a separate broker

Commands that need administrator rights never run in the normal gateway:

- the broker is started by a highest-privilege scheduled task from a directory normal users can't write to, and checks its ACLs at startup, refusing to run if they are writable;
- the normal gateway runs with a restricted medium-integrity token and can only submit requests through a handle the broker passes it;
- interpreter and `cmd.exe` paths are fixed; callers can't override `PATH`, `PYTHONPATH` and similar variables;
- elevation audits are written where normal users can only read them, linked to gateway logs by `request_id`.

See `docs/ADR-002`, `docs/ADR-003`.

### 4. Multi-caller gateway

- One key per caller, with scopes `gui` / `shell` / `shell:elevated`; creating, rotating and revoking keys requires the owner to confirm on the local secure desktop.
- Requests have a full lifecycle: synchronous call, async submit, query, cancel; queue time and run time are recorded separately.
- When several callers share one desktop, their actions are queued so they don't fight over mouse and keyboard.

## Verbs

73 desktop/browser verbs in 14 groups (read, act, input, state, window, notifications, clipboard, verify, session, batch, page, ...), plus a shell group and gateway admin verbs (`whoami`, `gateway_status`, `keys_*`). Full table in [`VERBS.md`](VERBS.md); the single source of truth is `verbs/registry.json`.

## Use as an MCP server

The MCP entry is a stdio server with two tools: `dv` (run a verb) and `dv_verbs` (the catalog). It is a thin client: the gateway runs on the Windows PC, and the MCP server can run on the agent's side.

```json
{
  "mcpServers": {
    "verbdesk": {
      "command": "python",
      "args": ["-m", "dv.entry.mcp"],
      "cwd": "/path/to/verbdesk",
      "env": { "DV_GATEWAY_URL": "https://your-tunnel.example", "DV_API_KEY": "<caller key>" }
    }
  }
}
```

Or save the URL and key once with `python tools/agent_access.py configure`. With no gateway configured the server still starts and lists its tools; `dv` then returns `not_configured`. A `Dockerfile` is included for the same purpose.

## Where to look

| Topic | File |
|---|---|
| Architecture and layers | `ARCHITECTURE.md` |
| Verbs and parameters | `VERBS.md`, `GLOSSARY.md` |
| Receipts and error codes | `CONTRACTS.md`, `ERRORS.md` |
| Entry points (HTTP / MCP / relay) | `ENTRY.md`, `docs/ADR-001`, `docs/ADR-005` |
| Connecting a cloud agent | `docs/CLOUD-AGENT-ACCESS.md` |
| Drivers and patches | `PROVIDERS.md`, `PATCHES.md`, `DEPENDENCIES.md` |
| Owner panel (Kotlin desktop app: login, status, keys) | `panel/` |

Detailed docs are currently in Chinese.

Driver binaries are not shipped in the repo; fetch them with `tools/fetch_vendor.py`. Copy `config.example.json` to `config.json` and edit as needed.

## Installing the owner panel

1. Download `verbdesk-panel-*.msi` (or `.exe`) from [Releases](https://github.com/MaYceN96/verbdesk/releases/latest). The installer is unsigned, so Windows SmartScreen will warn; choose "More info → Run anyway".
2. Have a clone of this repo and Python 3.11 or newer.
3. The first-run wizard: language → project folder and Python (auto-detect available) → console password (UAC prompt) → outbound proxy (optional).
4. From the console you can start all services in order, stop them in reverse, and issue or revoke keys (the public release does not include the `mux` terminal pool; see Known limitations). Config and logs live in `%LOCALAPPDATA%\desktop-verbs-panel\`.

## Known limitations

- Windows only; needs a logged-in desktop session (Session 1).
- No auto-start at boot; start it manually when needed.
- Request records live in memory only and are cleared on gateway restart.
- `key_down` / `key_up` are not supported by the upstream driver; the success path of `click_at` in the installed build is not yet accepted.
- The panel lists a `mux` service (terminal pool) that talks to an external component the author uses privately; it is not part of the public release. On "start all", `mux` reports `Missing mux executable or script in project directory`; the other services (sshd / relay / gateway / tunnel) are unaffected, so it can be ignored.
- Remote access needs your own tunnel (the author uses a reverse SSH tunnel to a VPS; the gateway listens on loopback only).
- The gateway and elevation broker should only listen on local loopback; never expose them to the internet. See [`SECURITY.md`](SECURITY.md) for security issues.

## License

Apache-2.0. Third-party components: `THIRD_PARTY_NOTICES.md`.
