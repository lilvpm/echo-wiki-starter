"""One Echo launch, one private Codex app-server, one turn.

Executed with isolated Python and stdlib only. The daemon owns our process
group, stdin and JSONL log. Losing daemon stdin merely ends steering. Keep
draining the server and recording the result for restart adoption. Only this
client constructs requests. No workspace code, database, sockets or tokens.
"""
import hashlib
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import uuid


def emit(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)


def inputs(text):
    return [{"type": "text", "text": text, "text_elements": []}]


def read_lines(stream, source, events):
    try:
        with stream:
            for line in stream:
                events.put((source, json.loads(line)))
    except (ValueError, OSError):
        pass  # protocol EOF below is a failed turn unless completion was recorded
    finally:
        events.put((source, None))


def translate(method, item):
    """Keep the exec event contract consumed by budget, probes and report parsing."""
    kind = {"agentMessage": "agent_message", "commandExecution": "command_execution",
            "fileChange": "file_change", "mcpToolCall": "mcp_tool_call"}.get(item["type"])
    if kind:
        data = {re.sub(r"[A-Z]", lambda m: "_" + m[0].lower(), k): v for k, v in item.items()}
        data["type"] = kind
        emit(method.replace("/", "."), item=data)


class Run:
    def __init__(self, server, model, effort, resume, launch_id=None):
        self.server, self.model, self.effort, self.resume = server, model, effort, resume
        self.thread = self.turn = None
        self.pending = {}
        self.launch_id = launch_id
        self.launch_prompt = None
        self.usage = {}
        self.events = queue.Queue(maxsize=128)

    def send(self, **message):
        self.server.stdin.write((json.dumps(message) + "\n").encode())
        self.server.stdin.flush()

    def request(self, method, params, key=None):
        self.send(id=key or method, method=method, params=params)

    def decline(self, event):
        # Non-interactive like exec. Never grant permissions or manufacture an answer.
        method = event["method"]
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            self.send(id=event["id"], result={"decision": "decline"})
        elif method == "item/permissions/requestApproval":
            self.send(id=event["id"], result={"permissions": {}, "scope": "turn"})
        elif method == "item/tool/requestUserInput":
            self.send(id=event["id"], result={"answers": {}})
        else:
            self.send(id=event["id"], error={"code": -32601, "message": "Unsupported request"})

    def steer(self, message):
        rid, text = message["steering"], message["message"]["content"]
        client = str(uuid.uuid4())
        self.pending[client] = (rid, text)
        # Write ahead of the RPC. After a crash an ambiguous send must not be replayed.
        emit("echo.steer", id=rid, status="sending", thread=self.thread, turn=self.turn, client=client)
        self.request("turn/steer", dict(threadId=self.thread, expectedTurnId=self.turn,
                                       clientUserMessageId=client, input=inputs(text)), client)

    def steer_response(self, event):
        client = event["id"]
        error = event.get("error") or {}
        message = error.get("message", "")
        if (error.get("code") in (-32601, -32602) or message.startswith((
                "thread not found:", "no active turn to steer", "expected active turn id ", "ExpectedTurnMismatch",
                "cannot steer a review turn", "cannot steer a compact turn",
                "active turn uses a different output schema"))):
            rid, _ = self.pending.pop(client)
            emit("echo.steer", id=rid, status="refused")
        # Acknowledgment (even for the correct turn) is not a receipt. Unknown
        # errors, timeouts and mismatched results also need native evidence.

    def confirm(self, item):
        if item.get("type") != "userMessage":
            return
        client = item.get("clientId")
        parts = item.get("content", [])
        if (self.launch_prompt is not None and len(parts) == 1 and parts[0].get("type") == "text"
                and parts[0].get("text") == self.launch_prompt):
            emit("echo.launch", launch_id=self.launch_id, prompt_hash=hashlib.sha256(self.launch_prompt.encode()).hexdigest(),
                 thread=self.thread, turn=self.turn)
            self.launch_prompt = None
            return
        for key, (rid, text) in self.pending.items():
            if client is not None and client != key:
                continue
            if len(parts) == 1 and parts[0].get("type") == "text" and parts[0].get("text") == text:
                emit("echo.steer", id=rid, status="confirmed", text=text,
                     thread=self.thread, turn=self.turn, client=key)
                del self.pending[key]
                return

    def next_event(self, deadline=None):
        while True:
            timeout = None if deadline is None else deadline - time.monotonic()
            if timeout is not None and timeout <= 0:
                raise queue.Empty
            source, event = self.events.get(timeout=timeout)
            if source == "owner":
                if event and deadline is None:
                    self.steer(event)
            elif event is None:
                raise EOFError("Codex app-server closed stdout")
            elif "id" in event and "method" in event:
                self.decline(event)
            elif "id" in event and event["id"] in self.pending:
                self.steer_response(event)
            else:
                return event

    def call(self, method, params, timeout=60):
        self.request(method, params)
        deadline = time.monotonic() + timeout
        while True:
            event = self.next_event(deadline)
            if event.get("id") == method:
                if "error" in event:
                    raise RuntimeError(f"{method}: {event['error'].get('message', 'failed')[:400]}")
                return event["result"]
            if method == "thread/turns/list" and event.get("method") == "item/completed":
                p = event["params"]
                if p["threadId"] == self.thread and p["turnId"] == self.turn:
                    self.confirm(p["item"])

    def notification(self, event):
        p = event.get("params") or {}
        if p.get("threadId") != self.thread:
            return
        method = event.get("method")
        if method == "model/rerouted":
            raise RuntimeError("Codex rerouted the pinned model")
        if method in ("turn/started", "turn/completed"):
            turn = p["turn"]
            if method == "turn/started":
                if self.turn and turn["id"] != self.turn:
                    raise RuntimeError("Unexpected second turn")
                self.turn = turn["id"]
            elif turn["id"] == self.turn:
                return turn
        elif self.turn and p.get("turnId") == self.turn:
            if method in ("item/started", "item/completed"):
                if method == "item/completed":
                    self.confirm(p["item"])
                translate(method, p["item"])
            elif method == "thread/tokenUsage/updated":
                self.usage = {re.sub(r"[A-Z]", lambda m: "_" + m[0].lower(), k): v
                              for k, v in p["tokenUsage"]["total"].items()}

    def run(self, prompt, owner):
        threading.Thread(target=read_lines, args=(self.server.stdout, "server", self.events), daemon=True).start()
        self.call("initialize", {"clientInfo": {"name": "echo", "version": "1"},
                                 "capabilities": {"experimentalApi": True}})
        self.send(method="initialized", params={})
        params = dict(cwd=os.getcwd(), model=self.model, sandbox="danger-full-access",
                      approvalPolicy="never", config={"model_reasoning_effort": self.effort})
        if self.resume:
            result = self.call("thread/resume", dict(params, threadId=self.resume, excludeTurns=True))
        else:
            result = self.call("thread/start", dict(params, allowProviderModelFallback=False))
        self.thread = result["thread"]["id"]
        if (not re.fullmatch(r"[A-Za-z0-9_-]+", self.thread)
                or (self.resume and self.thread != self.resume)
                or result["model"] != self.model or result["reasoningEffort"] != self.effort
                or result["sandbox"]["type"] != "dangerFullAccess"
                or result["approvalPolicy"] != "never" or os.path.realpath(result["cwd"]) != os.getcwd()):
            raise RuntimeError("Codex thread settings or identity differ from the requested launch")
        emit("thread.started", thread_id=self.thread)
        self.launch_prompt = prompt if self.launch_id else None
        self.request("turn/start", dict(threadId=self.thread, model=self.model, effort=self.effort,
                                        input=inputs(prompt)))
        deadline = time.monotonic() + 60
        while True:
            ev = self.next_event(deadline)
            if ev.get("id") == "turn/start":
                if "error" in ev:
                    raise RuntimeError(ev["error"]["message"][:400])
                turn_id = ev["result"]["turn"]["id"]
                if deadline is None or not turn_id or (self.turn and turn_id != self.turn):
                    raise RuntimeError("Unexpected Codex turn identity")
                self.turn = turn_id
                emit("turn.started", turn_id=self.turn)
                deadline = None
                threading.Thread(target=read_lines, args=(owner, "owner", self.events), daemon=True).start()
                continue
            finished = self.notification(ev)
            if finished:
                break
        for item in finished.get("items", []):
            self.confirm(item)
        if self.pending:
            try:
                history = self.call("thread/turns/list", dict(threadId=self.thread, limit=1,
                                                              itemsView="full", sortDirection="desc"), 5)
                for turn in history["data"]:
                    if turn["id"] == self.turn:
                        for item in turn["items"]:
                            self.confirm(item)
            except (EOFError, OSError, queue.Empty, RuntimeError):
                pass  # close records uncertainty, never resend on silence
        if finished["status"] != "completed":
            emit("turn.failed", error=finished.get("error") or finished["status"])
            return 1
        emit("turn.completed", usage=self.usage)
        return 0


def main():
    emit("echo.codex")
    # Use a private buffered reader. A daemon thread may still be blocked on
    # the next clarification when Python shuts down.
    owner = open(os.dup(0), "rb")
    prompt = json.loads(owner.readline())["message"]["content"]
    model, effort, resume, *cmd = sys.argv[1:]
    # Runner sends SIGTERM to the entire group. Reap even a server which
    # ignores it, so the daemon doesn't mistake our early exit for cleanup.
    def stop(*_):
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, stop)
    launch_id = os.environ.pop("ECHO_LAUNCH_ID", None)
    server = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        return Run(server, model, effort, resume, launch_id).run(prompt, owner)
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            server.stdin.close()
        except BrokenPipeError:
            pass
        try:
            server.wait(timeout=3)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        emit("turn.failed", error=str(exc)[:500] if isinstance(exc, RuntimeError) else type(exc).__name__)
        sys.exit(1)
