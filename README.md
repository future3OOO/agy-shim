# agy-shim

OpenAI chat-completions endpoint backed by Google's official `agy acp` binary,
so Codex can use Antigravity models through CLIProxyAPI with native tool calls.

```text
Codex --> CLIProxyAPI :8317 (openai-compatibility "antigravity-acp")
      --> agy-shim :8323 --(ACP stdio)--> agy acp --process-per-session --> Google
                ^------(HTTP MCP: Codex's tools)------'
```

- Each Codex conversation (`prompt_cache_key`) owns one agy ACP session.
  CLIProxyAPI must forward the key: `support-prompt-cache-key: true`.
- Codex's tools are served to agy over HTTP MCP. A model tool call suspends
  agy's turn inside MCP `tools/call`, goes back to Codex as an OpenAI tool
  call, and resumes when Codex sends the result. agy runs tool calls one at a
  time, so each call is one Codex round trip.
- agy's built-in tools are denied by a PreToolUse hook (`agy_shim.py hook`)
  installed in agy's empty working directory, and by the permission handler.
  The system prompt tells the model to use only the MCP tools.
- Codex's transcript is authoritative. A request that does not extend the
  live session (compaction, resume, restart, interrupt) rebuilds the session
  from a flattened transcript and logs `ledger miss`.
- agy cancels an MCP call after 3 minutes; the shim then discards the session,
  and the next request rebuilds it.
- Each live session holds an agy worker process (~240 MB). Beyond
  `AGY_SHIM_MAX_SESSIONS` (default 12) the least recently used idle session is
  closed; sessions with a suspended tool call or an active request are never
  closed. Restarting the shim closes all sessions.

## Run

```bash
mkdir -p ~/.local/share/agy-shim && cp ~/.local/bin/agy ~/.local/share/agy-shim/agy   # pinned binary
(umask 077; python3 -c 'import secrets;print(secrets.token_urlsafe(32))' > ~/.config/agy-shim/api_key)
cp agy-shim.service ~/.config/systemd/user/ && systemctl --user enable --now agy-shim
```

agy is launched with `--process-per-session` (required for agy to advertise
HTTP MCP), `--disable-telemetry`, and `AGY_CLI_DISABLE_AUTO_UPDATE=1`. The
shim exits if agy exits, and systemd restarts it.

Environment: `AGY_SHIM_PORT` (8323), `AGY_SHIM_AGY` (binary path),
`AGY_SHIM_API_KEY_FILE` (`~/.config/agy-shim/api_key`),
`AGY_SHIM_MAX_SESSIONS` (12).
