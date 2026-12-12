#!/usr/bin/env python3
"""agy-shim: an OpenAI chat-completions endpoint backed by Antigravity's `agy acp`.

CLIProxyAPI sends chat-completions requests here. Each Codex conversation
(`prompt_cache_key`) owns one agy ACP session. Codex's tools are served to agy
from this process over HTTP MCP: when the model calls one, agy's turn stays
suspended inside the MCP `tools/call`, the call is returned to Codex as an
OpenAI tool call, and the turn resumes when Codex sends the tool result. Codex's
transcript stays authoritative; a request that no longer matches the live
session rebuilds it from a flattened transcript.

Run `agy_shim.py hook` as agy's PreToolUse hook: it allows only our MCP tools.
"""
import asyncio
import hashlib
import json
import logging
import os
import secrets
import sys
import tempfile
import time
import uuid
from pathlib import Path

log = logging.getLogger("agy-shim")

MCP_SERVER = "codex"
TOOL_PREFIX = f"mcp_{MCP_SERVER}_"
NUDGE = (
    "All of your built-in tools are disabled. Use only the tools provided by the "
    f"'{MCP_SERVER}' MCP server; the user's client executes them."
)
DENY_REASON = "Built-in tools are disabled; use the provided MCP tools instead."
EFFORTS = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "minimal": "low", "none": "low"}
STARTUP_TIMEOUT = 60
# Each live session holds an agy worker process (~290 MB); idle ones beyond this are parked.
MAX_SESSIONS = int(os.environ.get("AGY_SHIM_MAX_SESSIONS", "12"))
# agy 1.5.18 keeps the first 191,583 bytes of a prompt's text and replaces the rest with
# "<truncated N bytes>", so a rebuild that overflows loses its newest messages.
PROMPT_BYTES = 190_000


def hook_main():
    # agy denies the tool when this exits non-zero, so a malformed event fails closed.
    name = json.load(sys.stdin)["toolCall"]["name"]
    allowed = name.startswith(TOOL_PREFIX)
    print(json.dumps({"decision": "allow"} if allowed else {"decision": "deny", "reason": DENY_REASON}))


class AcpError(Exception):
    pass


class Burned(Exception):
    pass


