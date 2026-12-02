<div align="center">

# Telegram AI Core

**The shared engine behind ClaudeAsk and CodexAsk.**

Part of **[Telegram AI](https://github.com/maleon17/telegram-ai)** — Claude Code and Codex from Telegram, on your own subscription.

</div>

---

> **You probably don't need to install this yourself.** The setup scripts of **[ClaudeAsk](https://github.com/maleon17/claude-ask)** and **[CodexAsk](https://github.com/maleon17/codex-ask)** fetch it next to their own folder and run what they need. Read on if you want to know how the pieces fit, manage relay credentials by hand, or work on the userbot module.

This repository holds what both userbot products share, so that either one can be installed on its own: the queue relay between the userbot and the backend, the Telegram-action tools the agents use, and the single source both userbot modules are built from.

## What is here

| Piece | File | Role |
|---|---|---|
| Queue relay | `cmd_queue.py` | Authenticated HTTP relay between the userbot and the backend workers |
| Telegram actions | `telegram_actions_mcp.py` | MCP server: real Telegram actions, executed by the userbot that holds the session |
| Userbot modules | `module/` | One template, built into `claude_ask.py` and `codex_ask.py`; plus the `jarvis_ask.py` coordinator |
| Registry | `registry.py` | Which components are installed on this host, and where |
| Installers | `install_relay.sh`, `register_instance.sh` | Idempotent, non-interactive; used by the product setup scripts |
| Userbot host | `deploy/userbot/`, `scripts/setup_userbot_network.sh` | Local Docker userbot, or Tailscale for a remote one |
| Optional tenant isolation | [`isolation/`](isolation/README.md) | Opt-in Unix UID isolation installer, helpers and tests for the bridges |

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/architecture-dark.svg">
  <img alt="Your userbot's modules talk to the cmd_queue.py relay, which authenticates every instance and decides ownership; the ClaudeAsk and CodexAsk workers answer through it; their agents use telegram_actions_mcp.py, whose tool calls go back through the relay to the userbot; the bridges use it with an owner-only bridge token and receive delegate_to_bridge tasks; registry.json records which parts live where." src="docs/architecture-light.svg" width="860">
</picture>

The backend never owns the Telegram account. A Telegram action is queued back to the module that holds the live session, and the agent sees the real result before it can claim the action happened.

Owner requests can also manage an existing group or channel through `telegram-actions`: `set_chat_photo`, `edit_message`, `pin_message`, `unpin_message`, `delete_chat_messages` (at most 20 IDs in an explicit group or channel), and `send_photo` with a caption. Chats must be named explicitly by ID, @username, or an unambiguous exact name. Images use the same outgoing-file relay as `send_file`. These actions are unavailable to triggers and other requesters; `delete_messages` still acts only in the current chat.

## The component registry

`~/.config/telegram-ai/registry.json` (override the directory with `TELEGRAM_AI_CONFIG_DIR`):

```json
{
  "version": 1,
  "components": {
    "core":          {"path": "/home/me/telegram-ai-core", "python": "…/.venv/bin/python"},
    "relay":         {"path": "…", "unit": "jarvis-ask-cmd-queue.service", "url": "http://127.0.0.1:9092",
                      "config_dir": "…", "state_dir": "…"},
    "claude-ask":    {"path": "…", "unit": "…", "persona_dir": "…", "owner_name": "…", "owner_tg_id": "…"},
    "codex-ask":     {"path": "…", "unit": "…", "persona_dir": "…"},
    "claude-bridge": {"path": "…", "unit": "…"},
    "codex-bridge":  {"path": "…", "unit": "…"}
  }
}
```

Every component writes its own entry when its `setup.sh` runs and looks its neighbours up here instead of guessing directory names. The file format is the contract: it is simple enough that the two bridges, which do not depend on this repository, read and write it with a few lines of their own. An entry whose `path` no longer exists is treated as absent, unless it has an absolute `delegate_dir`; in that case the registry checks that directory instead.

```bash
.venv/bin/python registry.py list
.venv/bin/python registry.py get relay url
.venv/bin/python registry.py register claude-bridge path=/srv/claude-telegram-bridge
```

## Relay authentication

Two small maps live in the configuration directory (`~/.config/telegram-ai/`), mode `0600`, owned by the user the relay runs as:

- `relay-tokens.json` — `sha256(token)` → `instance_id`; the token itself is never stored
- `relay-owners.json` — `instance_id` → Telegram owner ID

In the default single-user installation, no `sudo` is involved in managing them. The running relay notices an edit by itself: adding an instance does not restart it or drop requests in flight. In the optional service-user layout, only the service account or an administrator can edit its private config directory.

```bash
./register_instance.sh mybot 123456789                      # prints the new token once
.venv/bin/python cmd_queue.py --list                        # instances, owners, token counts
.venv/bin/python cmd_queue.py --revoke-tokens mybot         # invalidates every token of that instance
```

Each worker keeps its own token in `relay-token-claude.env` / `relay-token-codex.env` there, so installing one product never overwrites the other's credentials.

A Telegram bridge on the same host can get a narrower **bridge token** (`--add-bridge-token <instance>`, done automatically by the bridges): it lets the instance's owner use that instance's Telegram actions from their bridge chat — always as the owner, whatever the caller claims — and can do nothing else. `--owned-by <telegram_id>` lists the instances a person owns.

The relay also serves `delegate_to_bridge` itself: a userbot request may hand a task to the owner's coding agent in a Telegram bridge and get the answer back. It is allowed only in the instance owner's own request — never from a trigger, another person or a bridge token.

For a relay running under a separate service account, register each bridge with `delegate_dir=<JARVIS_RELAY_ROOT>/_bridge/<claude|codex>`. The relay then writes requests to `<delegate_dir>/queue` with mode `0660`, reads acknowledgements from `<delegate_dir>/result`, and accepts final answers only from `<delegate_dir>/final`. The bridge must read the shared `queue`, write its acknowledgement to `result/<uuid>.json`, and copy the final answer to `final/<uuid>.json`; both files need mode `0660`. Create these directories before enabling the field; the relay does not create them. Without `delegate_dir`, the existing `cross_delegate_queue`, `cross_delegate_result`, and final answer paths remain in use.

The authenticated userbot reports who sent a request. The relay cannot prove the original Telegram sender itself, so the userbot is an explicit trust boundary; owner authorisation is nevertheless derived server-side from the token's instance, and a client cannot simply claim to be the owner. Requests, tool calls, results, personas, resets, cancellations and downloadable artifacts are all scoped by instance.

Runtime state (queues, uploads, request manifests) lives in `~/.local/state/telegram-ai` (`JARVIS_STATE_DIR`), mode `0700` — never `/tmp`, because it carries chat text and media. The relay and every worker on a host must share that directory.

Authenticated clients can upload a file with `POST /upload_stream?filename=<URL-encoded name>`, `Content-Type: application/octet-stream`, and a required `Content-Length`. The request body contains the file's raw bytes. The response is `{"status":"ok","path":"...","filename":"..."}`. The relay writes in 1 MiB chunks to the instance's `uploads/` directory. The existing multipart `POST /upload` remains available with its 50 MiB limit.

`JARVIS_UPLOAD_MAX_BYTES` limits one streamed file (default 4 GiB), and `JARVIS_UPLOAD_QUOTA_BYTES` limits the total size of files in one instance's `uploads/` directory (default 10 GiB). The relay removes expired uploaded files and their artifact registrations every `JARVIS_UPLOAD_SWEEP_S` seconds (default 600). `JARVIS_UPLOAD_TTL_S` sets the age limit by file modification time (default 86400 seconds); `0` disables cleanup.

An optional tenant deployment sets `JARVIS_RELAY_ROOT`. In that mode the relay uses `<root>/<instance>/` for each instance's file queues, editable personas (`personas/<instance>.md` and `personas/.lang/`), and uploads (`uploads/`). Its ten instance leaves are `ask_queue`, `ask_result`, `tool_queue`, `tool_result`, `tool_context`, `xask_queue`, `xask_result`, `xask_reset`, `personas`, and `uploads`. Artifact registrations and request manifests remain under `<root>/_state/`. The root is `root:telegram-relay` mode `0751` (searchable by known name, not listable); each instance and queue leaf is `tenant:telegram-relay` mode `2770`, while `_state` and `_config` are `0700` for the relay account. The shared `_bridge/{claude,codex}/{queue,result,final}` directories are owned by the relay service user and group `telegram-relay`, mode `2770`. The token and owner maps remain in `TELEGRAM_AI_CONFIG_DIR`. Queue reads accept only regular files up to 8 MiB. The example service runs a root-owned copy under `/opt/telegram-ai/relay`, since its service user cannot read an admin tenant's workspace. The isolation installer can stage or update this copy with `--relay-source DIR` and creates its own venv on a live install. The legacy paths and per-directory overrides remain in effect when `JARVIS_RELAY_ROOT` is unset. See [the isolation guide](isolation/README.md#relay-instance-queues) before switching a running relay.

## Installing the relay by hand

```bash
git clone https://github.com/maleon17/telegram-ai-core.git ~/.telegram-ai-core
cd ~/.telegram-ai-core
./install_relay.sh                       # virtualenv, systemd unit, registry entries
./register_instance.sh mybot 123456789   # first instance; this also starts the relay
```

`install_relay.sh` leaves a relay that is already running untouched. `JARVIS_RELAY_BIND` (default `127.0.0.1`) and `JARVIS_QUEUE_PORT` (default `9092`) can be set in `~/.config/telegram-ai/relay.env`.

## The userbot modules

`module/ask_module.py.tmpl` is the single source of both modules. They differ only in names (module, commands, relay endpoints) and a few backend-specific lines:

```bash
python3 module/build.py            # writes module/dist/claude_ask.py and codex_ask.py
python3 module/build.py --check    # fails if dist/ is stale (CI runs this)
python3 module/build.py --install  # also copies each module into its product checkout
```

Never edit the generated files — in `dist/` or in the product repositories — change the template and rebuild.

When a request includes a video, the module downloads it to a temporary file, streams it to the relay for the agent, and includes a transcript of the first two hours of audio in 10-minute segments plus a hint for extracting frames. The `video_max_mb` module setting limits downloads (default 4096 MB); larger videos are reported without downloading. The relay removes uploaded files after its configured retention period (one day by default). Older relays without streaming support can still receive files of up to 50 MB through the legacy upload endpoint.

Module commands (CodexAsk uses the `x` prefix: `.xask`, `.xstop`, …):

| Command | What it does |
|---|---|
| `.ask <question>` | Ask; the message is edited in place with live progress, then the answer |
| `.search <word>`, `.translate <text>` | Search the chat and answer; translate |
| `.stop` | Stop the request in this chat (as a reply to its message: only that one) |
| `.new` | Start a fresh session |
| `.persona` | View or replace the persona |
| `.asknet …` | Set up the connection to the backend; `.asknet check` verifies it |

Settings are stored in the module config, so `.cfg ClaudeAsk` / `.cfg CodexAsk` edits the same values that `.asknet` sets.

The interface language is the `language` setting (`auto` follows the userbot's `.setlang`). Its strings are in `module/locales/<lang>.json`, which `module/build.py` embeds into both modules; English is the reference, and a string missing from another language falls back to it. Changing the language also moves the persona (`/persona_language` on the relay): an unedited one is replaced by the product's `personas/default.<lang>.md.example`, an edited one is translated by the product's worker without keeping a session, and the owner's original is kept next to it, so switching back restores it as written.

## Tests

```bash
./scripts/run_tests.sh
```

Covers the relay, the registry, the MCP server and both built modules. Nothing in the suite needs Telegram, a Claude or Codex login, or a live relay.

## License

MIT, see [LICENSE](LICENSE). The userbot modules load into [Heroku](https://github.com/coddrago/Heroku), which is AGPLv3; the module files carry that notice.
