# agy-shim

OpenAI chat-completions endpoint backed by Google's official `agy acp` binary.
Lets Codex use Antigravity models through CLIProxyAPI with native tool calls.
Single Python file, standard library only.

```text
Codex -> CLIProxyAPI -> agy-shim :8323 -(ACP stdio)-> agy acp -> Google
                            ^-------(HTTP MCP: Codex's tools)------'
```

## Requirements

- Linux with systemd user units, Python 3.8+
- `agy` CLI installed and signed in (`agy`, or `agy acp --login`); tested with 1.5.18.
  Available models depend on the signed-in account's tier.
- [CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI)\* v7.2.113 or later (adds
  `support-prompt-cache-key`); verified end to end on upstream v8.1.8, including
  pasted images, `view_image` results, tool loops and follow-up turns.
- Codex CLI using the Responses API; tested with 0.171.0.

\* We run a modified CLIProxyAPI that sends Codex's `developer` messages as `user`.

## Setup

```bash
git clone https://github.com/future3OOO/agy-shim ~/projects/agy-shim   # path used by the unit
mkdir -p ~/.local/share/agy-shim ~/.config/agy-shim
cp ~/.local/bin/agy ~/.local/share/agy-shim/agy                          # pinned copy
(umask 077; python3 -c 'import secrets;print(secrets.token_urlsafe(32))' > ~/.config/agy-shim/api_key)
cp ~/projects/agy-shim/agy-shim.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now agy-shim
```

CLIProxyAPI `config.yaml` (key from `~/.config/agy-shim/api_key`):

```yaml
openai-compatibility:
  - name: "antigravity-acp"
    disable-cooling: true
    support-prompt-cache-key: true   # required: sessions are keyed on it
    headers:
      X-Codex-Thread-Id: "$thread-id"   # keeps sub-agents apart from their parent
    base-url: "http://127.0.0.1:8323/v1"
    api-key-entries:
      - api-key: "<agy-shim api key>"
    models:
      - name: "gemini-4-neon"
        alias: "gemini-4-neon"
```

List only models your agy account offers; others return `502 Unknown model ID`.

Codex profile: `base_url` = CLIProxyAPI, `wire_api = "responses"`, and
`web_search = "disabled"` (Codex executes every tool; agy's own tools are blocked).

After switching agy accounts or replacing the pinned binary:
`systemctl --user restart agy-shim`.

## Behavior

- One agy session per Codex thread (`X-Codex-Thread-Id`, else `prompt_cache_key`;
  Codex gives sub-agents their parent's `prompt_cache_key`).
- A tool call suspends agy's turn, goes to Codex as an OpenAI tool call, and resumes
  when Codex sends the result. agy runs calls one at a time.
- agy's built-in tools are denied by a PreToolUse hook and the permission handler.
- Steering (sending a message while a turn runs) cancels agy's turn with ACP
  `session/cancel` and continues in the same session.
- Codex's transcript is authoritative. A request that no longer extends the live
  session (compaction, resume, tool set change, restart) rebuilds it from the
  transcript, images included, and logs `ledger miss`. agy drops prompt text past
  ~191 KB, so a rebuild keeps the newest messages that fit.
- agy cancels a tool call after 3 minutes. The shim ends that agy turn and prompts the
  call's result into the same session when Codex returns it.
- Each live session is one agy worker (~290 MB). Idle sessions beyond
  `AGY_SHIM_MAX_SESSIONS` are parked least recently used first: the worker exits and
  the next request reopens the session with ACP `session/resume`, history intact.
- agy runs with `--process-per-session` (needed for HTTP MCP), `--disable-telemetry`
  and `AGY_CLI_DISABLE_AUTO_UPDATE=1`. If agy exits, the shim exits and systemd restarts it.

## Configuration

| Variable | Default |
|---|---|
| `AGY_SHIM_PORT` | `8323` |
| `AGY_SHIM_AGY` | `~/.local/share/agy-shim/agy` |
| `AGY_SHIM_API_KEY_FILE` | `~/.config/agy-shim/api_key` |
| `AGY_SHIM_MAX_SESSIONS` | `12` |

Logs: `journalctl --user -u agy-shim -f`