def text_of(content):
    if isinstance(content, str):
        return content
    return "".join(p.get("text", "") for p in content or [] if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"))


def image_blocks(content):
    blocks = []
    for part in content if isinstance(content, list) else []:
        url = part.get("image_url", {}).get("url", "") if part.get("type") == "image_url" else ""
        if url.startswith("data:") and ";base64," in url:
            mime, data = url[5:].split(";base64,", 1)
            blocks.append({"type": "image", "mimeType": mime, "data": data})
    return blocks


def anchors(messages):
    """Identity of each non-assistant message. Assistant messages are our own output, and
    CLIProxyAPI regroups them (a trailing reasoning-only message later merges into the next
    text and tool calls), so they carry no identity; tool results bind calls by id."""
    return [hashlib.sha256(json.dumps([m["role"], m.get("content"), m.get("tool_call_id")], sort_keys=True).encode()).hexdigest()
            for m in messages if m["role"] != "assistant"]


def blocks(messages):
    """ACP prompt blocks for chat messages, keeping their images. Non-user messages are labelled."""
    out = []
    for m in messages:
        role, body = m["role"], text_of(m.get("content"))
        if role == "tool":
            body = f"[tool result id={m.get('tool_call_id')}]\n{body}"
        elif role != "user" and body:
            body = f"[{role}]\n{body}"
        if role == "assistant":
            body += "".join(f"\n[assistant called tool {tc['function']['name']} id={tc['id']}]\n{tc['function'].get('arguments', '')}"
                            for tc in m.get("tool_calls") or [])
        if body:
            out.append({"type": "text", "text": body})
        out.extend(image_blocks(m.get("content")))
    return out


class Acp:
    """One `agy acp --process-per-session` child speaking JSON-RPC over stdio."""

    def __init__(self, binary, workspace):
        self.binary, self.workspace = binary, workspace
        self.next_id = 0
        self.waiting = {}
        self.sessions = {}
        self.exited = asyncio.get_running_loop().create_future()

    async def start(self):
        env = dict(os.environ, AGY_CLI_DISABLE_AUTO_UPDATE="1")
        self.proc = await asyncio.create_subprocess_exec(
            self.binary, "acp", "--process-per-session", "--disable-telemetry",
            cwd=self.workspace, env=env, limit=1 << 26,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        self.reader = asyncio.create_task(self._read())
        init = await asyncio.wait_for(self.request("initialize", {
            "protocolVersion": 1, "clientCapabilities": {},
            "clientInfo": {"name": "agy-shim", "version": "1"}}), STARTUP_TIMEOUT)
        if init.get("agentCapabilities", {}).get("mcpCapabilities", {}).get("http") is not True:
            raise AcpError("agy acp does not advertise HTTP MCP support")
        log.info("agy %s ready", init.get("agentInfo", {}).get("version"))

    def _write(self, msg):
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())

    async def request(self, method, params):
        self.next_id += 1
        fut = asyncio.get_running_loop().create_future()
        self.waiting[self.next_id] = fut
        self._write({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        return await fut

    def notify(self, method, params):
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _answer(self, msg):
        if msg["method"] != "session/request_permission":
            self._write({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "not supported"}})
            return
        params = msg["params"]
        want = "allow_once" if params["toolCall"].get("name", "").startswith(TOOL_PREFIX) else "reject_once"
        option = next((o["optionId"] for o in params["options"] if o["kind"] == want), None)
        outcome = {"outcome": "selected", "optionId": option} if option else {"outcome": "cancelled"}
        self._write({"jsonrpc": "2.0", "id": msg["id"], "result": {"outcome": outcome}})

    async def _read(self):
        async for line in self.proc.stdout:
            msg = json.loads(line)
            if "method" in msg and "id" in msg:
                self._answer(msg)
            elif msg.get("method") == "session/update":
                conv = self.sessions.get(msg["params"]["sessionId"])
                if conv:
                    conv.on_update(msg["params"]["update"])
            elif "id" in msg:
                fut = self.waiting.pop(msg["id"])
                if "error" in msg:
                    fut.set_exception(AcpError(msg["error"].get("message", json.dumps(msg["error"]))))
                else:
                    fut.set_result(msg["result"])
        for fut in self.waiting.values():
            fut.set_exception(AcpError("agy acp exited"))
        self.exited.set_result(await self.proc.wait())


class Conversation:
    def __init__(self, shim, key, tools, instructions):
        self.shim, self.key = shim, key
        self.token = secrets.token_urlsafe(24)
        self.mcp = [{"type": "http", "name": MCP_SERVER, "url": f"http://127.0.0.1:{shim.port}/mcp/{self.token}", "headers": []}]
        self.tools = tools
        self.instructions = instructions
        self.session_id = None
        self.anchors = []
        self.pending = {}
        # Calls whose agy turn was abandoned while Codex still owes their results.
        self.orphans = set()
        self.events = asyncio.Queue()
        self.config = {}
        self.used = 0
        self.last_used = time.monotonic()
        self.cancelled = False
        self.dead = False
        # While parked: the close of this session's agy worker.
        self.parked = None

    async def open(self, model, effort):
        system = "\n\n".join(filter(None, [NUDGE, self.instructions]))
        res = await self.shim.acp.request("session/new", {
            "cwd": self.shim.workspace, "mcpServers": self.mcp,
            "_meta": {"antigravity": {"systemPrompt": {"append": system}}}})
        self.session_id = res["sessionId"]
        self.shim.acp.sessions[self.session_id] = self
        await self.configure(model, effort)

    def park(self):
        """Free this session's agy worker. agy keeps the session's history, system prompt and
        config on disk, so resume() reopens it natively on the conversation's next request."""
        self.shim.acp.sessions.pop(self.session_id, None)
        self.parked = asyncio.ensure_future(self.shim.close_session(self.session_id))

    async def resume(self):
        await self.parked
        res = await self.shim.acp.request("session/resume", {"sessionId": self.session_id, "cwd": self.shim.workspace,
                                                             "mcpServers": self.mcp})
        self.parked = None
        self.shim.acp.sessions[self.session_id] = self
        self.config = {o["id"]: o.get("currentValue") for o in res.get("configOptions", [])}

    async def configure(self, model, effort):
        for option, value in (("model", model), ("thought_level", EFFORTS.get(effort or ""))):
            if value and self.config.get(option) != value:
                await self.shim.acp.request("session/set_config_option", {
                    "sessionId": self.session_id, "configId": option, "value": value})
                self.config[option] = value

    def prompt(self, blocks):
        task = asyncio.ensure_future(self.shim.acp.request("session/prompt", {"sessionId": self.session_id, "prompt": blocks}))
        task.add_done_callback(lambda t: self.events.put_nowait(("error", t.exception()) if t.exception() else ("done", t.result())))

    def interrupt(self):
        """Abandon agy's in-flight turn and keep the session. Either Codex dropped the response
        (a steer drops unread output, see codex-rs session/turn.rs) or agy cancelled a call that
        outlived its MCP deadline while Codex still runs it; the next request is prompted into
        this session once the abandoned turn settles."""
        self.cancelled = True
        self.orphans = set(self.pending)
        self.shim.acp.notify("session/cancel", {"sessionId": self.session_id})
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(Burned())

    async def settle(self):
        """Wait for the cancelled turn to close and drop its unread output. agy sends every update
        of a turn before that turn's session/prompt response, so its done event is the boundary."""
        while (await self.events.get())[0] not in ("done", "error"):
            pass
        self.cancelled = False

    def on_update(self, update):
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            self.events.put_nowait(("text", update["content"].get("text", "")))
        elif kind == "agent_thought_chunk":
            self.events.put_nowait(("thought", update["content"].get("text", "")))
        elif kind == "usage_update":
            self.used = update.get("used", self.used)

    async def call(self, name, arguments):
        if self.dead or self.cancelled:
            raise Burned()
        call_id = "call_" + uuid.uuid4().hex[:24]
        fut = asyncio.get_running_loop().create_future()
        self.pending[call_id] = fut
        self.events.put_nowait(("tool_call", call_id, name, json.dumps(arguments)))
        try:
            return await fut
        finally:
            self.pending.pop(call_id, None)

    def burn(self, reason):
        if self.dead:
            return
        self.dead = True
        log.warning("conversation %s burned: %s", self.key[:12], reason)
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(Burned())
        self.shim.conversations.pop(self.key, None)
        self.shim.by_token.pop(self.token, None)
        if self.session_id and not self.parked:
            self.shim.acp.notify("session/cancel", {"sessionId": self.session_id})
            self.shim.acp.sessions.pop(self.session_id, None)
            asyncio.ensure_future(self.shim.close_session(self.session_id))


class Shim:
    def __init__(self, acp, port, api_key, workspace):
        self.acp, self.port, self.api_key, self.workspace = acp, port, api_key, workspace
        self.conversations = {}
        self.by_token = {}
        self.locks = {}

    async def close_session(self, session_id):
        try:
            await self.acp.request("session/close", {"sessionId": session_id})
        except AcpError as err:
            log.warning("session/close %s failed: %s", session_id, err)

    async def turn(self, body, emit, key):
        """Run one Codex request; emit() receives OpenAI delta dicts. Returns (finish_reason, usage)."""
        messages = body["messages"]
        if not key:
            raise ValueError("prompt_cache_key is required (enable support-prompt-cache-key upstream)")
        lead = 0
        while lead < len(messages) and messages[lead]["role"] in ("system", "developer"):
            lead += 1
        instructions = "\n\n".join(text_of(m.get("content")) for m in messages[:lead])
        tools = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                  "inputSchema": t["function"].get("parameters") or {"type": "object", "properties": {}}}
                 for t in body.get("tools") or [] if t.get("type") == "function"]
        ids = anchors(messages)
        async with self.locks.setdefault(key, asyncio.Lock()):
            conv = self.conversations.get(key)
            tail, miss = self.continuation(conv, messages, ids, tools, instructions)
            if tail is not None and conv.parked:
                try:
                    await conv.resume()
                except AcpError as err:
                    tail, miss = None, f"session resume failed: {err}"
            if tail is None:
                conv = await self.rebuild(conv, key, messages, lead, tools, instructions, body, miss)
            else:
                await conv.configure(body.get("model"), body.get("reasoning_effort"))
                results = [m for m in tail if m["role"] == "tool"]
                if conv.pending and not results:
                    # A steer: Codex dropped the response carrying the call, unread.
                    conv.interrupt()
                if results and not conv.orphans:
                    # Messages Codex sends alongside tool results (context updates) cannot join a
                    # suspended turn on their own, so they reach the model with the last result.
                    extra = "".join(f"\n\n[{m['role']}]\n{text_of(m.get('content'))}" for m in tail if m["role"] not in ("assistant", "tool"))
                    for i, m in enumerate(results):
                        text = text_of(m.get("content")) + (extra if i == len(results) - 1 else "")
                        # MCP image content has the same shape as the ACP image blocks.
                        content = ([{"type": "text", "text": text}] if text else []) + image_blocks(m.get("content"))
                        conv.pending[m["tool_call_id"]].set_result(content)
                else:
                    # A new message, or results for calls whose agy turn was abandoned.
                    if conv.cancelled:
                        await conv.settle()
                    conv.prompt(blocks(tail))
                    conv.orphans = set()
            conv.anchors = ids
            conv.last_used = time.monotonic()
            self.evict()
            return await self.drain(conv, emit)

    def evict(self):
        """Park the least recently used idle sessions beyond MAX_SESSIONS. Sessions with a
        suspended tool call or an active request are never evicted."""
        live = [c for c in self.conversations.values() if not c.parked]
        idle = sorted((c for c in live if not c.pending and not self.locks[c.key].locked()), key=lambda c: c.last_used)
        for conv in idle[:max(0, len(live) - MAX_SESSIONS)]:
            log.info("conversation %s parked: more than %d live sessions", conv.key[:12], MAX_SESSIONS)
            conv.park()

    def continuation(self, conv, messages, ids, tools, instructions):
        """(new messages, None) when this request extends the live session, else (None, reason)."""
        if conv is None or conv.dead:
            return None, None
        if conv.tools != tools:
            old, new = {t["name"] for t in conv.tools}, {t["name"] for t in tools}
            return None, f"tool set changed: added {sorted(new - old)} removed {sorted(old - new)}"
        if conv.instructions != instructions:
            return None, "instructions changed"
        if ids[:len(conv.anchors)] != conv.anchors:
            first = next(i for i in range(len(conv.anchors)) if i >= len(ids) or ids[i] != conv.anchors[i])
            return None, f"history diverged at non-assistant message {first} of {len(conv.anchors)} known"
        known = [i for i, m in enumerate(messages) if m["role"] != "assistant"][len(conv.anchors) - 1]
        tail = [m for m in messages[known + 1:] if m["role"] != "assistant"]
        results = [m.get("tool_call_id") for m in tail if m["role"] == "tool"]
        owed = set(conv.pending) or conv.orphans
        # Codex returns every owed call's result or, on a steer, none of them.
        if not tail or (results and set(results) != owed):
            return None, f"expected results for {sorted(owed)}, got {[m['role'] for m in tail]} {results}"
        return tail, None

    async def rebuild(self, old, key, messages, lead, tools, instructions, body, miss):
        if old:
            old.burn(f"request no longer matches the live session: {miss}")
        conv = Conversation(self, key, tools, instructions)
        self.conversations[key] = conv
        self.by_token[conv.token] = conv
        try:
            await conv.open(body.get("model"), body.get("reasoning_effort"))
        except AcpError as err:
            conv.burn(f"session setup failed: {err}")
            raise
        history = messages[lead:]
        if any(m["role"] in ("assistant", "tool") for m in history):
            # The newest messages that fit agy's prompt cap; the latest message is always kept.
            parts = [blocks([m]) for m in history]
            room, start = PROMPT_BYTES, len(parts)
            while start:
                size = sum(len(b["text"].encode()) for b in parts[start - 1] if b["type"] == "text")
                if size > room and start < len(parts):
                    break
                room -= size
                start -= 1
            log.warning("ledger miss for %s: rebuilding from the newest %d of %d flattened messages",
                        key[:12], len(parts) - start, len(parts))
            omitted = f" (its oldest {start} messages are omitted)" if start else ""
            conv.prompt([{"type": "text", "text": f"The conversation so far is recovered from the client's transcript below{omitted}. "
                                                  "Tool calls in it already ran; their results are included.\n\n<transcript>"}]
                        + [b for part in parts[start:] for b in part]
                        + [{"type": "text", "text": "</transcript>\n\nContinue the conversation from its last message."}])
        else:
            conv.prompt(blocks(history))
        return conv

    async def drain(self, conv, emit):
        while True:
            event = await conv.events.get()
            if event[0] == "text":
                await emit({"content": event[1]})
            elif event[0] == "thought":
                await emit({"reasoning_content": event[1]})
            elif event[0] == "tool_call":
                _, call_id, name, arguments = event
                await emit({"tool_calls": [{"index": 0, "id": call_id, "type": "function",
                                            "function": {"name": name, "arguments": arguments}}]})
                return "tool_calls", {"prompt_tokens": conv.used, "completion_tokens": 0, "total_tokens": conv.used}
            elif event[0] == "done":
                # agy's prompt usage sums every model call in the turn (one per tool round trip),
                # so it is not context size. Codex sizes its context window from this usage;
                # report agy's current context occupancy instead.
                u = event[1].get("usage", {})
                output = min(u.get("outputTokens", 0), conv.used)
                return "stop", {"prompt_tokens": conv.used - output, "completion_tokens": output,
                                "total_tokens": conv.used,
                                "completion_tokens_details": {"reasoning_tokens": u.get("thoughtTokens", 0)}}
            else:
                conv.burn(f"prompt failed: {event[1]}")
                raise event[1]

    async def mcp(self, conv, msg):
        method, params = msg.get("method"), msg.get("params") or {}
        if "id" not in msg:
            if method == "notifications/cancelled" and conv.pending and not conv.cancelled:
                log.info("conversation %s: agy cancelled a tool call (%s); awaiting its result", conv.key[:12], params.get("reason"))
                conv.interrupt()
            return None
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion"), "capabilities": {"tools": {}},
                      "serverInfo": {"name": MCP_SERVER, "version": "1"}}
        elif method == "tools/list":
            result = {"tools": conv.tools}
        elif method == "tools/call":
            try:
                output = await conv.call(params["name"], params.get("arguments") or {})
            except Burned:
                return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32000, "message": "conversation was reset"}}
            result = {"content": output}
        elif method == "ping":
            result = {}
        else:
            return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": f"unsupported: {method}"}}
        return {"jsonrpc": "2.0", "id": msg["id"], "result": result}

    async def serve(self, reader, writer):
        try:
            while await self.request(reader, writer):
                pass
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def request(self, reader, writer):
        line = await reader.readline()
        if not line:
            return False
        method, path, _ = line.decode("latin-1").split(" ", 2)
        headers = {}
        while (h := await reader.readline()) not in (b"\r\n", b"\n", b""):
            name, value = h.decode("latin-1").split(":", 1)
            headers[name.strip().lower()] = value.strip()
        body = await reader.readexactly(int(headers.get("content-length", "0")))
        if method == "POST" and path.startswith("/mcp/"):
            conv = self.by_token.get(path[5:])
            if conv is None:
                return respond(writer, 404, {"error": "unknown conversation"})
            reply = await self.mcp(conv, json.loads(body))
            return respond(writer, 202, None) if reply is None else respond(writer, 200, reply)
        if method == "POST" and path == "/v1/chat/completions":
            if headers.get("authorization") != f"Bearer {self.api_key}":
                return respond(writer, 401, {"error": {"message": "invalid api key"}})
            body = json.loads(body)
            # Codex gives sub-agents their root's prompt_cache_key; the thread id keeps them apart.
            await self.chat(body, writer, headers.get("x-codex-thread-id") or body.get("prompt_cache_key"))
            return False
        return respond(writer, 405 if path.startswith("/mcp/") else 404, {"error": "not found"})

    async def chat(self, body, writer, key):
        model, stream = body.get("model"), body.get("stream", False)
        base = {"id": "chatcmpl-" + uuid.uuid4().hex, "created": int(time.time()), "model": model}
        parts = {"content": "", "reasoning_content": "", "tool_calls": []}
        started = False

        async def emit(delta):
            nonlocal started
            if not stream:
                for k, v in delta.items():
                    parts[k] = parts[k] + v
                return
            if not started:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n")
                started = True
            sse(writer, {**base, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
            await writer.drain()

        try:
            finish, usage = await self.turn(body, emit, key)
        except (ValueError, KeyError, AcpError) as err:
            log.warning("request failed: %s", err)
            if started:
                sse(writer, {"error": {"message": str(err)}})
            else:
                respond(writer, 400 if isinstance(err, (ValueError, KeyError)) else 502, {"error": {"message": str(err)}})
            return
        except ConnectionError:
            conv = self.conversations.get(key)
            if conv:
                conv.interrupt()
            return
        if not stream:
            message = {"role": "assistant", "content": parts["content"] or None}
            if parts["reasoning_content"]:
                message["reasoning_content"] = parts["reasoning_content"]
            if parts["tool_calls"]:
                message["tool_calls"] = parts["tool_calls"]
            respond(writer, 200, {**base, "object": "chat.completion", "usage": usage,
                                  "choices": [{"index": 0, "message": message, "finish_reason": finish}]})
            return
        await emit({})
        sse(writer, {**base, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
        sse(writer, {**base, "object": "chat.completion.chunk", "choices": [], "usage": usage})
        writer.write(b"data: [DONE]\n\n")
        await writer.drain()


def sse(writer, obj):
    writer.write(b"data: " + json.dumps(obj).encode() + b"\n\n")


def respond(writer, status, payload):
    body = b"" if payload is None else json.dumps(payload).encode()
    writer.write(f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
    return True


def prepare_workspace():
    """An empty cwd for agy whose project hooks deny every built-in tool."""
    workspace = Path(tempfile.mkdtemp(prefix="agy-shim-"))
    (workspace / ".agents").mkdir()
    command = f"{sys.executable} {Path(__file__).resolve()} hook"
    hooks = {"agy-shim-gate": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": command}]}]}}
    (workspace / ".agents" / "hooks.json").write_text(json.dumps(hooks))
    return str(workspace)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    port = int(os.environ.get("AGY_SHIM_PORT", "8323"))
    api_key = Path(os.path.expanduser(os.environ.get("AGY_SHIM_API_KEY_FILE", "~/.config/agy-shim/api_key"))).read_text().strip()
    binary = os.path.expanduser(os.environ.get("AGY_SHIM_AGY", "~/.local/share/agy-shim/agy"))
    workspace = prepare_workspace()
    acp = Acp(binary, workspace)
    await acp.start()
    shim = Shim(acp, port, api_key, workspace)
    server = await asyncio.start_server(shim.serve, "127.0.0.1", port, limit=1 << 26)
    log.info("listening on 127.0.0.1:%d (workspace %s)", port, workspace)
    async with server:
        code = await acp.exited
    raise SystemExit(f"agy acp exited with status {code}")


if __name__ == "__main__":
    if sys.argv[1:] == ["hook"]:
        hook_main()
    else:
        asyncio.run(main())
